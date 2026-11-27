"""Gemini alternative to analyzer.py, for proof-of-concept testing on the free tier.

Same prompts, same BidAssessment output. Gemini has no per-document title, so
each PDF is preceded by a text label naming the file; the model cites from that.
Note: free-tier requests may be used by Google to improve its products.
"""

import base64
import time
from datetime import date

import httpx
from pydantic import BaseModel, ValidationError

from bidtriage.analyzer import M, AnalysisError, load_prompts, system_text, user_text
from bidtriage.attachments import Skipped
from bidtriage.ai_limit import limited
from bidtriage.models import Bid
from bidtriage.schema import BidAssessment

DEFAULT_GEMINI_MODEL = "gemini-3.6-flash"
# When a model stays busy ("high demand" 503, or its free quota is used up) after the retries, try these next.
FALLBACK_GEMINI_MODELS = ("gemini-3.7-flash", "gemini-3.8-flash")
BUSY_CODES = {429, 500, 503, 504}
# Gemini's limit for a request with inline file data is 20 MB.
MAX_INLINE_BYTES = 19 * 1024 * 1024
OK_FINISH = {"STOP", "FINISH_REASON_UNSPECIFIED"}
# The SDK's retry covers HTTP error codes, not a connection dropped mid-reply; retry those here.
REQUEST_TIMEOUT_MS = 15 * 60 * 1000   # a full response draft takes ~7 min; allow headroom
SDK_ATTEMPTS = 3                      # the SDK retries 429/5xx, timeouts and connect errors itself
NETWORK_ATTEMPTS = 3
NETWORK_RETRY_DELAY = 20
# Worst case for a stuck connection: SDK_ATTEMPTS x 15 min = 45 min, after which the job fails visibly.
DROPPED = (httpx.RemoteProtocolError, httpx.ReadError)


def _generate_with_reconnect(client, request: dict):
    """Retry only a connection dropped mid-reply, which the SDK's own retry does not cover."""
    for attempt in range(1, NETWORK_ATTEMPTS + 1):
        try:
            return client.models.generate_content(**request)
        except DROPPED:
            if attempt == NETWORK_ATTEMPTS:
                raise
            time.sleep(NETWORK_RETRY_DELAY * attempt)


def gemini_request(system: str, blocks: list[dict], text: str, schema: type[BaseModel], *,
                   model: str, effort: str) -> dict:
    from google.genai import types

    parts = []
    for b in blocks:
        if b["type"] == "document":
            parts.append(types.Part.from_text(text=f"=== Document: {b['title']} ==="))
            parts.append(types.Part.from_bytes(data=base64.b64decode(b["source"]["data"]),
                                               mime_type=b["source"]["media_type"]))
        else:
            parts.append(types.Part.from_text(text=b["text"]))
    parts.append(types.Part.from_text(text=text))
    level = {"low": "LOW", "medium": "MEDIUM"}.get(effort, "HIGH")
    config = types.GenerateContentConfig(
        system_instruction=system,
        response_mime_type="application/json",
        response_json_schema=schema.model_json_schema(),
        thinking_config=types.ThinkingConfig(thinking_level=level),
    )
    return {"model": model, "contents": parts, "config": config}


def build_gemini_request(bid: Bid, blocks: list[dict], skipped: list[Skipped], *, model: str, effort: str,
                         today: date, system_prompt: str, profile: str) -> dict:
    return gemini_request(system_text(system_prompt, profile), blocks, user_text(bid, blocks, skipped, today),
                          BidAssessment, model=model, effort=effort)


def analyze_gemini(bid: Bid, blocks: list[dict], skipped: list[Skipped] | None = None, *, client=None,
                   model: str = DEFAULT_GEMINI_MODEL, effort: str = "high",
                   today: date | None = None) -> BidAssessment:
    system_prompt, profile = load_prompts()
    return call_gemini(system_text(system_prompt, profile), blocks,
                       user_text(bid, blocks, skipped or [], today or date.today()), BidAssessment,
                       client=client, model=model, effort=effort)


@limited
def call_gemini(system: str, blocks: list[dict], text: str, schema: type[M], *, client=None,
                model: str = DEFAULT_GEMINI_MODEL, effort: str = "high", label: str = "assessment") -> M:
    """One structured Gemini call; returns `schema` validated, or raises AnalysisError."""
    size = sum(len(b["source"]["data"]) * 3 // 4 if b["type"] == "document" else len(b["text"].encode())
               for b in blocks)
    if size > MAX_INLINE_BYTES:
        raise AnalysisError(f"attachments ({size / 1_048_576:.1f} MB) are too large for one Gemini request "
                            f"(limit {MAX_INLINE_BYTES / 1_048_576:.0f} MB)")
    from google import genai
    from google.genai import errors, types

    models = [model] + [m for m in FALLBACK_GEMINI_MODELS if m != model]
    try:
        # The free tier often answers 503 "high demand"; back off and retry rather than fail at once.
        # A timeout so a stuck connection fails (and is retried) instead of hanging the job for hours.
        client = client or genai.Client(http_options=types.HttpOptions(
            timeout=REQUEST_TIMEOUT_MS,
            retry_options=types.HttpRetryOptions(attempts=SDK_ATTEMPTS, initial_delay=10, max_delay=120,
                                                 http_status_codes=sorted(BUSY_CODES))))
        for i, name in enumerate(models):
            request = gemini_request(system, blocks, text, schema, model=name, effort=effort)
            try:
                response = _generate_with_reconnect(client, request)
                break
            except errors.APIError as exc:
                # still busy after the retries: try the next model rather than fail the whole job
                if exc.code not in BUSY_CODES or i == len(models) - 1:
                    raise
    except errors.APIError as exc:
        if exc.code in BUSY_CODES:
            raise AnalysisError(f"the AI (Gemini) is overloaded right now (error {exc.code}). This is on Google's "
                                "side and usually passes in a few minutes; please try again.") from exc
        raise AnalysisError(f"Gemini API error {exc.code}: {exc.message}") from exc
    except httpx.HTTPError as exc:
        raise AnalysisError(f"could not reach the Gemini API ({exc}); try again shortly") from exc
    except ValueError as exc:
        if "API key" not in str(exc):
            raise
        raise AnalysisError("no Gemini API key found: set GEMINI_API_KEY (get one at aistudio.google.com)") from exc

    if not response.candidates:
        raise AnalysisError(f"Gemini returned no answer ({response.prompt_feedback}); nothing written")
    finish = response.candidates[0].finish_reason
    finish_name = getattr(finish, "name", str(finish))
    if finish_name not in OK_FINISH:
        raise AnalysisError(f"Gemini stopped with {finish_name}; nothing written")
    try:
        return schema.model_validate_json(response.text or "")
    except ValidationError as exc:
        raise AnalysisError(f"Gemini's reply was not a valid {label}; nothing written ({exc})") from exc
