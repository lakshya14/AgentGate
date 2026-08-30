import asyncio
import structlog
from pathlib import Path
from pydantic import BaseModel, Field
from typing import List
from langchain_core.runnables import RunnableConfig
from agent.state import AgentState
from langchain_google_genai import ChatGoogleGenerativeAI
from config import settings
from agent.vector_store import search_similar_issues, store_issue_embedding
from agent.notifications import send_approval_message, send_notification_message, update_approval_message
from agent.tools import add_labels, post_comment, close_issue
from database import SessionLocal
from models import AuditLog
from agent.resiliency import llm_circuit_breaker, retry_with_jitter


logger = structlog.get_logger(__name__)

@llm_circuit_breaker  # outer — check if circuit is open first, fail fast if so
@retry_with_jitter    # inner — if circuit is closed, attempt with retries + jitter
async def safe_llm_invoke(structured_llm, prompt):
    """
    Wraps LLM invocations with a two-layer resiliency strategy:
    1. Circuit Breaker (outer): If the LLM has failed 3 consecutive times, the circuit opens
       and subsequent calls fail immediately for 60s without touching the network.
    2. Retry + Jitter (inner): For transient 429 rate limits, retries up to 3 times with
       exponential backoff + random jitter to avoid thundering herd on the LLM API.
    If all retries exhaust, the exception bubbles up to LangGraph's native node RetryPolicy.
    """
    return await structured_llm.ainvoke(prompt)


def load_prompt(name: str, version: str = "v1") -> str:
    prompts_dir = Path(__file__).parent / "prompts"
    prompt_file = prompts_dir / f"{name}_{version}.txt"
    return prompt_file.read_text(encoding="utf-8")

# Module-level LLM singleton — constructed once at import time, shared across all node calls.
_llm = ChatGoogleGenerativeAI(
    model="gemini-3.6-flash",
    temperature=0.2,
    api_key=settings.gemini_api_key
)

# --- Pydantic Models for Structured Output ---

class ClassificationOutput(BaseModel):
    severity: str = Field(description="The severity of the issue (e.g., 'low', 'medium', 'high', 'critical')")
    suggested_labels: List[str] = Field(description="A list of suggested GitHub labels for this issue")

class DraftActionOutput(BaseModel):
    proposed_action: str = Field(description="The proposed action (e.g., 'close', 'wait_for_human')")
    action_rationale: str = Field(description="Explanation of why this action was proposed")
    confidence: float = Field(description="Confidence score between 0.0 and 1.0")

# Actions that require a human Approve/Reject on Discord before the agent executes them.
# All other proposed_action values are informational — the agent notifies but does not mutate GitHub.
ACTIONABLE_ACTIONS = {"close"}

# Confidence threshold for automatic execution without human approval.
# If the agent's confidence meets this bar, it executes immediately and notifies Discord as FYI.
# Below this threshold, a human Approve/Reject is always requested.
AUTO_EXECUTE_THRESHOLD = 0.95

# --- Nodes ---

async def ingest_node(state: AgentState) -> dict:
    """
    Takes the raw webhook payload and extracts the initial summary and context.
    Also stores the issue embedding immediately so the vector DB grows with
    every new issue processed — future issues will find this one via similarity search.
    """
    logger.info("node.ingest", step="start")

    payload = state["raw_payload"]
    issue_number = payload["issue"]["number"]
    issue_title = payload["issue"]["title"]
    # GitHub sends null for issues with no body — guard to avoid "None" polluting prompts.
    issue_body = payload["issue"]["body"] or ""
    repo = payload.get("repository", {}).get("full_name") or settings.github_repo

    issue_summary = f"Title: {issue_title}\nBody: {issue_body}"

    # Offload the synchronous SQLAlchemy call to a threadpool worker so the async event
    # loop is not blocked while we wait for the DB roundtrip (~100–300ms on Neon serverless).
    # asyncio.to_thread runs the callable in Python's default ThreadPoolExecutor and
    # awaits its completion without stalling other concurrent requests.
    # Failures are logged and swallowed — the vector store is non-critical to triage.
    await asyncio.to_thread(store_issue_embedding, repo=repo, issue_number=issue_number, text_content=issue_summary)

    logger.info("node.ingest", step="complete", issue_number=issue_number, repo=repo)

    return {
        "issue_summary": issue_summary,
        "issue_number": issue_number
    }

async def classify_node(state: AgentState) -> dict:
    """
    Uses the LLM to classify the severity and suggest labels.
    """
    logger.info("node.classify", step="start")
    
    # Use structured output to ensure we get the exact dictionary keys we need
    structured_llm = _llm.with_structured_output(ClassificationOutput)
    
    prompt_template = load_prompt("classify", version="v1")
    prompt = prompt_template.format(issue_summary=state['issue_summary'])
    
    # Use ainvoke for async execution (wrapped with resiliency decorators)
    response = await safe_llm_invoke(structured_llm, prompt)
    
    logger.info("node.classify", step="complete", severity=response.severity)
    
    return {
        "severity": response.severity,
        "suggested_labels": response.suggested_labels
    }

