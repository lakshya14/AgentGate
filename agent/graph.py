import sys
import asyncio
from langgraph.graph import StateGraph, END
from agent.state import AgentState
from agent.nodes import ingest_node, classify_node, research_node, draft_action_node, execute_action_node, auto_execute_action_node, ACTIONABLE_ACTIONS, AUTO_EXECUTE_THRESHOLD
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from config import settings

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _route_after_draft(state: AgentState) -> str:
    """
    Routes to the correct execution path after draft_action_node:
    - High confidence + actionable  → auto_execute_action (no interrupt, agent decides)
    - Lower confidence + actionable → execute_action (interrupt fires, human decides)
    - Informational (wait_for_human) → END (notification already sent, nothing to execute)
    """
    action = state.get("proposed_action")
    confidence = state.get("confidence", 0.0)

    if action in ACTIONABLE_ACTIONS:
        if confidence >= AUTO_EXECUTE_THRESHOLD:
            return "auto_execute_action"  # bypasses interrupt_before
        return "execute_action"           # will be paused for human approval
    return END


async def build_graph(pool: AsyncConnectionPool):
    # 1. Initialize the StateGraph with our TypedDict
    workflow = StateGraph(AgentState)

    # 2. Define retry policies for network-dependent nodes
    from langgraph.types import RetryPolicy
    default_retry = RetryPolicy(max_attempts=3, backoff_factor=2)

    # 3. Add nodes
    workflow.add_node("ingest", ingest_node)
    workflow.add_node("classify", classify_node, retry_policy=default_retry)
    workflow.add_node("research", research_node, retry_policy=default_retry)
    workflow.add_node("draft_action", draft_action_node, retry_policy=default_retry)
    workflow.add_node("execute_action", execute_action_node, retry_policy=default_retry)
    # auto_execute_action is NOT in interrupt_before — it runs immediately for high-confidence proposals.
    workflow.add_node("auto_execute_action", auto_execute_action_node, retry_policy=default_retry)

    # 4. Define edges
    workflow.set_entry_point("ingest")
    workflow.add_edge("ingest", "classify")
    workflow.add_edge("classify", "research")
    workflow.add_edge("research", "draft_action")
    # Conditional: actionable proposals pause at execute_action; informational ones end here.
    workflow.add_conditional_edges("draft_action", _route_after_draft)
    workflow.add_edge("execute_action", END)
    workflow.add_edge("auto_execute_action", END)

    # 5. Attach the Postgres checkpointer
    checkpointer = AsyncPostgresSaver(pool)

    app = workflow.compile(
        checkpointer=checkpointer,
        interrupt_before=["execute_action"]
    )
    return app
