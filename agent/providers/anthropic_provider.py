"""
agent/providers/anthropic_provider.py
Anthropic Claude adapter for the LLMProvider interface.

Default model: claude-opus-5-5 (the current Opus),
DEFAULT_MODELS["anthropic"] in agent/providers/__init__.py.
Uses adaptive thinking + the effort parameter; both are degraded gracefully if
the configured model doesn't support them. Credentials resolve from the
environment (ANTHROPIC_API_KEY) — never hard-code a key.
"""

from __future__ import annotations

import os

from . import DEFAULT_MODELS
from .base import (
    LLMResponse,
    ProviderError,
    ToolCall,
    ToolSpec,
    Usage,
)


# Input / output price per 1M tokens. Used for the budget controller's USD cap
# and the cost shown on runs and PRs — keep in sync with current pricing
# (https://platform.claude.com/docs/en/about-claude/pricing), treat as
# approximate. A model missing here is costed at _UNKNOWN_PRICE, on the high
# side on purpose, so the spend cap errs towards stopping early.
PRICING: dict[str, tuple[float, float]] = {
    "claude-fable-5-2":  (8.0, 40.0),
    "claude-fable-5-1":  (10.0, 50.0),
    "claude-fable-5":    (10.0, 50.0),
    "claude-opus-5-5":   (4.0, 20.0),
    "claude-opus-5":     (5.0, 25.0),
    "claude-opus-4-8":   (5.0, 25.0),
    "claude-opus-4-7":   (5.0, 25.0),
    "claude-opus-4-6":   (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5":   (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-haiku-5-5":  (0.10, 0.50),
    "claude-haiku-4-5":  (1.0, 5.0),
}
_UNKNOWN_PRICE = (5.0, 25.0)

# Models priced higher for a prompt above a size: (threshold, (in, out)).
# Claude Haiku 5.5 costs $0.50 / $2.50 for a prompt over 100K tokens.
_LONG_PROMPT_PRICING: dict[str, tuple[int, tuple[float, float]]] = {
    "claude-haiku-5-5": (100_000, (0.50, 2.50)),
}

# Models that accept output_config.effort. Anything not listed gets no effort
# parameter, so we never 400.
_EFFORT_MODELS = {
    "claude-fable-5-2", "claude-fable-5-1", "claude-fable-5",
    "claude-opus-5-5", "claude-opus-5",
    "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-opus-4-5",
    "claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6",
    "claude-haiku-5-5",
}
# Models that take thinking={"type": "adaptive"}. On the 5.x models it is also
# what they do when the parameter is left out; Opus 4.6-4.8 and Sonnet 4.6
# need it sent to think at all.
_ADAPTIVE_THINKING_MODELS = {
    "claude-fable-5-2", "claude-fable-5-1", "claude-fable-5",
    "claude-opus-5-5", "claude-opus-5",
    "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6",
    "claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6",
    "claude-haiku-5-5",
}
# Models known not to think unless asked with a budget. Every other model
# (the adaptive ones above and any newer id) may think by default.
_NON_THINKING_PREFIXES = ("claude-3", "claude-haiku-4-5", "claude-sonnet-4-5",
                          "claude-opus-4-5", "claude-opus-4-1", "claude-opus-4-0",
                          "claude-sonnet-4-0")

# Thinking tokens count against max_tokens. The callers size max_tokens for
# the answer alone (the Reviewer asks for 1,024), so a model that thinks
# first could spend the whole limit thinking and return a cut-off answer.
# This many tokens are added on top of the caller's limit for a thinking
# model; they are billed only if used. Same idea as GEMINI_THINKING_BUDGET in
# the Gemini adapter. 0 adds nothing.
ANTHROPIC_THINKING_HEADROOM = int(os.getenv("ANTHROPIC_THINKING_HEADROOM", "8192"))


def _thinks(model: str) -> bool:
    return not model.startswith(_NON_THINKING_PREFIXES)


class AnthropicProvider:
    """Concrete LLMProvider backed by the official `anthropic` SDK."""

    name = "anthropic"

    def __init__(
        self,
        model: str | None = None,
        effort: str | None = None,
        # One retry, then let the agent's model fallback take over rather than
        # spending wall-clock on backoff inside a single call. See the matching
        # note in gemini_provider.
        max_retries: int = int(os.getenv("ANTHROPIC_MAX_RETRIES", "1")),
        # Room for a thinking model to think and then answer in one
        # non-streaming call (see ANTHROPIC_THINKING_HEADROOM).
        timeout: float = 300.0,
    ) -> None:
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - dependency guard
            raise ProviderError(
                "The 'anthropic' package is required for LLM_PROVIDER=anthropic. "
                "Install it: pip install anthropic"
            ) from e

        self._anthropic = anthropic
        # Without a model, this provider's default, never $LLM_MODEL as is:
        # get_provider() resolves LLM_MODEL and drops an id that names another
        # provider's model, which a read here would send to the Anthropic API.
        self.model = model or DEFAULT_MODELS[self.name]
        self.effort = effort or os.getenv("LLM_EFFORT", "high")
        # The SDK auto-retries 429/5xx with backoff; bump the ceiling a little.
        self.client = anthropic.Anthropic(max_retries=max_retries, timeout=timeout)

    # ── core call ────────────────────────────────────────────────────────────

    def complete(
        self,
        *,
        system: str,
        messages: list,
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> LLMResponse:
        if _thinks(self.model) and ANTHROPIC_THINKING_HEADROOM > 0:
            max_tokens = max_tokens + ANTHROPIC_THINKING_HEADROOM
        kwargs: dict = dict(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
            tools=[self._tool_dict(t) for t in tools],
        )
        if self.model in _ADAPTIVE_THINKING_MODELS:
            kwargs["thinking"] = {"type": "adaptive"}
        if self.model in _EFFORT_MODELS:
            kwargs["output_config"] = {"effort": self.effort}

        resp = self._create_with_fallback(kwargs)

        try:
            text = "".join(
                getattr(b, "text", "") for b in resp.content if b.type == "text"
            )
            tool_calls = [
                ToolCall(id=b.id, name=b.name, args=b.input)
                for b in resp.content
                if b.type == "tool_use"
            ]
            usage = Usage(
                input_tokens=getattr(resp.usage, "input_tokens", 0) or 0,
                output_tokens=getattr(resp.usage, "output_tokens", 0) or 0,
            )
            stop_reason = resp.stop_reason or "end_turn"
        except Exception as e:
            raise ProviderError(f"could not parse Anthropic response: {e}") from e

        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            usage=usage,
            raw=resp.content,
        )

    def _create_with_fallback(self, kwargs: dict):
        """Call messages.create; if the model rejects an optional param
        (effort/thinking), drop those and retry once. All other API errors
        become ProviderError."""
        try:
            return self.client.messages.create(**kwargs)
        except self._anthropic.BadRequestError as e:
            msg = str(e).lower()
            if "effort" in msg or "thinking" in msg or "output_config" in msg:
                kwargs.pop("output_config", None)
                kwargs.pop("thinking", None)
                try:
                    return self.client.messages.create(**kwargs)
                except self._anthropic.APIError as e2:
                    raise ProviderError(f"Anthropic API error: {e2}") from e2
            raise ProviderError(f"Anthropic bad request: {e}") from e
        except self._anthropic.APIError as e:
            raise ProviderError(f"Anthropic API error: {e}") from e

    # ── message construction ──────────────────────────────────────────────────

    def user_message(self, text: str) -> dict:
        return {"role": "user", "content": text}

    def assistant_turn(self, resp: LLMResponse) -> dict:
        # Echo native content (text + thinking + tool_use) so continuation works.
        return {"role": "assistant", "content": resp.raw}

    def tool_result_message(self, results: list[tuple[ToolCall, str, bool]]) -> dict:
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": content,
                    "is_error": is_error,
                }
                for (call, content, is_error) in results
            ],
        }

    # ── accounting ─────────────────────────────────────────────────────────────

    def count_tokens(self, *, system: str, messages: list, tools: list[ToolSpec]) -> int:
        try:
            r = self.client.messages.count_tokens(
                model=self.model,
                system=system,
                messages=messages,
                tools=[self._tool_dict(t) for t in tools],
            )
            return r.input_tokens
        except self._anthropic.APIError as e:
            raise ProviderError(f"Anthropic count_tokens error: {e}") from e

    def cost_usd(self, usage: Usage) -> float:
        p_in, p_out = PRICING.get(self.model, _UNKNOWN_PRICE)
        long = _LONG_PROMPT_PRICING.get(self.model)
        if long and usage.input_tokens > long[0]:
            p_in, p_out = long[1]
        return usage.input_tokens / 1e6 * p_in + usage.output_tokens / 1e6 * p_out

    # ── helpers ────────────────────────────────────────────────────────────────

    @staticmethod
    def _tool_dict(t: ToolSpec) -> dict:
        return {
            "name": t.name,
            "description": t.description,
            "input_schema": t.input_schema,
        }
