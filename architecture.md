# Architecture & Technical Decisions

This document logs the significant architectural decisions and technical tradeoffs made during the development of AgentGate. It provides deeper context on *why* certain technologies and patterns were chosen over alternatives.

## State Persistence & Checkpointing
* **Decision:** Used LangGraph's `PostgresSaver` (with `psycopg3` and `AsyncConnectionPool`) backed by a Neon Serverless Postgres instance.
* **Tradeoff / Rationale:** 
  - Instead of managing state in-memory (which is lost on server restart), the checkpointer saves a binary blob of the exact state after every node executes.
  - This allows the graph to halt safely, wait for a human-in-the-loop (e.g., Discord approval), and resume exactly where it left off, even if the backend process crashes or restarts in the meantime.
  - **Why blob storage?** Using a generic schema (`thread_id`, `checkpoint_blob`) prevents us from having to run complex SQL schema migrations every time we add a new field to `AgentState`.

## Database Schema Management & Migrations
* **Decision:** Implemented Alembic for version-controlled schema migrations on a Neon Serverless Postgres instance.
* **Tradeoff / Rationale:**
  - **Alembic over `create_all`:** While `Base.metadata.create_all()` is fine for prototyping, it cannot safely alter existing tables (e.g., adding columns without dropping data). Alembic provides version-controlled, rollback-capable migrations.
  - **Selective Management:** The database contains tables managed by SQLAlchemy (`github_events`, `audit_logs`) alongside tables managed automatically by LangGraph (`checkpoints`, etc.) and pgvector. We configured Alembic to strictly ignore these unmanaged third-party tables via the `include_object` filter in `env.py` to prevent destructive drops.

## Asynchronous Database Connections
* **Decision:** Implemented `AsyncConnectionPool` inside the FastAPI `lifespan` event.
* **Tradeoff / Rationale:**
  - Initializing a new database connection per request incurs massive TCP/TLS handshake overhead. A connection pool keeps connections warm.
  - Moving the pool to the `lifespan` event ensures it is initialized once at startup and closed gracefully at shutdown, rather than being spun up per webhook request or per graph compilation. This maximizes throughput for high-traffic event processing.

## Human-in-the-Loop via LangGraph Interrupt
* **Decision:** Used `interrupt_before=["execute_action"]` when compiling the graph, combined with `aupdate_state` + `ainvoke(None)` to resume from the Discord router.
* **Tradeoff / Rationale:**
  - The alternative would be to implement a custom polling loop or store a "pending approval" record and query it on each Discord interaction — both are fragile and stateful in the application layer.
  - LangGraph's interrupt mechanism keeps all pending state inside the Postgres checkpoint. The Discord interaction handler can resume execution with a single `ainvoke(None, config={"thread_id": ...})` call, making the control flow simple and auditable.
  - **Thread ID as correlation key:** Each GitHub event creates a unique `thread_id` (passed as the `configurable` key). The interactive Discord buttons (Approve / Reject) encode this ID in their `custom_id`, so the approval is trivially matched back to the correct graph run without a lookup table. The additional "Open Issue" link button provides immediate context to the reviewer.

## Semantic Search with pgvector
* **Decision:** Stored issue embeddings (768-dimensional, `text-embedding-004`) in a `pgvector` column in the same Postgres database, using cosine similarity for retrieval. Issues are stored immediately on ingestion and scoped per repository.
* **Tradeoff / Rationale:**
  - A dedicated vector DB (e.g., Pinecone, Weaviate) would add another external dependency and cost. Since we already depend on Postgres for checkpointing and audit logs, co-locating the vector store keeps the infrastructure footprint minimal.
  - **Why cosine distance over L2?** Issue summaries vary in length. Cosine similarity normalizes for magnitude, making it more robust when comparing a one-line issue title against a detailed multi-paragraph description.
  - **Embedding on ingest:** `store_issue_embedding` is called inside `ingest_node` so every processed issue immediately enters the semantic memory. Without this, the vector DB would only ever contain manually-seeded data and would never learn from new issues.
  - **Repo-scoped search:** The `embedded_issues` table stores a `repo` column (e.g., `org/repo-name`) with a composite unique constraint on `(repo, issue_number)`. `search_similar_issues` filters by repo by default, preventing cross-repo noise where unrelated projects happen to use similar issue language. The `repo` parameter can be set to `None` to opt into cross-repo search when desired.
  - Graceful degradation: the vector store functions catch all exceptions and return a mock result if the DB is offline, preventing the research node from blocking the entire pipeline.

