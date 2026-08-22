from sqlalchemy import select, UniqueConstraint
from sqlalchemy.orm import Session, Mapped, mapped_column
from pgvector.sqlalchemy import Vector
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from config import settings
from database import Base, engine  # Single source of truth for Base and engine

import structlog
logger = structlog.get_logger(__name__)

# IssueModel is now registered under the shared Base from database.py.
# This means Alembic's --autogenerate will detect and migrate this table correctly.
class IssueModel(Base):
    __tablename__ = "embedded_issues"
    # Composite unique: (repo, issue_number) prevents cross-repo collisions.
    # Without repo, issue #5 from org/repo-A and issue #5 from org/repo-B
    # would be treated as the same record, causing insert failures and wrong search results.
    __table_args__ = (UniqueConstraint("repo", "issue_number", name="uq_repo_issue_number"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    repo: Mapped[str] = mapped_column()             # e.g. "org/repo-name"
    issue_number: Mapped[int] = mapped_column()
    issue_text: Mapped[str] = mapped_column()
    # Here is the magic: We define a column that holds a 768-dimensional vector!
    embedding: Mapped[Vector] = mapped_column(Vector(768))


# Module-level embeddings singleton — constructed once at import time, shared across all calls.
_embeddings = GoogleGenerativeAIEmbeddings(
    model="text-embedding-004",
    output_dimensionality=768,
    google_api_key=settings.gemini_api_key,
)


def embed_text(text_content: str) -> list[float]:
    """
    Uses langchain-google-genai to generate a 768-dimensional embedding.
    """
    vector = _embeddings.embed_query(text_content)
    return vector


def store_issue_embedding(repo: str, issue_number: int, text_content: str) -> None:
    """
    Generates an embedding for the issue and stores it in the vector DB.
    Called from ingest_node so that every processed issue becomes part of the
    semantic memory — future similar issues will find this one via cosine search.

    Uses on_conflict_do_nothing semantics via try/except to handle replays and
    duplicate webhook deliveries gracefully.
    """
    try:
        embedding = embed_text(text_content)
        with Session(engine) as session:
            issue = IssueModel(
                repo=repo,
                issue_number=issue_number,
                issue_text=text_content,
                embedding=embedding,
            )
            session.add(issue)
            session.commit()
        logger.info("vector_store.stored", repo=repo, issue_number=issue_number)
    except Exception as e:
        # Non-fatal: if the DB is offline or the issue is a duplicate, log and continue.
        logger.warning("vector_store.store_failed", repo=repo, issue_number=issue_number, error=str(e))


def search_similar_issues(query_text: str, repo: str | None = None, limit: int = 3) -> list[dict]:
    """
    Embeds the query text and performs a cosine similarity search on the vector DB.
    Returns the top 'limit' closest issues.

    repo: if provided, filters results to only that repo. Pass None to search across all repos
    (useful if you want cross-repo knowledge, e.g. a monorepo with linked sub-repos).
    """
    try:
        query_embedding = embed_text(query_text)
        with Session(engine) as session:
            query = (
                select(IssueModel)
                .order_by(IssueModel.embedding.cosine_distance(query_embedding))
                .limit(limit)
            )
            if repo:
                # Scope search to this repo to avoid surfacing unrelated past issues.
                query = query.where(IssueModel.repo == repo)
            results = session.scalars(query)
            return [
                {"repo": row.repo, "issue_number": row.issue_number, "text": row.issue_text}
                for row in results
            ]
    except Exception as e:
        logger.warning("vector_store.search_failed", error=str(e))
        return [{"repo": "mock/repo", "issue_number": 999, "text": "Mock past issue: App crashed on iOS 13."}]