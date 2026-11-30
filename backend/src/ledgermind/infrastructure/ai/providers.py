"""Concrete AI providers.

``AnthropicProvider``
    Real Claude calls. Normalises the SDK's exceptions into Ledgermind's error
    taxonomy so the resilience layer can decide retries without importing
    vendor types.

``OfflineProvider``
    A deterministic, zero-cost, no-network provider. It is **not** a fake that
    pretends to be a model: for each supported purpose it returns a
    well-formed, schema-valid response produced by explicit rules, and it
    reports ``model="offline"`` so every caller (and the UI) can see that no
    language model was involved. Anything genuinely requiring language
    understanding degrades honestly -- it returns low confidence or an
    "unsupported" marker rather than inventing an answer.

This is what lets the whole platform run, be demoed and be tested with no API
key and no spend, while the same code path serves real Claude when a key is
configured.
"""

from __future__ import annotations

import hashlib
import json
import time

from ledgermind.core.config import Settings
from ledgermind.core.errors import (
    AIProviderError,
    AIRateLimitedError,
    AITimeoutError,
    MalformedAIOutputError,
)
from ledgermind.core.logging import get_logger
from ledgermind.core.money import Money
from ledgermind.infrastructure.ai.base import (
    AIRequest,
    AIResponse,
    AIUsage,
    approx_tokens,
    price_for,
)

log = get_logger(__name__)


def request_fingerprint(request: AIRequest) -> str:
    """Stable hash identifying an equivalent request, for caching."""
    if request.cache_key_parts:
        basis = "\x1f".join((request.purpose, str(request.smart), *request.cache_key_parts))
    else:
        basis = json.dumps({
            "system": request.system,
            "messages": [(m.role, m.content) for m in request.messages],
            "purpose": request.purpose, "smart": request.smart,
            "max_tokens": request.max_tokens, "temperature": request.temperature,
            "schema": request.json_schema,
        }, sort_keys=True, ensure_ascii=False)
    return hashlib.blake2b(basis.encode("utf-8", "replace"), digest_size=16).hexdigest()


class OfflineProvider:
    """Deterministic provider used when no AI key is configured."""

    name = "offline"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def model_for(self, smart: bool) -> str:
        return "offline"

    async def complete(self, request: AIRequest) -> AIResponse:
        text = self._respond(request)
        usage = AIUsage(
            input_tokens=approx_tokens(request.system + "".join(m.content for m in request.messages)),
            output_tokens=approx_tokens(text),
        )
        return AIResponse(text=text, model="offline", usage=usage, cost=Money.zero("USD"), latency_ms=0)

    def _respond(self, request: AIRequest) -> str:
        """Produce a schema-valid response per purpose, by rule."""
        if request.json_schema is None:
            # Free-text purposes (narratives/explanations) get a clearly-marked
            # deterministic summary rather than invented prose.
            last = request.messages[-1].content if request.messages else ""
            return f"[offline] {_first_sentences(last, 2)}"

        purpose = request.purpose
        if purpose == "agent_plan":
            # The agent planner falls back to "no tool call"; the application
            # layer then uses its deterministic intent router instead.
            return json.dumps({"tool": None, "arguments": {}, "rationale": "offline provider: no model planning available"})
        if purpose == "classify":
            return json.dumps({"label": "unknown", "confidence": 0.0, "rationale": "offline provider"})
        if purpose == "extract_invoice":
            # Extraction has a real deterministic implementation in the
            # application layer; the provider itself declines rather than guess.
            return json.dumps({"unsupported": True, "reason": "offline provider does not perform model extraction"})
        return json.dumps({"unsupported": True, "reason": f"offline provider has no rule for purpose '{purpose}'"})

    async def aclose(self) -> None:
        return None


class AnthropicProvider:
    """Real Claude provider."""

    name = "anthropic"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        from anthropic import AsyncAnthropic

        kwargs: dict = {"api_key": settings.anthropic_api_key, "max_retries": 0,
                        "timeout": settings.ai_timeout_seconds}
        if settings.anthropic_base_url:
            kwargs["base_url"] = settings.anthropic_base_url
        self._client = AsyncAnthropic(**kwargs)

    def model_for(self, smart: bool) -> str:
        return self.settings.ai_model_smart if smart else self.settings.ai_model_fast

    async def complete(self, request: AIRequest) -> AIResponse:  # pragma: no cover - needs network
        import anthropic

        model = self.model_for(request.smart)
        system = request.system
        if request.json_schema is not None:
            system = (f"{system}\n\nRespond with ONLY a single JSON object matching this schema, no prose:\n"
                      f"{json.dumps(request.json_schema)}")
        started = time.monotonic()
        try:
            message = await self._client.messages.create(
                model=model, system=system, max_tokens=request.max_tokens,
                temperature=request.temperature,
                messages=[{"role": m.role, "content": m.content} for m in request.messages],
            )
        except anthropic.APITimeoutError as exc:
            raise AITimeoutError("AI provider timed out", details={"model": model}) from exc
        except anthropic.RateLimitError as exc:
            raise AIRateLimitedError("AI provider rate limited", retry_after=_retry_after(exc)) from exc
        except anthropic.AuthenticationError as exc:
            raise AIProviderError("AI provider rejected credentials") from exc
        except anthropic.BadRequestError as exc:
            raise MalformedAIOutputError(f"provider rejected request: {exc}") from exc
        except (anthropic.APIConnectionError, anthropic.InternalServerError) as exc:
            raise AIProviderError(f"AI provider error: {type(exc).__name__}") from exc

        text = "".join(b.text for b in message.content if getattr(b, "type", None) == "text")
        usage = AIUsage(message.usage.input_tokens, message.usage.output_tokens)
        return AIResponse(text=text, model=model, usage=usage, cost=price_for(model, usage),
                          latency_ms=int((time.monotonic() - started) * 1000))

    async def aclose(self) -> None:  # pragma: no cover
        await self._client.close()


def _retry_after(exc: object) -> float:  # pragma: no cover - header parsing
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "headers", None):
        header = response.headers.get("retry-after")
        if header:
            try:
                return float(header)
            except ValueError:
                return 2.0
    return 2.0


def _first_sentences(text: str, count: int) -> str:
    parts = [p.strip() for p in text.replace("\n", " ").split(".") if p.strip()]
    return ". ".join(parts[:count]) + ("." if parts else "")


def parse_json_response(text: str) -> dict:
    """Tolerant JSON extraction from a model response."""
    candidate = (text or "").strip()
    if candidate.startswith("```"):
        candidate = candidate.strip("`")
        if candidate.lower().startswith("json"):
            candidate = candidate[4:]
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass
    start, end = candidate.find("{"), candidate.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(candidate[start : end + 1])
        except json.JSONDecodeError as exc:
            raise MalformedAIOutputError("AI returned unparseable JSON", details={"sample": candidate[:200]}) from exc
    raise MalformedAIOutputError("AI returned no JSON object", details={"sample": candidate[:200]})


def build_provider(settings: Settings):
    if settings.ai_provider == "anthropic":
        return AnthropicProvider(settings)
    return OfflineProvider(settings)