## Dual-Webhook Security Model
* **Decision:** Two separate signature verification strategies are used — one per external event source.
  - **GitHub webhooks** → HMAC-SHA256 (`X-Hub-Signature-256` header), verified as a FastAPI dependency injected at the router level.
  - **Discord interactions** → Ed25519 asymmetric signature (`X-Signature-Ed25519` + `X-Signature-Timestamp`), verified inside the route handler using `PyNaCl`.
* **Tradeoff / Rationale:**
  - These are industry-standard schemes mandated by each platform; we have no choice but to implement both correctly.
  - Applying GitHub verification as a `Depends()` at the router level means it applies automatically to all current and future routes under `/webhook/github` without per-route boilerplate — a clean separation of concerns.
  - Discord's Ed25519 check must be done *before* parsing JSON (the raw bytes must be verified), which is why it lives at the top of the route handler rather than as a dependency.

## Structured LLM Output with Pydantic
* **Decision:** Used `llm.with_structured_output(PydanticModel)` instead of prompting for free-text JSON and parsing it manually.
* **Tradeoff / Rationale:**
  - Free-text JSON from an LLM is fragile — the model may wrap it in markdown fences, add commentary, or produce invalid JSON under adversarial inputs.
  - `with_structured_output` leverages the model's native function-calling / tool-use capability to guarantee a valid, schema-conformant response. This eliminates an entire class of parsing errors and makes the node outputs deterministic and type-safe.

## Containerisation & Local Deployment
* **Decision:** Containerised the app with a single `Dockerfile` and a `docker-compose.yml` orchestrating two services: `agent` (FastAPI) and `db` (Postgres + pgvector).
* **Tradeoff / Rationale:**
  - **Non-root user in Dockerfile:** The app runs as `appuser` instead of `root`. If an attacker exploits the application, they get a restricted user inside the container rather than root access to the host OS — a standard container hardening practice.
  - **Deterministic Deployments with `uv`:** We use `uv` and a `uv.lock` file to guarantee deterministic deployments. The `Dockerfile` pulls `uv`, copies the lockfile, and uses `uv sync --frozen` *before* the application code is copied. Since code changes far more frequently than dependencies, Docker reuses this cached installation layer on subsequent builds—cutting rebuild times from minutes to seconds while preventing production crashes caused by unpinned sub-dependencies.
  - **`depends_on` in Compose:** Ensures the `db` container is started before the `agent` container boots, preventing connection errors during a cold `docker compose up`.
  - **`env_file` over hardcoded vars:** The `agent` service reads its configuration from `.env` via `env_file:`, keeping secrets out of `docker-compose.yml` and Git history entirely.
  - **Single pgvector DB image:** Rather than running a dedicated vector database (e.g., Pinecone, Weaviate) alongside Postgres, `ankane/pgvector` bundles the extension directly into the Postgres image. One database serves checkpoints, audit logs, and vector search — zero extra infrastructure.

## Automated Node Retries & Error Recovery
* **Decision:** Implemented LangGraph's native `RetryPolicy` with exponential backoff on all network-dependent nodes (`classify`, `research`, `draft_action`, `execute_action`).
* **Tradeoff / Rationale:**
  - When LLM APIs or GitHub rate limits fail transiently, standard Python exception handling would crash the entire graph execution.
  - LangGraph's `RetryPolicy` catches these exceptions at the framework level and suspends the node for an exponential backoff period (e.g., 2s, 4s, 8s).
  - Because it is checkpoint-aware, it resumes execution *from the exact node that failed*, rather than restarting the entire graph from the beginning. This saves substantial LLM token costs and prevents duplicate work compared to a naive `@retry` decorator on the entire workflow.

