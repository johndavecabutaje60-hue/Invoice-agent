"""Settings, read from the environment (.env is loaded by the CLI)."""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"
VALID_EFFORTS = {"low", "medium", "high", "xhigh", "max"}


@dataclass(frozen=True)
class Settings:
    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    max_tokens: int = 16000
    accounting_env: str = "sandbox"

    @classmethod
    def from_env(cls) -> Settings:
        effort = os.environ.get("INVOICE_AGENT_EFFORT", DEFAULT_EFFORT).strip() or DEFAULT_EFFORT
        if effort not in VALID_EFFORTS:
            raise ValueError(f"INVOICE_AGENT_EFFORT must be one of {sorted(VALID_EFFORTS)}")
        return cls(
            model=os.environ.get("INVOICE_AGENT_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL,
            effort=effort,
            accounting_env=os.environ.get("ACCOUNTING_ENV", "sandbox").strip() or "sandbox",
        )
