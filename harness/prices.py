"""Frozen price sheet: converts tokens and machine-seconds to USD."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from harness import REPO_ROOT

DEFAULT_SHEET = REPO_ROOT / "prices" / "2026-12-05.yaml"


class UnpricedModel(Exception):
    pass


@dataclass(frozen=True)
class LLMPrice:
    input: float         # $ / 1M uncached input tokens
    cached_input: float  # $ / 1M cached input tokens
    output: float        # $ / 1M output tokens (incl. reasoning)


class PriceSheet:
    def __init__(self, data: dict, regime: str = "R1"):
        self.data = data
        self.frozen_on = str(data["frozen_on"])
        self.llm = {k: LLMPrice(**v) for k, v in (data.get("llm") or {}).items()}
        self.machine = data["machine"]
        self.prod_scale = float(self.machine["prod_scale"])
        if regime not in data["regimes"]:
            raise ValueError(f"unknown regime {regime}")
        self.regime = regime
        self.verify_multiplier = float(data["regimes"][regime]["verify_multiplier"])

    @classmethod
    def load(cls, path: str | Path = DEFAULT_SHEET, regime: str = "R1") -> "PriceSheet":
        return cls(yaml.safe_load(Path(path).read_text()), regime)

    # ---- LLM -------------------------------------------------------------
    def llm_price(self, model: str) -> LLMPrice:
        key = model.split("/")[-1].replace(".", "-")  # Vercel ids are dotted: claude-opus-5.5
        if key not in self.llm:
            raise UnpricedModel(f"model {model!r} has no price in the frozen sheet ({self.frozen_on})")
        return self.llm[key]

    def llm_cost(self, model: str, input_tokens: int, cached_tokens: int, output_tokens: int) -> tuple[float, float]:
        """Returns (read_usd, think_usd). input_tokens includes cached_tokens (OpenAI usage convention)."""
        p = self.llm_price(model)
        cached = max(0, min(cached_tokens, input_tokens))
        read = ((input_tokens - cached) * p.input + cached * p.cached_input) / 1e6
        think = output_tokens * p.output / 1e6
        return read, think

    # ---- machines --------------------------------------------------------
    def machine_price_per_hour(self, vcpu: float, mem_mib: float) -> float:
        m = self.machine
        cores = vcpu / m["vcpu_per_core"]
        return (cores * m["cpu_core_per_sec"] + (mem_mib / 1024) * m["mem_gib_per_sec"]) * 3600

    def verify_cost(self, service_spec: dict, loadgen_spec: dict, machine_seconds: float) -> float:
        """Verification is priced as production-size staging hardware (README 2.2)."""
        per_h = self.machine_price_per_hour(**service_spec) + self.machine_price_per_hour(**loadgen_spec)
        return per_h * self.prod_scale * self.verify_multiplier * machine_seconds / 3600

    def infra_cost(self, service_spec: dict, seconds: float) -> float:
        """Infra cost used in SLO efficiency E: tier price x run duration (README 1.2)."""
        return self.machine_price_per_hour(**service_spec) * seconds / 3600

    def public_view(self, tiers: dict[str, dict], loadgen_spec: dict) -> dict:
        """What the loop is told (README: 'The loop is told the price sheet')."""
        return {
            "frozen_on": self.frozen_on,
            "regime": self.regime,
            "llm_usd_per_1m_tokens": {k: vars(v) for k, v in self.llm.items()},
            "tier_price_per_hour": {t: round(self.machine_price_per_hour(**s), 6) for t, s in tiers.items()},
            "verify_usd_per_machine_second": {
                t: self.verify_cost(s, loadgen_spec, 1.0) for t, s in tiers.items()
            },
            "prod_scale": self.prod_scale,
            "verify_multiplier": self.verify_multiplier,
        }
