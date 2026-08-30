import pybreaker
from tenacity import retry, wait_random_exponential, stop_after_attempt, retry_if_exception
from google.api_core.exceptions import ResourceExhausted
from google.genai.errors import ClientError, APIError
from langchain_google_genai.chat_models import ChatGoogleGenerativeAIError

def is_rate_limit_error(exception: BaseException) -> bool:
    if isinstance(exception, (ResourceExhausted, ClientError, APIError)):
        return True
    if isinstance(exception, ChatGoogleGenerativeAIError):
        msg = str(exception).lower()
        return "429" in msg or "resource_exhausted" in msg or "quota" in msg
    return False

# Circuit Breaker: If we get 3 consecutive failures, open the circuit and fail fast for 60 seconds.
# This prevents cascading failures and hammering an already-down LLM provider.
llm_circuit_breaker = pybreaker.CircuitBreaker(fail_max=3, reset_timeout=60)

# Tenacity Retry: Retry on 429 / ResourceExhausted (Rate Limit).
# Uses exponential backoff + jitter to avoid thundering herd problems, max 3 attempts.
# If it exhausts attempts, reraise=True bubbles it up to LangGraph's native RetryPolicy.
retry_with_jitter = retry(
    retry=retry_if_exception(is_rate_limit_error),
    wait=wait_random_exponential(multiplier=2, max=15),
    stop=stop_after_attempt(3),
    reraise=True
)