## CI/CD & Deployment Pipeline (GitHub Actions)
* **Decision:** Decoupled the CI testing environment from the CD Docker build using GitHub Actions.
* **Tradeoff / Rationale:**
  - Tests (`ruff`, `mypy`, `pytest`) are run natively on the GitHub Ubuntu runner. We intentionally DO NOT install these testing tools inside the production Dockerfile. This keeps the final deployed Docker image slim, reduces build times, and minimizes the security attack surface.
  - The CD pipeline acts as a strict gate: the `flyctl deploy` job will only trigger if the CI `test` job passes perfectly.

## Scale-to-Zero Architecture
* **Decision:** Deployed to Fly.io with `min_machines_running = 0` to enable scale-to-zero.
* **Tradeoff / Rationale:**
  - Webhook-driven agents are bursty by nature. Running a 1GB Python container 24/7 wastes resources.
  - **Cold Start vs Cost:** By scaling to zero, we pay near-$0 during idle hours. When a webhook arrives, Fly.io wakes the container in ~2-3 seconds. Because GitHub webhooks have a 10-second timeout window, a 2-second cold start is a perfectly acceptable tradeoff for massive cost savings.
  - **Background Task Safety:** We configured the environment to ensure that the machine stays awake long enough for LangGraph's long-running asynchronous background tasks to finish execution before the machine shuts down.

## Graph Singleton Pattern
* **Decision:** The compiled LangGraph app (`StateGraph.compile(...)`) is built once at application startup inside FastAPI's `lifespan` context and stored on `app.state.graph`, shared across all requests.
* **Tradeoff / Rationale:**
  - Compiling a `StateGraph` is expensive: it validates all edges, sets up the `AsyncPostgresSaver` checkpointer, and resolves all node references. Rebuilding it on every Discord button click (the original approach) wasted ~200–500ms per interaction.
  - The compiled graph object is **completely stateless** — it is just an execution plan. All per-request state is isolated in the Postgres checkpoint, keyed by `thread_id`. Two concurrent webhook runs using the same graph object never interfere with each other, exactly like two concurrent HTTP requests sharing the same FastAPI router object.
  - This mirrors the same pattern already used for `pool` (the `AsyncConnectionPool`): create once, reuse everywhere.

## Actionable vs. Informational Action Routing
* **Decision:** `draft_action_node` branches into two Discord notification strategies before the LangGraph interrupt, based on whether the proposed action requires GitHub mutation.
* **Tradeoff / Rationale:**
  - Previously, Approve/Reject buttons were shown unconditionally. For `wait_for_human`, the human had no real choice — clicking Approve didn't do anything meaningful but the card still said "Action Executed", a false signal.
  - Now: **actionable** proposals (`close`, and any future mutating actions in `ACTIONABLE_ACTIONS`) get the Approve/Reject buttons. **Informational** proposals (`wait_for_human`) get an orange notification-only embed with the full rationale — no buttons. The graph routes informational proposals directly to `END`, skipping `execute_action` entirely.
  - Adding a new actionable action in the future requires only two changes: add it to the `ACTIONABLE_ACTIONS` set in `nodes.py` and implement its handler in `execute_action_node`.

## Confidence-Based Autonomous Execution
* **Decision:** If `draft_action_node` produces a confidence score ≥ `AUTO_EXECUTE_THRESHOLD` (currently 0.95) for an actionable proposal, the graph bypasses the human-approval interrupt and executes directly via `auto_execute_action_node`.
* **Tradeoff / Rationale:**
  - The human-in-the-loop interrupt is valuable for uncertain decisions but adds latency and friction for obvious cases (e.g., clear spam issues the agent is 98% confident should be closed).
  - A separate `auto_execute_action_node` (not in `interrupt_before`) was added rather than modifying the existing `execute_action_node`. This keeps the two execution paths cleanly separated: human-approved actions log `executor='human'`; auto-executed actions log `executor='agent'`. The audit trail makes the autonomy dial visible and auditable.
  - `AUTO_EXECUTE_THRESHOLD` is a module-level constant — easy to tune or make configurable via environment variable in the future.
  - Discord is still notified as a FYI on auto-execution (orange embed, no buttons), ensuring humans always have visibility into what the agent did autonomously.

