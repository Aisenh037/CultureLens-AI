import logging
from functools import lru_cache

from google import genai
from google.genai import errors, types
from pydantic import ValidationError

from app.config import settings
from app.schemas.travel import CultureLensResponse

logger = logging.getLogger("app.services.gemini")


# Fast transient failures worth one quick retry. 504 is deliberately absent:
# the SDK sends our timeout to Google as X-Server-Timeout, so a 504 means the
# whole deadline was used up, and retrying would double an already long wait.
RETRYABLE_STATUS_CODES = (429, 500, 502, 503)
# Codes meaning "this model is busy right now": worth trying the fallback model.
BUSY_STATUS_CODES = (429, 503)


class GeminiBusyError(ValueError):
    """Every model we tried was overloaded or rate-limited. Temporary."""


def _is_busy(exc: Exception) -> bool:
    return isinstance(exc, errors.APIError) and getattr(exc, "code", None) in BUSY_STATUS_CODES


def http_options(timeout_ms: int) -> types.HttpOptions:
    """Deadline plus one quick retry on transient errors."""
    return types.HttpOptions(
        timeout=timeout_ms,
        retry_options=types.HttpRetryOptions(
            attempts=2,  # the first try plus one retry
            initial_delay=1.0,
            max_delay=4.0,
            http_status_codes=list(RETRYABLE_STATUS_CODES),
        ),
    )


@lru_cache(maxsize=8)
def _client(api_key: str, timeout_ms: int) -> genai.Client:
    """One client per (key, timeout), reused across requests.

    FastAPI builds a GeminiService per request; caching the client keeps its
    connection pool alive instead of re-creating it every call.
    """
    return genai.Client(api_key=api_key, http_options=http_options(timeout_ms))


class GeminiService:
    """Wrapper around the Google Gen AI SDK (`google-genai`).

    The structured-output schema is the Pydantic `CultureLensResponse` model
    itself: the SDK converts it (including nested models and field
    descriptions) into Gemini's response schema, so there is one source of
    truth for the response shape instead of a hand-maintained copy.
    """

    def __init__(self) -> None:
        self.model = settings.GEMINI_MODEL
        fallback = settings.GEMINI_FALLBACK_MODEL
        self.models = [self.model] + ([fallback] if fallback and fallback != self.model else [])
        # A full structured itinerary takes ~60-90 s to generate; chat replies
        # are short. Separate deadlines keep chat from hanging for minutes.
        self.client = _client(settings.GEMINI_API_KEY, int(settings.GEMINI_ITINERARY_TIMEOUT_SECONDS * 1000))
        self.chat_client = _client(settings.GEMINI_API_KEY, int(settings.GEMINI_CHAT_TIMEOUT_SECONDS * 1000))

    async def generate_structured_itinerary(self, prompt: str) -> CultureLensResponse:
        """Generate an itinerary constrained to the CultureLensResponse schema."""
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=CultureLensResponse,
        )
        response = await self._generate(self.client, prompt, config, "structured generation")
        # `parsed` is populated when the SDK could validate the JSON against the
        # schema. Fall back to validating the raw text ourselves so a schema
        # mismatch surfaces as a clear validation error rather than None.
        if isinstance(response.parsed, CultureLensResponse):
            return response.parsed
        try:
            return CultureLensResponse.model_validate_json(response.text or "")
        except ValidationError as e:
            logger.error("Gemini output did not match CultureLensResponse: %s", e)
            raise ValueError("Gemini returned output that does not match the response schema.") from e

    async def generate_chat_response(self, prompt: str) -> str:
        """Generate conversational text for the interactive tour guide."""
        response = await self._generate(self.chat_client, prompt, None, "chat")
        return (response.text or "").strip()

    async def _generate(self, client, prompt: str, config, label: str):
        """Call the main model; if it is busy, try the fallback model once."""
        last: Exception | None = None
        for model in self.models:
            try:
                return await client.aio.models.generate_content(model=model, contents=prompt, config=config)
            except Exception as e:  # noqa: BLE001 - re-raised below
                last = e
                if _is_busy(e):
                    logger.warning("Gemini model %s busy (%s); trying next model.", model, getattr(e, "code", "?"))
                    continue
                logger.exception("Gemini %s request failed.", label)
                raise ValueError(f"Gemini {label} failed: {e}") from e
        logger.error("All Gemini models busy for %s: %s", label, last)
        raise GeminiBusyError(f"Gemini {label} failed: all models busy ({last})") from last
