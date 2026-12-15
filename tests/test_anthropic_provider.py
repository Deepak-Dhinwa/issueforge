"""
tests/test_anthropic_provider.py
What the Claude adapter sends for current models, and what it charges.

A fake client records the request; no network and no API key.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.providers import anthropic_provider as ap
from agent.providers.base import Usage


class _FakeMessages:
    def __init__(self):
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="thinking", thinking=""),
                     SimpleNamespace(type="text", text='{"verdict": "approve"}')],
            usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
            stop_reason="end_turn",
        )


def _provider(model: str, effort: str = "medium") -> tuple[ap.AnthropicProvider, _FakeMessages]:
    p = ap.AnthropicProvider(model=model, effort=effort)
    fake = _FakeMessages()
    p.client = SimpleNamespace(messages=fake)
    return p, fake


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"])
def test_current_models_get_adaptive_thinking_effort_and_headroom(model):
    p, fake = _provider(model)
    resp = p.complete(system="s", messages=[p.user_message("hi")], tools=[], max_tokens=1024)
    sent = fake.calls[0]
    assert sent["thinking"] == {"type": "adaptive"}
    assert sent["output_config"] == {"effort": "medium"}
    # The Reviewer asks for 1,024: thinking gets room on top, so it cannot
    # crowd the answer out.
    assert sent["max_tokens"] == 1024 + ap.ANTHROPIC_THINKING_HEADROOM
    assert resp.text == '{"verdict": "approve"}'
    # Never a parameter current models reject.
    assert "temperature" not in sent and "tool_choice" not in sent
    assert sent["thinking"].get("type") != "disabled"


def test_older_non_thinking_model_gets_a_plain_request():
    p, fake = _provider("claude-haiku-4-5")
    p.complete(system="s", messages=[p.user_message("hi")], tools=[], max_tokens=1024)
    sent = fake.calls[0]
    assert "thinking" not in sent and "output_config" not in sent
    assert sent["max_tokens"] == 1024


def test_headroom_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(ap, "ANTHROPIC_THINKING_HEADROOM", 0)
    p, fake = _provider("claude-sonnet-5-5")
    p.complete(system="s", messages=[p.user_message("hi")], tools=[], max_tokens=1024)
    assert fake.calls[0]["max_tokens"] == 1024


@pytest.mark.parametrize("model, usage, expected", [
    ("claude-sonnet-5-5", Usage(1_000_000, 100_000), 2.0 + 1.0),
    ("claude-haiku-5-5", Usage(50_000, 10_000), 0.005 + 0.005),
    # Haiku 5.5 costs more for a prompt over 100K tokens.
    ("claude-haiku-5-5", Usage(200_000, 10_000), 0.10 + 0.025),
    ("claude-opus-5-5", Usage(100_000, 10_000), 0.4 + 0.2),
])
def test_cost_uses_current_prices(model, usage, expected):
    p, _ = _provider(model)
    assert p.cost_usd(usage) == pytest.approx(expected)


def test_unknown_model_is_costed_on_the_high_side():
    p, _ = _provider("claude-some-future-model")
    assert p.cost_usd(Usage(1_000_000, 0)) == pytest.approx(ap._UNKNOWN_PRICE[0])


def test_every_priced_current_model_is_known_to_think_and_take_effort():
    for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"):
        assert model in ap.PRICING
        assert model in ap._EFFORT_MODELS
        assert model in ap._ADAPTIVE_THINKING_MODELS
