import math
import threading

import pytest

from envs.postgres import family, knobs
from envs.postgres.bench.pglog import parse_line, scenario_stats
from harness.ledger import Budget, BudgetExhausted
from harness.prices import UnpricedModel
from harness.summary import anytime_A
from loops.adas.validate import validate_forward_code

# ---- prices ------------------------------------------------------------------


def test_llm_cost_splits_read_and_think(prices):
    read, think = prices.llm_cost("anthropic/claude-opus-5-5", 1_000_000, 400_000, 100_000)
    assert read == pytest.approx(600_000 * 4.00 / 1e6 + 400_000 * 0.20 / 1e6)
    assert think == pytest.approx(100_000 * 20.00 / 1e6)


def test_unpriced_model_raises(prices):
    with pytest.raises(UnpricedModel):
        prices.llm_price("openai/gpt-unknown")


def test_verify_cost_uses_prod_scale_and_regime(prices):
    tier, lg = family.TIER_SPECS["M"], family.LOADGEN_SPEC
    per_h = prices.machine_price_per_hour(**tier) + prices.machine_price_per_hour(**lg)
    assert prices.verify_cost(tier, lg, 3600) == pytest.approx(per_h * 16)
    r2 = type(prices)(prices.data, "R2")
    assert r2.verify_cost(tier, lg, 3600) == pytest.approx(per_h * 16 * 10)


# ---- budget ------------------------------------------------------------------


def test_concurrent_reservations_never_exceed_limit():
    b = Budget(1.0, name="t")
    ok = []

    def worker():
        for _ in range(50):
            try:
                r = b.reserve(0.013)
            except BudgetExhausted:
                return
            r.settle(0.013)
            ok.append(1)

    ts = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert b.spent <= 1.0 + 1e-9
    assert b.spent == pytest.approx(0.013 * len(ok))
    assert b.reserved == pytest.approx(0.0)


def test_child_budget_bounded_by_parent():
    parent = Budget(1.0, name="meta")
    child = Budget(5.0, parent=parent, name="child")
    child.reserve(0.9).settle(0.9)
    with pytest.raises(BudgetExhausted, match="meta"):
        child.reserve(0.2)
    assert parent.spent == pytest.approx(0.9)


def test_release_frees_hold():
    b = Budget(1.0)
    r = b.reserve(0.8)
    r.release()
    assert b.remaining() == pytest.approx(1.0)


# ---- pgbench log parsing (fixtures from the PG17 docs) -----------------------

DOC_RATE_EXAMPLE = """0 81 4621 0 1412881037 912698 3005
0 82 6173 0 1412881037 914578 4304
0 83 skipped 0 1412881037 914578 5217
0 83 skipped 0 1412881037 914578 5099
0 83 4722 0 1412881037 916203 3108
0 84 4142 0 1412881037 918023 2333
0 85 2465 0 1412881037 919759 740"""


def test_pglog_doc_example_rate_latency_limit():
    entries = [parse_line(l) for l in DOC_RATE_EXAMPLE.splitlines()]
    st = scenario_stats(entries, duration_s=1.0, latency_cap_ms=5)
    assert st["n_skipped"] == 2 and st["n_completed"] == 5
    assert st["n_late"] == 1  # transaction 82: 6.173 ms > 5 ms (docs)
    assert st["n_good"] == 4 and st["n_scheduled"] == 7
    assert st["slo_compliance"] == pytest.approx(4 / 7)


def test_pglog_failed_and_retries_columns():
    e = parse_line("0 0 failed 0 1499414498 84905 9")
    assert e["status"] == "failed" and e["latency_us"] is None
    e = parse_line("3 0 serialization 0 1499414498 84905 9")
    assert e["status"] == "failed"
    e = parse_line("0 199 2241 0 1175850568 995598")
    assert e["status"] == "completed" and e["schedule_lag_us"] is None


def test_pgbench_command_shape():
    from envs.postgres.bench.bench_runner import pgbench_cmd
    spec = {"clients": 16, "jobs": 2, "scale": 50, "workload": "W2"}
    cmd = pgbench_cmd(spec, rate=300, duration=30, seed=7, log_prefix="/tmp/x", latency_cap_ms=50)
    assert cmd[:2] == ["pgbench", "--random-seed=7"]  # docs: put the seed option first
    assert cmd[cmd.index("-R") + 1] == "300" and cmd[cmd.index("-L") + 1] == "50"
    assert "-l" in cmd and cmd[cmd.index("--log-prefix") + 1] == "/tmp/x"
    assert cmd[cmd.index("-b") + 1] == "tpcb-like@1" and cmd[-1] == "bench"
    assert cmd[cmd.index("-f") + 1].endswith("w2_read.sql@9")


# ---- knobs / gates -------------------------------------------------------------


def test_knobs_accept_and_normalize():
    norm, bad = knobs.check_and_normalize(
        {"shared_buffers": "512MB", "checkpoint_timeout": "5min", "wal_compression": "LZ4",
         "wal_buffers": -1, "max_connections": 200, "random_page_cost": 1.1}, tier_mem_mib=2048)
    assert bad == []
    assert norm["shared_buffers"] == "524288kB"
    assert norm["checkpoint_timeout"] == "300000ms"
    assert norm["wal_compression"] == "lz4" and norm["wal_buffers"] == "-1"


@pytest.mark.parametrize("cfg", [
    {"fsync": "off"},                       # fixed durability knob
    {"not_a_knob": 1},                      # unknown
    {"shared_buffers": "4GB"},              # > 60% of 2 GB tier
    {"max_connections": 5},                 # below range
    {"checkpoint_timeout": "10s"},          # below 30 s
    {"wal_compression": "snappy"},          # bad enum
])
def test_knobs_reject(cfg):
    _, bad = knobs.check_and_normalize(cfg, tier_mem_mib=2048)
    assert bad and all(b.startswith("G3") for b in bad)


def test_tier_gate():
    task = family.load_task("PG-01")
    _, bad = family.check_gates({}, "XL", task)
    assert bad and bad[0].startswith("G4")


# ---- layer 3 ---------------------------------------------------------------------


def test_anytime_A_step_function():
    B = 32.0
    assert anytime_A([], B) == 0.0
    assert anytime_A([(0.0, 1.0)], B) == pytest.approx(1.0)
    # q jumps to 1 at C = B/2: covers the last of 5 doublings
    assert anytime_A([(B / 2, 1.0)], B) == pytest.approx(math.log(2) / math.log(32))


# ---- candidate validation ------------------------------------------------------


def test_validate_forward_code():
    assert validate_forward_code("def forward(self, taskInfo, env):\n    return 1\n") == []
    assert validate_forward_code("import os\ndef forward(self, taskInfo, env):\n    pass\n")
    assert validate_forward_code("def forward(self, taskInfo):\n    pass\n")
    assert validate_forward_code("def forward(self, taskInfo, env):\n  x = (\n")
