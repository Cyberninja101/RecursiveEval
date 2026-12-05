"""Hard budgets with reservations, and the append-only ledger.

Every charge is reserved at its worst case BEFORE the work runs, then settled at
the actual cost. Budgets chain to a parent (an RSI generation's meta budget), so a
child run can never push its parent over the limit either.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path

_LOCK = threading.RLock()  # one lock for all budgets: reservations walk the parent chain


class BudgetExhausted(Exception):
    pass


class Budget:
    def __init__(self, limit_usd: float, parent: "Budget | None" = None, name: str = ""):
        self.limit = float(limit_usd)
        self.parent = parent
        self.name = name
        self.spent = 0.0
        self.reserved = 0.0

    def remaining(self) -> float:
        return self.limit - self.spent - self.reserved

    def chain(self):
        b = self
        while b is not None:
            yield b
            b = b.parent

    def reserve(self, usd: float) -> "Reservation":
        usd = max(0.0, float(usd))
        with _LOCK:
            for b in self.chain():
                if usd > b.remaining() + 1e-12:
                    raise BudgetExhausted(
                        f"budget '{b.name}': request needs up to ${usd:.4f}, remaining ${b.remaining():.4f}"
                    )
            for b in self.chain():
                b.reserved += usd
        return Reservation(self, usd)

    def snapshot(self) -> dict:
        with _LOCK:
            return {"limit_usd": self.limit, "spent_usd": self.spent, "reserved_usd": self.reserved,
                    "remaining_usd": self.remaining()}


class Reservation:
    def __init__(self, budget: Budget, usd: float):
        self.budget = budget
        self.usd = usd
        self.open = True

    def settle(self, actual_usd: float) -> float:
        """Replace the hold with the actual charge. Returns the overrun (actual above hold), normally 0."""
        if not self.open:
            raise RuntimeError("reservation already settled")
        actual_usd = max(0.0, float(actual_usd))
        with _LOCK:
            for b in self.budget.chain():
                b.reserved -= self.usd
                b.spent += actual_usd
            self.open = False
        return max(0.0, actual_usd - self.usd)

    def release(self) -> None:
        self.settle(0.0)


class Ledger:
    """Append-only JSONL. kind in {think, read, verify}; phase in {task, meta}.

    README bucket 'meta' = every row with phase == 'meta' (derived in the summary),
    so kind and phase stay separate fields here.
    """

    def __init__(self, path: Path, run_id: str, parent_id: str | None, phase: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.run_id, self.parent_id, self.phase = run_id, parent_id, phase
        self._lock = threading.Lock()
        self._f = self.path.open("a")
        self.totals: dict[str, float] = defaultdict(float)

    def append(self, kind: str, usd: float, units: float, unit: str, **fields) -> dict:
        row = {"t_wall": time.time(), "run_id": self.run_id, "parent_id": self.parent_id,
               "phase": self.phase, "kind": kind, "usd": usd, "units": units, "unit": unit, **fields}
        with self._lock:
            if self._f.closed:  # a charge that settled after close-out: still recorded, and flagged
                row["late"] = True
                self._f = self.path.open("a")
            self._f.write(json.dumps(row) + "\n")
            self._f.flush()
            self.totals[kind] += usd
        return row

    def close(self) -> None:
        with self._lock:
            if not self._f.closed:
                self._f.close()


class JsonlLog:
    """Thread-safe append-only JSONL (verify.jsonl, incumbents.jsonl, ...)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, row: dict) -> None:
        with self._lock, self.path.open("a") as f:
            f.write(json.dumps(row) + "\n")

    def read(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"
