from dotenv import load_dotenv
load_dotenv()

import hmac
from fastapi import FastAPI, BackgroundTasks, HTTPException, Depends, Request, Header
from sqlalchemy.orm import Session
from routers import github, discord
from database import SessionLocal, get_db
from models import GithubEvent, AuditLog

from contextlib import asynccontextmanager
from psycopg_pool import AsyncConnectionPool
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from agent.graph import build_graph
from config import settings
import structlog
from limiter import limiter
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

# Configure structlog globally
structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars, # This merges our ContextVars into every log line!
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    FastAPI lifespan: runs once on startup, tears down on shutdown.

    We initialize two shared singletons here and attach them to app.state:
    - pool: AsyncConnectionPool — keeps TCP connections to Postgres warm.
      Creating a new connection per request would incur TCP/TLS handshake
      overhead on every webhook; the pool avoids that entirely.
    - graph: The compiled LangGraph app — stateless execution plan (nodes + edges).
      Compiling the graph is expensive (it sets up the checkpointer, validates
      all edges, etc.). Since the graph structure never changes at runtime,
      we compile it once here and all routes reuse the same object safely.
      Each request's actual state is isolated in Postgres via thread_id.
    """
    conninfo = settings.database_url.replace("postgresql+psycopg://", "postgresql://")
    pool = AsyncConnectionPool(
        conninfo=conninfo, 
        open=False, 
        kwargs={"autocommit": True},
        max_lifetime=300,  # 5 minutes: recycles connections before Neon kills them
        max_idle=60        # 1 minute: aggressively closes idle connections
    )
    await pool.open()
    checkpointer = AsyncPostgresSaver(pool)
    # Ensure the LangGraph checkpoint tables exist in Postgres.
    await checkpointer.setup()
    # Build and compile the graph once — it's stateless, so it can be safely reused
    # across all requests. State is persisted per-request via the Postgres checkpoint.
    graph = await build_graph(pool)
    app.state.pool = pool
    app.state.graph = graph
    try:
        yield
    finally:
        await pool.close()


app = FastAPI(
    title="AgentGate", 
    description="Event-driven autonomous GitHub triage agent",
    lifespan=lifespan
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.include_router(github.router)
app.include_router(discord.router)

@app.get("/health")
async def health_check():
    pool = app.state.pool
    try:
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")
        db_status = "ok"
    except Exception as e:
        db_status = f"error: {str(e)}"
    
    return {
        "status": "ok" if db_status == "ok" else "degraded",
        "database": db_status
    }

@app.get("/metrics")
def get_metrics():
    """
    Returns a summary of events processed and actions executed.
    Useful for a quick health dashboard or portfolio demo.
    """
    db = SessionLocal()
    try:
        events_count = db.query(GithubEvent).count()
        audit_count = db.query(AuditLog).count()
        # Break down actions by executor to show human vs agent split
        from sqlalchemy import func
        executor_breakdown = (
            db.query(AuditLog.executor, func.count(AuditLog.id))
            .group_by(AuditLog.executor)
            .all()
        )
        return {
            "github_events_processed": events_count,
            "actions_executed": audit_count,
            "executor_breakdown": {executor: count for executor, count in executor_breakdown},
        }
    finally:
        db.close()


async def _replay_in_background(graph_app, payload: dict, thread_id: str):
    """Runs the agent on a stored payload in the background."""
    from routers.github import run_agent_in_background
    initial_state = {
        "event_source": "github",
        "event_type": "issues",
        "raw_payload": payload,
        "suggested_labels": [],
        "related_issues": [],
        "actions_taken": []
    }
    await run_agent_in_background(graph_app, initial_state, thread_id)


@app.post("/replay/{delivery_id}")
async def replay_event(
    delivery_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    x_replay_token: str = Header(None),
):
    """
    Re-runs the agent on a previously stored GitHub webhook payload.

    Why this is useful:
    - Debug failed or incorrectly handled runs without needing GitHub to re-send.
    - Demonstrates the value of storing raw payloads as an immutable event log.
    - Great portfolio demo: shows the system is operationally resilient.

    A unique thread_id suffix (_replay) is used so the replay run doesn't collide
    with the original run's Postgres checkpoint.

    Authentication:
    - Requires a matching X-Replay-Token header value.
    - Set REPLAY_SECRET in .env. If empty, the endpoint is disabled entirely.
    - This prevents anyone who sees a delivery_id (e.g. in Discord or logs)
      from triggering agent runs and burning free-tier Gemini API quota.
    """
    # Disable the endpoint entirely if no secret is configured.
    # An empty secret would mean any caller (including the empty-header case) could match.
    if not settings.replay_secret:
        raise HTTPException(status_code=403, detail="Replay endpoint is disabled (REPLAY_SECRET not configured)")

    # Use hmac.compare_digest to prevent timing-based attacks on the token comparison.
    if not x_replay_token or not hmac.compare_digest(x_replay_token, settings.replay_secret):
        raise HTTPException(status_code=403, detail="Invalid or missing X-Replay-Token header")

    event = db.query(GithubEvent).filter(GithubEvent.delivery_id == delivery_id).first()
    if not event:
        raise HTTPException(status_code=404, detail=f"No event found for delivery_id '{delivery_id}'")
    if event.event_type != "issues":
        raise HTTPException(status_code=400, detail=f"Replay only supported for 'issues' events, got '{event.event_type}'")

    replay_thread_id = f"{delivery_id}_replay"
    background_tasks.add_task(
        _replay_in_background,
        request.app.state.graph,
        event.payload,
        replay_thread_id
    )
    return {"status": "replaying", "delivery_id": delivery_id, "thread_id": replay_thread_id}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
