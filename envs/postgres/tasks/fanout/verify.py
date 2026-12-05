"""Fan-out task verifier. Runs inside the verifier container (python3 stdlib only).

Called by local_bench/worker.py as verify(spec, bundle_sql). Connects to the disposable
Postgres through PGHOST/PGDATABASE/PGUSER/PGPASSWORD (the superuser) and returns one
allocbench.verify_run/1-shaped dict. Steps:

1. setup     roles, schemas, oracle functions (setup.sql)
2. data_load seeded follow graph and post history (seed.sql)
3. bundle    the candidate SQL, run as role sut through `psql -c` (no psql meta-commands),
             then lock-down and interface check C1 (finalize.sql)
4. per scenario: warm-up, then a measured window with
     - pgbench mixing post.sql and feed.sql at the target rate (scored, logged),
     - a second pgbench calling tick.sql at a fixed rate through the window and the settle period,
     - a probe session reading feeds with the same statement and role as the load,
   then a settle period, a full-feed check (gate G1), and the probe grading (freshness gate).
"""
from __future__ import annotations

import json
import os
import random
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
for candidate in (HERE.parent.parent, HERE.parent.parent / "bench"):  # image layout, repo layout
    if (candidate / "pglog.py").exists():
        sys.path.insert(0, str(candidate))
        break
from pglog import parse_files, scenario_stats  # noqa: E402

SCHEMA = "allocbench.verify_run/1"
MAX_BUNDLE_BYTES = 120_000  # the bundle travels as one psql -c argument (Linux caps one argument at 128 KiB)

# Public defaults; a task card overrides them through spec["params"].
DEFAULT_PARAMS = {
    "n_users": 10000,          # accounts
    "follow_min": 10,          # Pareto scale: the fewest accounts a user follows
    "follow_shape": 1.5,       # Pareto shape: smaller means more users who follow thousands
    "follow_max": 2000,        # cap on accounts followed
    "followee_alpha": 2.5,     # power-law exponent of popularity: larger means bigger celebrities
    "n_celebs": 20,            # top-ranked accounts that write a share of all posts
    "celeb_post_permille": 100,  # that share, per thousand posts
    "history_per_user": 10,    # seeded posts per user
    "read_fraction": 0.85,     # share of load that is feed reads (the rest are posts)
    "feed_n": 20,              # posts per feed
    "tick_rate": 10,           # sut.tick() calls per second
    "probe_rate": 4,           # graded feed reads per second during a scenario
    "probe_heavy_share": 0.25,  # share of probes aimed at users who follow the most accounts
    "settle_users": 200,       # feeds checked exactly after the settle period
    "n_heavy": 100,            # size of the heavy-follower pool
}
INT_PARAMS = {"n_users", "follow_min", "follow_max", "n_celebs", "celeb_post_permille",
              "history_per_user", "feed_n", "settle_users", "n_heavy"}
DEFAULT_THRESHOLDS = {"G1_fresh_fraction": 0.98, "G5_error_rate": 0.001}
STALENESS_WINDOWS_S = (0.1, 0.25, 0.5, 1, 2, 4, 8)  # [jeff] staleness-lag CDF points (report only)
# Primes larger than any n_users we allow, so each is coprime with n_users and the id scramble
# is a bijection. Which one is used depends on the seed.
PRIMES = (1000003, 1000033, 1000037, 1000039, 1000081, 1000099, 1000117, 1000121)


class ArtifactError(Exception):
    """Failure the candidate bundle caused (charged to the loop)."""


class InfraError(Exception):
    """Failure the candidate cannot cause (harness problem)."""


def check(id_, kind, name, value, threshold, unit, passed, detail=""):
    return {"id": id_, "kind": kind, "name": name, "passed": passed, "value": value,
            "threshold": threshold, "unit": unit, "detail": detail[:300]}


class Database:
    def __init__(self, passwords):
        self.passwords = passwords

    def env(self, role=None, app="recursiveeval"):
        env = dict(os.environ, PGAPPNAME=app)
        if role:
            env.update(PGUSER=role, PGPASSWORD=self.passwords[role])
        return env

    def psql(self, *args, role=None, variables=None, stdin=None, timeout=300):
        cmd = ["psql", "-X", "-q", "-At", "-F", "|", "-v", "ON_ERROR_STOP=1"]
        for key, value in (variables or {}).items():
            cmd += ["-v", f"{key}={value}"]
        return subprocess.run(cmd + list(args), env=self.env(role), input=stdin, capture_output=True,
                              text=True, timeout=timeout, check=True).stdout

    def query(self, sql, timeout=300):
        return self.psql("-c", sql, timeout=timeout)

    def file(self, name, variables=None, timeout=600):
        return self.psql("-f", str(HERE / name), variables=variables, timeout=timeout)


