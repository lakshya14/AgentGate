# AgentGate 🤖

An **event-driven, autonomous GitHub issue triage agent** built with LangGraph, FastAPI, and Discord for human-in-the-loop approvals.

AgentGate listens for incoming GitHub webhook events, runs each new issue through a multi-step AI pipeline (ingest → classify → research → draft action), pauses to send a Discord approval request, then executes the approved action on GitHub.

### 📸 How it works
<div align="center">
  <img src="./agentGateDiscord.png" alt="AgentGate Discord Interaction" width="45%" />
  <img src="./agentgateFinal.png" alt="AgentGate Final Action" width="35%"  />
</div>

---

## Table of Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Tech Stack](#tech-stack)
- [Project Structure](#project-structure)
- [Agent Pipeline](#agent-pipeline)
- [API Endpoints](#api-endpoints)
- [Setup & Installation](#setup--installation)
- [Environment Variables](#environment-variables)
- [Running Locally](#running-locally)
- [Current Status](#current-status)

---

## Overview

When a new issue is opened on a GitHub repository, AgentGate:

1. **Receives** the webhook event and persists the raw payload to Postgres (immutable event log).
2. **Ingests** the issue data, extracts a structured summary, and **stores its embedding** in pgvector so future issues benefit from it.
3. **Classifies** severity and suggests labels using a Gemini LLM.
4. **Researches** similar past issues via pgvector cosine-similarity search, scoped to the same repository.
5. **Drafts** a proposed action (`close`, `wait_for_human`) with a confidence score, then branches:
   - **High confidence (≥ 95%)** → executes immediately, notifies Discord as FYI (no buttons).
   - **Lower confidence + actionable** → pauses, sends Discord **Approve / Reject / Open Issue** buttons.
   - **Informational** (`wait_for_human`) → sends a notification-only Discord embed and ends.
6. **Resumes** after human approval and executes the action on GitHub (or cancels on rejection).
7. **Logs** every action to an audit table, tracking whether the executor was `human` or `agent`.

---

## Architecture

```
GitHub Webhook
      │
      ▼
┌─────────────────────────────────────────────────────────────────┐
│  FastAPI  (main.py)  — graph + pool compiled once at startup    │
│  ┌──────────────────┐   ┌──────────────────────────────────┐   │
│  │ /webhook/github  │   │ /discord/interactions            │   │
│  │ /replay/:id      │   │  resumes paused graph runs       │   │
│  └────────┬─────────┘   └────────────────┬─────────────────┘   │
│           │  persists raw event           │ injects approval     │
│           ▼                              ▼                      │
│  ┌─────────────────┐   ┌──────────────────────────────────────┐ │
│  │  Postgres DB    │   │  LangGraph Agent (agent/)            │ │
│  │  github_events  │   │  ingest → classify → research        │ │
│  │  audit_logs     │   │      → draft_action                  │ │
│  │  embedded_issues│   │           │                          │ │
│  │  (checkpoints)  │   │    ┌──────┴──────────────────┐       │ │
│  └─────────────────┘   │    │ confidence ≥ 95%?        │       │ │
│                         │    ├── Yes → auto_execute ───┼──► GitHub
│                         │    ├── No  → [INTERRUPT]     │       │ │
│                         │    │    human clicks button   │       │ │
│                         │    │    → execute_action ─────┼──► GitHub
│                         │    └── wait_for_human → END ──┼──► Discord (FYI)
│                         │                               │       │ │
│                         └───────────────────────────────┘       │ │
└─────────────────────────────────────────────────────────────────┘
```

State is persisted in Postgres via `AsyncPostgresSaver` (LangGraph checkpointer), enabling the graph to survive server restarts between the interrupt and the human's approval. The compiled graph object is a **singleton** — created once at startup and shared safely across all concurrent webhook requests, with each request isolated by its `thread_id`.

> See [architecture.md](./architecture.md) for deeper architectural decisions, data-flow details, and tradeoffs.

---

## Tech Stack

| Layer | Technology |
|---|---|
| API Framework | FastAPI + Uvicorn |
| Agent Orchestration | LangGraph (StateGraph) |
| LLM | Google Gemini (`gemini-3.6-flash`) |
| Embeddings | Google `text-embedding-004` (768-dim) |
| Database | PostgreSQL (Neon Serverless) |
| Vector Search | pgvector (cosine similarity) |
| ORM | SQLAlchemy 2.0 |
| State Persistence | LangGraph `AsyncPostgresSaver` |
| Discord Integration | Discord Bot API v10 (Ed25519 sig verification) |
| GitHub Integration | GitHub REST API + HMAC-SHA256 webhook verification |
| API Rate Limiting | `slowapi` (IP-based, per-endpoint limits) |
| LLM Resiliency | `tenacity` (Retry + Jitter) + `pybreaker` (Circuit Breaker) |
| Config | pydantic-settings |
| Logging | structlog |
| HTTP Client | httpx (async) |
| Containerisation | Docker + Docker Compose |
| CI/CD & Deployment | GitHub Actions + Fly.io (Scale-to-Zero) |

---

## Project Structure

```
AgentGate/
├── main.py                  # FastAPI app, lifespan, DB pool, router registration
├── config.py                # pydantic-settings — reads from .env
├── database.py              # SQLAlchemy engine + SessionLocal + Base
├── models.py                # ORM models: GithubEvent, AuditLog
├── schemas.py               # Pydantic request/response schemas
├── dependencies.py          # FastAPI dependency: verify_github_signature (HMAC-SHA256)
├── limiter.py               # slowapi Limiter singleton — IP-based rate limiting
│
├── routers/
│   ├── __init__.py
│   ├── github.py            # POST /webhook/github — receives & persists events (10 req/min)
│   └── discord.py           # POST /discord/interactions — handles button clicks, resumes graph (20 req/min)
│
├── agent/
│   ├── state.py             # AgentState TypedDict (full state schema)
│   ├── graph.py             # build_graph() — StateGraph wiring, conditional routing, AsyncPostgresSaver
│   ├── nodes.py             # ingest, classify, research, draft_action, execute_action, auto_execute_action
│   ├── resiliency.py        # tenacity Retry+Jitter + pybreaker Circuit Breaker for LLM calls
│   ├── tools.py             # GitHub REST API helpers (get_issue, post_comment, add_labels, close_issue)
│   ├── notifications.py     # Discord: send_approval_message, send_notification_message, update_approval_message
│   └── vector_store.py      # pgvector: embed, store (per repo), and search similar issues (repo-scoped)
│
├── smoke_test.py            # Basic integration smoke test
├── test_checkpoint.py       # Checkpoint persistence verification
├── practice.py              # Practice / scratch file
├── pyproject.toml           # Project metadata and dependencies
├── .env.example             # Example environment variables
└── architecture.md          # Architectural decisions & tradeoffs
```

---

## Agent Pipeline

The LangGraph `StateGraph` executes the following pipeline. After `draft_action`, the graph branches based on action type and confidence:

```
START
  │
  ▼
ingest_node
  Extracts issue_number, title, body from the raw webhook payload.
  Stores the issue embedding in pgvector (repo-scoped) so future issues benefit from it.
  │
  ▼
classify_node
  Calls Gemini with structured output to produce:
    - severity  (low / medium / high / critical)
    - suggested_labels  (list of GitHub label strings)
  │
  ▼
research_node
  Embeds the issue summary and queries pgvector for the top-3 most similar past issues
  within the same repository.
  │
  ▼
draft_action_node
  Calls Gemini with classification + research context to produce:
    - proposed_action  (close / wait_for_human)
    - action_rationale
    - confidence score  (0.0 – 1.0)
  Then branches:
  │
  ├── confidence ≥ 95% AND actionable (e.g. close)
  │     Sends FYI Discord notification (no buttons)
  │     └─► auto_execute_action_node  (no interrupt — runs immediately)
  │               Executes GitHub action, logs executor='agent'
  │               └─► END
  │
  ├── confidence < 95% AND actionable
  │     Sends Discord Approve/Reject/Open Issue buttons
  │     ─── GRAPH PAUSES (interrupt_before=["execute_action"]) ───
  │     Human clicks button → Discord router resumes graph
  │     └─► execute_action_node
  │               "approve" → executes GitHub action, logs executor='human'
  │               "reject"  → cancels, logs REJECTED
  │               └─► END
  │
  └── informational (wait_for_human)
        Sends notification-only Discord embed (no buttons, orange colour)
        └─► END  (no GitHub mutation)
```

---

## API Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Health check — tests DB connectivity |
| `GET` | `/metrics` | Event counts, action totals, and executor breakdown (human vs agent) |
| `POST` | `/replay/{delivery_id}` | Re-runs the agent on a stored webhook payload (useful for debugging) |
| `POST` | `/webhook/github` | Receives GitHub webhook events (HMAC-SHA256 verified) |
| `POST` | `/discord/interactions` | Handles Discord button interactions (Ed25519 verified) |

---

## Setup & Installation

### Prerequisites

- [Docker](https://docs.docker.com/get-docker/) and [Docker Compose](https://docs.docker.com/compose/install/)
- A Postgres database with the `pgvector` extension enabled (e.g., [Neon](https://neon.tech) — free tier)
- A Discord Bot with Interactions endpoint configured
- A GitHub App or webhook with a shared secret

---

## 🚀 Quickstart — Run Locally with Docker

The fastest way to get the full stack running (API + database) locally.

**1. Clone the repo**
```bash
git clone <repo-url>
cd AgentGate
```

**2. Configure your environment**
```bash
cp .env.example .env
# Fill in your secrets in .env
```

**3. Boot the full stack**
```bash
docker compose up --build
```

This will:
- Build the `agent` image from the `Dockerfile`
- Pull the `ankane/pgvector` image for the `db` service
- Start both containers on a shared internal network
- Expose the API at `http://localhost:8000`

**4. Expose your local server for webhooks** 

Use [ngrok](https://ngrok.com/) or similar to receive real GitHub and Discord events:
```bash
ngrok http 8000
```

Then configure:
- **GitHub Webhook URL**: `https://<ngrok-url>/webhook/github`
- **Discord Interactions URL**: `https://<ngrok-url>/discord/interactions`

---

## ☁️ Live Deployment (Fly.io)

AgentGate is deployed in production on **Fly.io** using a **Scale-to-Zero** architecture. 

* **Webhook Endpoint:** `https://agentgate.fly.dev/webhook/github`
* **CI/CD:** Every push to `main` triggers a GitHub Actions pipeline that runs `ruff` (linting), `mypy` (type-checking), and `pytest` before automatically building and deploying the Docker container.
* **Cost Optimization:** The Fly.io container spins down to zero after inactivity. When a GitHub webhook arrives, Fly's proxy holds the request, cold-starts the FastAPI container in ~2 seconds, processes the agent workflow, and goes back to sleep.

---

## Running Locally (without Docker)

```bash
# Install dependencies and project into an isolated virtual environment
uv sync

# Start the server
uv run uvicorn main:app --reload --port 8000
```

---

## Environment Variables

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

| Variable | Description |
|---|---|
| `GITHUB_WEBHOOK_SECRET` | Shared secret used to verify GitHub webhook HMAC-SHA256 signatures |
| `GITHUB_TOKEN` | Personal Access Token with read/write access to issues |
| `GITHUB_REPO` | Target repository in `owner/repo` format |
| `DATABASE_URL` | PostgreSQL connection string (e.g., `postgresql+psycopg://user:pass@host/db`) |
| `GEMINI_API_KEY` | Google Gemini API key |
| `DISCORD_PUBLIC_KEY` | Discord application public key for Ed25519 signature verification |
| `DISCORD_BOT_TOKEN` | Discord Bot token for sending/editing messages |
| `DISCORD_CHANNEL_ID` | Discord channel ID where approval messages are posted |

---