## Webhook Replay Endpoint
* **Decision:** Added `POST /replay/{delivery_id}` which fetches a stored `GithubEvent` by its `X-GitHub-Delivery` header value and re-runs the full agent pipeline on the stored payload.
* **Tradeoff / Rationale:**
  - This endpoint justifies the design decision to store raw webhook payloads in `github_events` as an immutable event log. Without it, that table looks like it's just for audit purposes. With it, it demonstrates operational resilience: any previously-processed (or failed) event can be reprocessed without needing GitHub to re-deliver it.
  - A `_replay` suffix is appended to the `thread_id` so the replay run writes to a new Postgres checkpoint rather than colliding with the original run's state.

## API Rate Limiting
* **Decision:** Applied `slowapi` middleware with per-endpoint IP-based rate limits: `10 req/min` on `POST /webhook/github` and `20 req/min` on `POST /discord/interactions`.
* **Tradeoff / Rationale:**
  - Each incoming GitHub webhook triggers a full LangGraph pipeline run, including multiple LLM API calls. Without rate limiting, a single spam wave or accidental webhook loop could rapidly drain the Gemini API budget or trigger provider-side rate limits.
  - **IP-based vs. repo-based:** IP-based limiting (`get_remote_address`) is the simplest correct V1. Repo-based limiting would require parsing the JSON body inside the limiter, adding async complexity. Since GitHub delivers webhooks from a fixed IP range, IP-based limiting effectively acts as a global traffic gate.
  - **`app.state.limiter` vs. import:** `slowapi` requires the `Limiter` instance to be registered on `app.state` at runtime so its request-handling machinery can locate the shared bucket state. The module-level import in each router is required separately at load time so that the `@limiter.limit()` decorators can be resolved before the server starts. Both references point to the same Python object, guaranteed by Python's module-level singleton cache (`sys.modules`).
  - **`_rate_limit_exceeded_handler`:** Registered as a FastAPI exception handler so that rejected requests return a clean `429 Too Many Requests` JSON response rather than an unhandled `500 Internal Server Error`.

## LLM Resiliency — Layered Retry & Circuit Breaker
* **Decision:** Wrapped all LLM `ainvoke` calls in `agent/nodes.py` with a two-layer resiliency strategy via `safe_llm_invoke` in `agent/resiliency.py`:
  1. **Circuit Breaker (`pybreaker`):** If the LLM API fails 3 consecutive times, the breaker opens and all subsequent calls fail immediately for 60 seconds without touching the network.
  2. **Retry + Jitter (`tenacity`):** For transient `429 ResourceExhausted` (rate limit) errors, retries up to 3 times with `wait_random_exponential(max=10s)` jitter.
* **Tradeoff / Rationale:**
  - **Why two layers instead of one?** LangGraph's native `RetryPolicy` already handles macro-level node failures (slow, stateful retries with checkpointing). `tenacity` handles micro-level fast-retries for transient 429s before LangGraph even sees the error. The circuit breaker is a third, orthogonal concern — it prevents a sustained outage from causing every incoming webhook to queue up and hang for the full retry duration before failing.
  - **Decorator order matters:** `@llm_circuit_breaker` (outer) wraps `@retry_with_jitter` (inner). Python applies decorators bottom-up, so the execution flow is: *check if circuit is open → if closed, try with retries → record outcome in the breaker*. The reversed order (retry outer, breaker inner) would waste retry attempts against an already-open breaker.
  - **`retry_if_exception_type(ResourceExhausted)` over blanket retry:** Only 429 Rate Limits warrant a retry. A `400 Bad Request` (malformed prompt) or `403 Forbidden` (invalid API key) should fail immediately — retrying them is futile and wastes time and money.
  - **`reraise=True`:** After tenacity exhausts its attempts, the original exception is re-raised. This allows LangGraph's `RetryPolicy` to catch it at the node level, checkpoint the failure, and apply its own backoff — ensuring the two retry layers are complementary rather than competing.