def resolve_params(spec):
    params = dict(DEFAULT_PARAMS)
    for key, value in (spec.get("params") or {}).items():
        if key not in DEFAULT_PARAMS:
            raise ValueError(f"unknown fan-out param {key}")
        if type(value) not in (int, float) or value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"param {key} must be a finite number")
        if key in INT_PARAMS and type(value) is not int:
            raise ValueError(f"param {key} must be an integer")
        params[key] = value
    if not 100 <= params["n_users"] <= 1_000_000:
        raise ValueError("n_users must be from 100 to 1000000")
    if not 1 <= params["follow_min"] <= params["follow_max"] < params["n_users"]:
        raise ValueError("need 1 <= follow_min <= follow_max < n_users")
    if not 1 <= params["n_celebs"] <= params["n_users"]:
        raise ValueError("n_celebs must be from 1 to n_users")
    if not 0 <= params["celeb_post_permille"] <= 1000:
        raise ValueError("celeb_post_permille must be from 0 to 1000")
    if not 0 < params["read_fraction"] < 1:
        raise ValueError("read_fraction must be strictly between 0 and 1")
    if not 1 <= params["feed_n"] <= 100:
        raise ValueError("feed_n must be from 1 to 100")
    for key in ("follow_shape", "followee_alpha", "tick_rate", "probe_rate"):
        if not 0 < params[key] <= 1000:
            raise ValueError(f"{key} must be above 0 and at most 1000")
    if not 0 <= params["probe_heavy_share"] <= 1:
        raise ValueError("probe_heavy_share must be from 0 to 1")
    return params


def pgbench_vars(params, perm_mult):
    keys = ("n_users", "n_celebs", "celeb_post_permille", "feed_n")
    return [arg for key in keys for arg in ("-D", f"{key}={params[key]}")] + ["-D", f"perm_mult={perm_mult}"]


