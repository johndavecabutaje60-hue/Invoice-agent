"""Shared test helpers. Tests run offline: Claude's replies come from tests/fixtures/recorded/."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from invoice_agent.models import InvoiceExtraction

FIXTURES = Path(__file__).parent / "fixtures"
INVOICES = FIXTURES / "invoices"
EXPECTED = FIXTURES / "expected"
RECORDED = FIXTURES / "recorded"
SAMPLE_NAMES = sorted(p.name for p in INVOICES.iterdir() if p.suffix in {".pdf", ".png"})


def load_recorded(stem: str) -> SimpleNamespace:
    """A recorded Claude reply, shaped like the SDK's parsed message."""
    raw = json.loads((RECORDED / f"{stem}.json").read_text("utf-8"))
    return SimpleNamespace(
        model=raw["model"],
        stop_reason=raw["stop_reason"],
        parsed_output=InvoiceExtraction.model_validate(raw["parsed_output"]),
    )


def load_expected(stem: str) -> dict[str, Any]:
    return json.loads((EXPECTED / f"{stem}.json").read_text("utf-8"))


class FakeClient:
    """Stands in for anthropic.Anthropic(). Replays recorded replies; never calls the API."""

    def __init__(self, replies: dict[str, SimpleNamespace] | None = None) -> None:
        self.replies = replies or {}
        self.calls: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))

    def _parse(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        # Find which fixture is being sent by matching its base64 payload.
        data = kwargs["messages"][0]["content"][0]["source"]["data"]
        for key, reply in self.replies.items():
            if key == data:
                return reply
        raise AssertionError("FakeClient got a document it has no recorded reply for")


@pytest.fixture
def fake_client_for_samples() -> FakeClient:
    import base64

    replies = {}
    for name in SAMPLE_NAMES:
        data = base64.standard_b64encode((INVOICES / name).read_bytes()).decode("ascii")
        replies[data] = load_recorded(Path(name).stem)
    return FakeClient(replies)
