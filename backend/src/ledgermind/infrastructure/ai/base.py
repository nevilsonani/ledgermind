"""AI provider port.

The application depends only on this interface, never on a vendor SDK. Two
implementations ship: ``AnthropicProvider`` (real Claude) and
``OfflineProvider`` (deterministic, no network, no key). Because the port is
narrow -- text and an optional JSON schema in, text out -- the offline provider
can serve the whole system for development, CI and demos at zero cost.

Cost is modelled here so spend can be attributed per tenant and per AI task,
which an AP platform's own finance team will, correctly, ask about.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from ledgermind.core.money import Money


@dataclass(frozen=True, slots=True)
class AIMessage:
    role: str  # "user" | "assistant"
    content: str


@dataclass(frozen=True, slots=True)
class AIRequest:
    system: str
    messages: tuple[AIMessage, ...]
    purpose: str = "generic"          # extract_invoice | agent_plan | explain | classify
    max_tokens: int = 1200
    temperature: float = 0.0
    json_schema: dict | None = None
    smart: bool = False               # route to the stronger model
    cache_key_parts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AIUsage:
    input_tokens: int = 0
    output_tokens: int = 0

    def __add__(self, other: AIUsage) -> AIUsage:
        return AIUsage(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens)


@dataclass(frozen=True, slots=True)
class AIResponse:
    text: str
    model: str
    usage: AIUsage = field(default_factory=AIUsage)
    cost: Money = field(default_factory=lambda: Money.zero("USD"))
    latency_ms: int = 0
    cached: bool = False


# Published per-million-token USD list prices, in one place so the estimator and
# the ledger cannot disagree.
MODEL_PRICING: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5-20251001": (1.0, 5.0),
    "claude-sonnet-5": (3.0, 15.0),
    "claude-opus-5": (15.0, 75.0),
    "offline": (0.0, 0.0),
}
_DEFAULT_PRICE = (3.0, 15.0)


def price_for(model: str, usage: AIUsage) -> Money:
    inp, out = MODEL_PRICING.get(model, _DEFAULT_PRICE)
    dollars = (usage.input_tokens * inp + usage.output_tokens * out) / 1_000_000
    return Money.from_major(f"{dollars:.6f}", "USD")


def approx_tokens(text: str) -> int:
    """Cheap estimate (~4 chars/token) for budgeting, not billing."""
    return max(1, len(text) // 4)


class AIProvider(Protocol):
    name: str

    def model_for(self, smart: bool) -> str: ...

    async def complete(self, request: AIRequest) -> AIResponse: ...

    async def aclose(self) -> None: ...