async def research_node(state: AgentState) -> dict:
    """
    Performs a vector search for similar past issues to add context.
    Results are scoped to the same repo to avoid surfacing unrelated issues
    from other repositories that happen to share similar wording.
    """
    logger.info("node.research", step="start")

    issue_summary = state["issue_summary"]
    repo = state.get("raw_payload", {}).get("repository", {}).get("full_name") or settings.github_repo
    # search_similar_issues uses synchronous SQLAlchemy — offload to threadpool to avoid
    # blocking the event loop while the embedding call + DB query completes.
    related_issues = await asyncio.to_thread(search_similar_issues, query_text=issue_summary, repo=repo)

    logger.info("node.research", step="complete", found_issues=len(related_issues))

    return {"related_issues": related_issues}

async def draft_action_node(state: AgentState, config: RunnableConfig) -> dict:
    """
    Synthesizes the classification and research to propose an automated action.
    For actionable proposals (e.g. 'close'), sends an Approve/Reject Discord message
    and halts for human input. For informational proposals (e.g. 'wait_for_human'),
    sends a notification-only embed and lets the graph route directly to END.
    """
    logger.info("node.draft_action", step="start")

    structured_llm = _llm.with_structured_output(DraftActionOutput)

    prompt_template = load_prompt("draft_action", version="v1")
    prompt = prompt_template.format(
        issue_summary=state['issue_summary'],
        severity=state['severity'],
        suggested_labels=state['suggested_labels'],
        related_issues=state['related_issues']
    )

    response = await safe_llm_invoke(structured_llm, prompt)

    logger.info("node.draft_action", step="complete", action=response.proposed_action)

    thread_id = config.get("configurable", {}).get("thread_id", "unknown_thread")
    issue_url = state.get("raw_payload", {}).get("issue", {}).get("html_url", "https://github.com")

    if response.proposed_action in ACTIONABLE_ACTIONS:
        if response.confidence >= AUTO_EXECUTE_THRESHOLD:
            # High confidence: bypass the human approval interrupt entirely.
            # The graph will route to auto_execute_action_node (not in interrupt_before)
            # so execution happens immediately. We notify Discord as an FYI.
            message_id = await send_notification_message(
                issue_summary=state['issue_summary'],
                severity=state['severity'],
                proposed_action=response.proposed_action,
                action_rationale=f"⚡ Auto-executing (confidence: {int(response.confidence * 100)}%)\n{response.action_rationale}",
                issue_url=issue_url
            )
            logger.info("node.draft_action", step="auto_execute", action=response.proposed_action, confidence=response.confidence)
        else:
            # Normal path: send Approve/Reject buttons — graph interrupts before execute_action.
            message_id = await send_approval_message(
                issue_summary=state['issue_summary'],
                severity=state['severity'],
                proposed_action=response.proposed_action,
                confidence=response.confidence,
                thread_id=thread_id,
                issue_url=issue_url
            )
            logger.info("node.draft_action", step="approval_requested", action=response.proposed_action)
    else:
        # Informational only — notify the human with full context, no buttons needed.
        message_id = await send_notification_message(
            issue_summary=state['issue_summary'],
            severity=state['severity'],
            proposed_action=response.proposed_action,
            action_rationale=response.action_rationale,
            issue_url=issue_url
        )
        logger.info("node.draft_action", step="notification_sent", action=response.proposed_action)

    return {
        "proposed_action": response.proposed_action,
        "action_rationale": response.action_rationale,
        "confidence": response.confidence,
        "discord_message_id": message_id
    }