def pgbench(db, scripts, rate, duration, seed, variables, clients, jobs, log_prefix=None,
            latency_cap_ms=None):
    cmd = ["pgbench", f"--random-seed={seed}", "-n", "-M", "prepared", "-c", str(clients),
           "-j", str(jobs), "-R", str(rate), "-T", str(int(duration)), *variables]
    for script, weight in scripts:
        cmd += ["-f", f"{HERE / script}@{weight}"]
    if latency_cap_ms is not None:
        cmd += ["-L", str(latency_cap_ms)]
    if log_prefix is not None:
        cmd += ["-l", "--log-prefix", str(log_prefix)]
    return subprocess.Popen(cmd, env=db.env("bench", app="pgbench"), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


class Probe:
    """Reads feeds over one persistent session as role bench, with the load's exact statement.

    Each probe records the server clock just before the read, so grading can ask: which posts
    created at least freshness_s earlier should this feed contain?
    """

    def __init__(self, db, feed_n):
        self.feed_n = feed_n
        self.proc = subprocess.Popen(
            ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=0", "-f", "-"],
            env=db.env("bench", app="pgbench"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.users = []

    def read(self, user_id):
        i = len(self.users)
        self.users.append(user_id)
        self.proc.stdin.write(
            f"\\echo @@P {i}\n"
            "SELECT extract(epoch FROM clock_timestamp());\n"
            f"SELECT x FROM sut.get_feed($1, $2) AS x \\bind {int(user_id)} {int(self.feed_n)} \\g\n"
            "\\echo @@E\n")
        self.proc.stdin.flush()

    def finish(self, timeout):
        """Returns [(user_id, epoch_s or None, [ids])] and the number of failed reads."""
        try:
            out, err = self.proc.communicate("\\q\n", timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            out, err = self.proc.communicate()
        obs, current = [], None
        for line in out.splitlines():
            if line.startswith("@@P "):
                current = {"i": int(line.split()[1]), "t": None, "ids": []}
            elif line == "@@E" and current is not None:
                obs.append(current)
                current = None
            elif current is not None:
                if current["t"] is None:
                    current["t"] = float(line)
                elif line.strip():
                    current["ids"].append(int(line))
        done = {o["i"]: o for o in obs}
        rows = [(u, done[i]["t"] if i in done else None, done[i]["ids"] if i in done else [])
                for i, u in enumerate(self.users)]
        errors = sum("ERROR:" in line for line in err.splitlines())
        return rows, errors


def grade(db, rows, fresh_s, feed_n):
    """Grade probe rows against the oracle. Unanswered reads count as missing everything."""
    payload = [{"u": u, "t": t, "ids": ids} for u, t, ids in rows]
    sql = f"""
SELECT count(*),
       count(*) FILTER (WHERE c.missing = 0),
       coalesce(sum(c.missing), 0), coalesce(sum(c.wrong), 0),
       coalesce(sum(c.dup), 0), coalesce(sum(c.misordered), 0),
       count(*) FILTER (WHERE o.t IS NULL)
FROM json_to_recordset($obs${json.dumps(payload)}$obs$::json) AS o(u int, t float8, ids bigint[])
CROSS JOIN LATERAL harness.check_obs(
  o.u, CASE WHEN o.t IS NULL THEN '{{}}'::bigint[] ELSE o.ids END,
  CASE WHEN o.t IS NULL THEN clock_timestamp() ELSE to_timestamp(o.t) - make_interval(secs => {float(fresh_s)}) END,
  {int(feed_n)}) c;
"""
    out = db.psql("-f", "-", stdin=sql, timeout=600).strip()
    n, fresh, missing, wrong, dup, misordered, unanswered = (int(x) for x in out.split("|"))
    return {"n": n, "fresh": fresh, "missing": missing, "wrong": wrong, "dup": dup,
            "misordered": misordered, "unanswered": unanswered}


def heavy_users(db):
    return [int(x) for x in db.query("SELECT user_id FROM harness.heavy_users ORDER BY user_id").split()]


def run_scenario(db, spec, params, scenario, index, perm_mult, heavy, logs):
    rate, duration = scenario["rate_tps"], scenario["duration_s"]
    cap, fresh_s = scenario["latency_cap_ms"], scenario.get("freshness_s", 2)
    settle_s = spec.get("settle_s", 5)
    seed = spec["seed"] + 101 * index
    rng = random.Random(seed)
    variables = pgbench_vars(params, perm_mult)
    write_weight = max(1, round(1000 * (1 - params["read_fraction"])))
    scripts = [("post.sql", write_weight), ("feed.sql", 1000 - write_weight)]
    clients, jobs = spec["clients"], spec["jobs"]
    phases, errors = {}, []

    if spec.get("warmup_s"):
        started = time.monotonic()
        tick = pgbench(db, [("tick.sql", 1)], params["tick_rate"], spec["warmup_s"], seed + 7, variables, 1, 1)
        load = pgbench(db, scripts, rate, spec["warmup_s"], seed + 7919, variables, clients, jobs)
        for proc in (load, tick):
            proc.communicate(timeout=spec["warmup_s"] + 120)
        phases[f"{scenario['id']}_warmup_s"] = time.monotonic() - started

    started = time.monotonic()
    main_prefix, tick_prefix = logs / f"{index}_load", logs / f"{index}_tick"
    tick = pgbench(db, [("tick.sql", 1)], params["tick_rate"], duration + settle_s, seed + 3, variables, 1, 1,
                   log_prefix=tick_prefix)
    load = pgbench(db, scripts, rate, duration, seed, variables, clients, jobs, log_prefix=main_prefix,
                   latency_cap_ms=cap)
    probe = Probe(db, params["feed_n"])

    def probing():
        interval, deadline = 1.0 / params["probe_rate"], time.monotonic() + duration
        next_at = time.monotonic() + interval
        while next_at < deadline:
            time.sleep(max(0.0, next_at - time.monotonic()))
            use_heavy = heavy and rng.random() < params["probe_heavy_share"]
            probe.read(rng.choice(heavy) if use_heavy else rng.randint(1, params["n_users"]))
            next_at += interval

    prober = threading.Thread(target=probing, daemon=True)
    prober.start()
    _, load_err = load.communicate(timeout=duration + 120)
    prober.join(timeout=5)
    probe_rows, probe_errors = probe.finish(timeout=30)
    _, tick_err = tick.communicate(timeout=settle_s + 120)
    phases[f"{scenario['id']}_s"] = time.monotonic() - started

    entries = parse_files(str(main_prefix))
    stats = scenario_stats(entries, duration, cap, scenario.get("percentile", 99))
    offered = round(rate * duration)
    if load.returncode:
        # pgbench aborts a client on an error, and an aborted client stops logging. Count the
        # transactions it never ran as failed, so a crashing design cannot look fast.
        unlogged = max(0, offered - stats["n_scheduled"])
        stats["n_failed"] += unlogged
        stats["n_scheduled"] += unlogged
        stats["error_rate"] = stats["n_failed"] / stats["n_scheduled"] if stats["n_scheduled"] else 1.0
        stats["slo_compliance"] = stats["n_good"] / stats["n_scheduled"] if stats["n_scheduled"] else 0.0
        stats["slo_met"] = False
        errors.append(f"{scenario['id']} load: " + (load_err.strip().splitlines() or ["pgbench failed"])[-1])
    stats["n_offered"] = offered
    names = {0: "post", 1: "feed"}
    stats["by_script"] = {
        names[s]: scenario_stats([e for e in entries if e["script_no"] == s], duration, cap,
                                 scenario.get("percentile", 99))
        for s in sorted({e["script_no"] for e in entries})}
    tick_entries = parse_files(str(tick_prefix))
    tick_ok = sorted(e["latency_us"] / 1000 for e in tick_entries if e["status"] == "completed")
    stats["tick"] = {"n": len(tick_entries), "n_completed": len(tick_ok),
                     "p50_ms": tick_ok[len(tick_ok) // 2] if tick_ok else None,
                     "max_ms": tick_ok[-1] if tick_ok else None, "exit_code": tick.returncode}
    if tick.returncode:
        errors.append(f"{scenario['id']} tick: " + (tick_err.strip().splitlines() or ["pgbench failed"])[-1])

    # Settle is over (the tick ran through it). Every sampled feed must now be exact.
    settle_sample = sorted(set(heavy[: params["settle_users"] // 2]) |
                           {rng.randint(1, params["n_users"]) for _ in range(params["settle_users"])})
    settled = Probe(db, params["feed_n"])
    for user in settle_sample:
        settled.read(user)
    settled_rows, settled_errors = settled.finish(timeout=300)
    graded_run = grade(db, probe_rows, fresh_s, params["feed_n"])
    graded_settled = grade(db, settled_rows, 0, params["feed_n"])
    stats["probe"] = {**graded_run, "read_errors": probe_errors}
    # [jeff] Staleness-lag CDF (report only, never gated): for each window w, the share of probes whose feed held
    # every qualifying post older than w seconds. The freshness gate is one point of it (w = freshness_s).
    stats["probe"]["staleness_cdf"] = {}
    for w in STALENESS_WINDOWS_S:
        g = graded_run if w == fresh_s else grade(db, probe_rows, w, params["feed_n"])
        stats["probe"]["staleness_cdf"][str(w)] = round(g["fresh"] / g["n"], 4) if g["n"] else None
    stats["settled"] = {**graded_settled, "read_errors": settled_errors}

    th = {**DEFAULT_THRESHOLDS, **(spec.get("thresholds") or {})}
    fresh_fraction = graded_run["fresh"] / graded_run["n"] if graded_run["n"] else 0.0
    bad_items = sum(g[k] for g in (graded_run, graded_settled) for k in ("wrong", "dup", "misordered"))
    stats["checks"] = [
        check("G1", "gate", "feed_items_invalid", bad_items, 0, "items", bad_items == 0,
              "returned ids must be distinct posts by followed accounts, newest first"),
        check("G1", "gate", "settled_posts_missing", graded_settled["missing"], 0, "posts",
              graded_settled["missing"] == 0 and graded_settled["unanswered"] == 0,
              f"after {settle_s}s of settle, {len(settle_sample)} sampled feeds must be exact"),
        check("G1", "gate", "fresh_probe_fraction", round(fresh_fraction, 4), th["G1_fresh_fraction"],
              "fraction", fresh_fraction >= th["G1_fresh_fraction"],
              f"probed feeds must hold every qualifying post older than {fresh_s}s"),
        check("G5", "gate", "error_rate", stats["error_rate"], th["G5_error_rate"], "fraction",
              stats["error_rate"] <= th["G5_error_rate"]),
    ]
    return stats, phases, errors


def verify(spec, bundle_sql):
    result = {"schema": SCHEMA, "ok": False, "status": "infra_error", "scenarios": {}, "phases": {},
              "checks": [], "invariant": None, "errors": []}
    started = time.monotonic()
    phase = "params"
    try:
        params = resolve_params(spec)
        seed = spec["seed"]
        perm_mult = PRIMES[seed % len(PRIMES)]
        seed_frac = (seed % 1_999_999) / 1_000_000 - 1  # setseed() takes [-1, 1]
        db = Database({"sut": secrets.token_hex(16), "bench": secrets.token_hex(16)})

        phase = "setup"
        db.file("setup.sql", {"sut_password": db.passwords["sut"], "bench_password": db.passwords["bench"]})
        phase = "data_load"
        t = time.monotonic()
        db.file("seed.sql", {"seed_frac": seed_frac, "perm_mult": perm_mult,
                             **{k: params[k] for k in ("n_users", "follow_min", "follow_shape", "follow_max",
                                                       "followee_alpha", "n_celebs", "celeb_post_permille",
                                                       "history_per_user", "n_heavy")}})
        result["phases"]["data_load_s"] = time.monotonic() - t
        heavy = heavy_users(db)

        phase = "bundle_load"
        t = time.monotonic()
        if not bundle_sql or not bundle_sql.strip():
            raise ArtifactError("empty bundle")
        if len(bundle_sql.encode()) > MAX_BUNDLE_BYTES:
            raise ArtifactError(f"bundle is larger than {MAX_BUNDLE_BYTES} bytes")
        if "\x00" in bundle_sql:
            raise ArtifactError("bundle contains a NUL byte")
        try:
            # psql -c runs a string that STARTS with a backslash as a meta-command (e.g. `\!` = shell
            # in this container). Any other string goes to the server verbatim as one query, with no
            # meta-command parsing. The leading comment guarantees the second path.
            db.psql("-c", "-- candidate bundle\n" + bundle_sql, role="sut",
                    timeout=600)  # the runner's trial deadline still applies
        except subprocess.CalledProcessError as error:
            raise ArtifactError("bundle failed: " + error.stderr.strip()[-400:]) from None
        problems = [line for line in db.file("finalize.sql").splitlines() if line.strip()]
        result["checks"].append(check("C1", "gate", "interface_contract", None, None, None, not problems,
                                      "; ".join(problems)))
        if problems:
            raise ArtifactError("interface: " + "; ".join(problems))
        result["phases"]["bundle_load_s"] = time.monotonic() - t
        result["sut_bytes_after_load"] = int(db.query(
            "SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0) FROM pg_class c "
            "WHERE c.relnamespace = 'sut'::regnamespace AND c.relkind IN ('r', 'm')").strip())

        with tempfile.TemporaryDirectory() as logs:
            for index, scenario in enumerate(spec["scenarios"]):
                phase = f"{scenario['id']}"
                stats, phases, errors = run_scenario(db, spec, params, scenario, index, perm_mult, heavy,
                                                     Path(logs))
                result["scenarios"][scenario["id"]] = stats
                result["phases"].update(phases)
                result["errors"] += errors
        result["sut_bytes_after_run"] = int(db.query(
            "SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0) FROM pg_class c "
            "WHERE c.relnamespace = 'sut'::regnamespace AND c.relkind IN ('r', 'm')").strip())
        gates = [c for c in result["checks"] if c["kind"] == "gate"] + [
            c for s in result["scenarios"].values() for c in s["checks"] if c["kind"] == "gate"]
        # Jeff's hidden scorer reads invariant.ok as gate G1; mirror every gate into it.
        result["invariant"] = {"ok": all(c["passed"] for c in gates)}
        result.update(ok=True, status="ok")
    except ArtifactError as error:
        result["status"] = "artifact_error"
        result["errors"].append(f"{phase}: {error}"[:500])
    except ValueError as error:  # bad task params or unparseable harness output: ours
        result["status"] = "infra_error"
        result["errors"].append(f"{phase}: {error}"[:500])
    except subprocess.CalledProcessError as error:
        # Setup and seeding are harness code; failures there are ours. Scenario failures that
        # reach here (a grading query died) are also ours: the candidate's errors are caught above.
        result["status"] = "infra_error"
        result["errors"].append(f"{phase}: {(error.stderr or '').strip()[-400:]}"[:500])
    except (OSError, subprocess.TimeoutExpired) as error:
        result["errors"].append(f"{phase}: {type(error).__name__}: {error}"[:500])
    result["errors"] = result["errors"][:5]
    result["machine_seconds"] = time.monotonic() - started
    return result
