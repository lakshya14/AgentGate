import json
from fastapi import APIRouter, Request, HTTPException, status, BackgroundTasks
from nacl.signing import VerifyKey
from nacl.exceptions import BadSignatureError
from config import settings
from limiter import limiter
import structlog

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/discord", tags=["discord"])

async def resume_agent_in_background(graph_app, thread_id: str, action: str):
    """
    Resumes a paused LangGraph run after a human has clicked Approve or Reject on Discord.

    Why graph_app instead of pool?
    The compiled graph object is stateless — it's just an execution plan (nodes + edges).
    All actual per-request state is stored in the Postgres checkpoint, keyed by thread_id.
    We compile the graph once at startup (see main.py lifespan) and reuse it here safely,
    just like a database connection pool is compiled once and reused across requests.

    How it works:
    1. aupdate_state injects the human's decision ('approve'/'reject') into the
       checkpoint stored under this thread_id, as if draft_action had just written it.
    2. ainvoke(None) resumes execution from that checkpoint — the graph picks up exactly
       where the interrupt_before=['execute_action'] paused it.
    """
    try:
        # Inject the human's decision into the existing checkpoint for this thread.
        # as_node='draft_action' tells LangGraph to treat this state update as if it
        # came from draft_action, so the graph resumes from execute_action next.
        await graph_app.aupdate_state(
            {"configurable": {"thread_id": thread_id}},
            {"approval_status": action},
            as_node="draft_action"
        )
        # Resume the graph from the checkpoint. Passing None as input means
        # 'don't add new input — just continue from where we left off'.
        await graph_app.ainvoke(None, config={"configurable": {"thread_id": thread_id}})
    except Exception as e:
        logger.error("discord.background_resume_failed", error=str(e), exc_info=True)

def verify_signature(request_body: bytes, signature: str, timestamp: str) -> bool:
    """
    Verifies the Ed25519 signature from Discord to guarantee payload integrity and authenticity.
    """
    verify_key = VerifyKey(bytes.fromhex(settings.discord_public_key))
    
    message = timestamp.encode() + request_body
    
    try:
        verify_key.verify(message, bytes.fromhex(signature))
        return True
    except BadSignatureError:
        return False

@router.post("/interactions")
@limiter.limit("20/minute")
async def interactions_webhook(request: Request, background_tasks: BackgroundTasks):
    # 1. Get required headers from Discord
    signature = request.headers.get("X-Signature-Ed25519")
    timestamp = request.headers.get("X-Signature-Timestamp")

    if not signature or not timestamp:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing signature headers")

    # 2. Get raw request body
    raw_body = await request.body()

    # 3. Verify signature
    if not verify_signature(raw_body, signature, timestamp):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid request signature")

    # 4. Parse the JSON body
    try:
        body = json.loads(raw_body.decode("utf-8"))
    except json.JSONDecodeError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON")

    # Discord requires acknowledging PING (type 1) with PONG (type 1)
    if body.get("type") == 1:
        return {"type": 1}

    if body.get("type") == 3:
        custom_id = body.get("data", {}).get("custom_id")

        # Guard: link-style buttons (e.g. "Open Issue") have no custom_id.
        # If custom_id is missing or doesn't contain '_', acknowledge silently
        # rather than crashing with AttributeError/ValueError which would return
        # a 500 and cause Discord to retry indefinitely.
        if not custom_id or "_" not in custom_id:
            logger.warning("discord.unknown_component", custom_id=custom_id)
            return {"type": 6}  # DEFERRED_UPDATE_MESSAGE — silent acknowledgement

        # partition() is safer than split() here: it always returns exactly 3 parts
        # even if the separator appears more than once in the thread_id itself.
        action, _, thread_id = custom_id.partition("_")

        # Now we have the real thread_id — bind it so every subsequent log line
        # in this request is tagged with the correct correlation key.
        structlog.contextvars.bind_contextvars(thread_id=thread_id)
        logger.info("discord.button_clicked", action=action)

        background_tasks.add_task(
            resume_agent_in_background,
            request.app.state.graph,
            thread_id,
            action
        )

        # Type 6: DEFERRED_UPDATE_MESSAGE — acknowledges the click immediately
        # so Discord doesn't show "Interaction failed" while the agent works
        # in the background.
        return {"type": 6}

    return {"status": "ok"}