async def execute_action_node(state: AgentState) -> dict:
    """
    Executes the approved action on GitHub.
    This node only runs after a human approves or rejects via Discord.
    Routes to specific GitHub API calls based on `proposed_action` value.
    """
    logger.info("node.execute_action", step="start", action=state.get("proposed_action"))

    message_id = state.get("discord_message_id")
    approval_status = state.get("approval_status")
    issue_number = state["issue_number"]
    issue_summary = state.get("issue_summary", "")
    severity = state.get("severity", "")
    proposed_action = state.get("proposed_action", "")
    action_rationale = state.get("action_rationale", "")
    suggested_labels = state.get("suggested_labels", [])

    raw_payload = state.get("raw_payload", {})
    repo = raw_payload.get("repository", {}).get("full_name") or settings.github_repo
    token = settings.github_token

    db = SessionLocal()
    try:
        # ─── Rejection Path ───────────────────────────────────────────────────
        if approval_status == "reject":
            logger.info("node.execute_action", step="rejected")

            await update_approval_message(
                message_id=message_id,
                new_status="Action Cancelled",
                executor="human",
                issue_summary=issue_summary,
                severity=severity,
                proposed_action=proposed_action,
                approved=False,
            )
            audit_log = AuditLog(
                action_type="REJECTED",
                executor="human",
                issue_number=issue_number,
            )
            db.add(audit_log)
            db.commit()

            return {"actions_taken": ["Action cancelled by human"]}

        # ─── Approval Path ────────────────────────────────────────────────────
        actions_taken = []

        # Always apply suggested labels if present
        if suggested_labels and repo and token:
            await add_labels(repo=repo, issue_number=issue_number, labels=suggested_labels, token=token)
            actions_taken.append(f"Applied labels: {suggested_labels}")

        # Always post a rationale comment so the GitHub issue has a paper trail
        if repo and token:
            comment = (
                f"**AgentGate Triage**\n\n"
                f"**Proposed Action**: {proposed_action}\n"
                f"**Rationale**: {action_rationale}"
            )
            await post_comment(repo=repo, issue_number=issue_number, body=comment, token=token)
            actions_taken.append("Posted rationale comment on GitHub issue")

        # Route to specific GitHub action based on proposed_action.
        # Only ACTIONABLE_ACTIONS reach this node — informational actions route to END in the graph.
        if proposed_action == "close" and repo and token:
            await close_issue(repo=repo, issue_number=issue_number, token=token)
            actions_taken.append("Closed GitHub issue")
        else:
            # Defensive fallback: an action was added to ACTIONABLE_ACTIONS without a handler.
            logger.warning("node.execute_action", step="no_handler", action=proposed_action)
            actions_taken.append(f"No handler implemented for action '{proposed_action}'")

        # Update Discord card to green "Action Executed"
        await update_approval_message(
            message_id=message_id,
            new_status="Action Executed",
            executor="human",
            issue_summary=issue_summary,
            severity=severity,
            proposed_action=proposed_action,
            approved=True,
        )

        audit_log = AuditLog(
            action_type=proposed_action,
            executor="human",
            issue_number=issue_number,
        )
        db.add(audit_log)
        db.commit()

        logger.info("node.execute_action", step="complete", actions=actions_taken)
        return {"actions_taken": actions_taken}

    finally:
        db.close()


async def auto_execute_action_node(state: AgentState) -> dict:
    """
    Executes an action automatically when the agent's confidence exceeds AUTO_EXECUTE_THRESHOLD.
    This node is NOT in interrupt_before, so it runs immediately without waiting for Discord approval.

    Mirrors execute_action_node but:
    - Never checks approval_status (approval is implicit via high confidence)
    - Logs executor='agent' in the audit trail to distinguish from human-approved actions
    - Discord was already notified as a FYI in draft_action_node
    """
    logger.info("node.auto_execute_action", step="start", action=state.get("proposed_action"))

    issue_number = state["issue_number"]
    proposed_action = state.get("proposed_action", "")
    action_rationale = state.get("action_rationale", "")
    suggested_labels = state.get("suggested_labels", [])

    raw_payload = state.get("raw_payload", {})
    repo = raw_payload.get("repository", {}).get("full_name") or settings.github_repo
    token = settings.github_token

    db = SessionLocal()
    try:
        actions_taken = []

        if suggested_labels and repo and token:
            await add_labels(repo=repo, issue_number=issue_number, labels=suggested_labels, token=token)
            actions_taken.append(f"Applied labels: {suggested_labels}")

        if repo and token:
            comment = (
                f"**AgentGate Auto-Triage** ⚡\n\n"
                f"**Action**: {proposed_action} (auto-executed, confidence ≥ {int(AUTO_EXECUTE_THRESHOLD * 100)}%)\n"
                f"**Rationale**: {action_rationale}"
            )
            await post_comment(repo=repo, issue_number=issue_number, body=comment, token=token)
            actions_taken.append("Posted auto-execution comment on GitHub issue")

        if proposed_action == "close" and repo and token:
            await close_issue(repo=repo, issue_number=issue_number, token=token)
            actions_taken.append("Closed GitHub issue (auto-executed by agent)")
        else:
            logger.warning("node.auto_execute_action", step="no_handler", action=proposed_action)
            actions_taken.append(f"No handler implemented for action '{proposed_action}'")

        # Log executor='agent' to distinguish from human-approved actions in the audit trail.
        audit_log = AuditLog(
            action_type=proposed_action,
            executor="agent",
            issue_number=issue_number,
        )
        db.add(audit_log)
        db.commit()

        logger.info("node.auto_execute_action", step="complete", actions=actions_taken)
        return {"actions_taken": actions_taken}

    finally:
        db.close()
