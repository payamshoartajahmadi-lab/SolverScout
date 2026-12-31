"""Audit P8-14 artifacts, optionally reading the original JSONL traces. Never evaluates a function."""
import argparse
import csv
from collections import Counter
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = ["sphere_2d", "sphere_2d_replay", "rosenbrock_2d", "shifted_10d", "shifted_30d", "controlled_failure"]
CERT = ["sphere_2d", "sphere_2d_replay", "shifted_5d", "shifted_5d_replay", "shifted_30d", "controlled_failure"]


def read(name):
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def digest(obj):
    s = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(s.encode()).hexdigest()


def read_history(directory, batch_id, config_id, test):
    file = directory / batch_id / config_id / (test["check"] + ".jsonl")
    data = file.read_bytes()
    assert hashlib.sha256(data).hexdigest() == test["history_sha256"]
    rows = [json.loads(line) for line in data.splitlines()]
    assert len(rows) == test["started_evaluations"]
    if rows:
        assert rows[0]["evaluation_kind"] == "library_setup"
        assert all(r["sequence"] == i for i, r in enumerate(rows, 1))
        assert len({r["evaluation_id"] for r in rows}) == len(rows)
        assert len({r["execution_id"] for r in rows}) == 1
        assert len({r["problem_math_hash"] for r in rows}) == 1
        if test["status"] == "passed":
            assert all(-5 <= x <= 5 for r in rows for x in r["x"])
            if test["check"] == "controlled_failure":
                assert len(rows) == 1 and rows[0]["status"] == "failed"
            else:
                assert all(r["status"] == "successful" and math.isfinite(r["objective_raw"]) for r in rows)
    return dict(rows=len(rows), statuses=dict(Counter(r["status"] for r in rows)),
                history_sha256=test["history_sha256"],
                trace_sha256=digest([(r["x"], r["objective_raw"], r["evaluation_kind"]) for r in rows]))


def verify(raw=None):
    if not __debug__:
        raise RuntimeError("Run in normal Python mode to enable all consistency checks.")
    plan = read("numeric-plan.json")
    ledger = read("cost-ledger.json")
    state = read("catalog-manifest.json")
    batches = read("qualification-reports.json")
    timing = read("timing.json")
    identity = digest({k: v for k, v in plan.items() if k not in ("plan_id", "usage", "status")})
    assert identity == "a4193d87a007b2cfd6c8cf2471e1fdf579540cd2521f320a21f03fdce267d8f3"
    assert all(o["plan_id"] == identity for o in (plan, state, ledger, timing))
    assert timing["tested_sha"] == "343c6236c7c9c7873ca0593050c92ecfa5acaaa9"
    assert ledger["status"] == state["status"]
    assert timing["approval_submissions"] == 1 and timing["model_api_calls"] == 0
    assert 0 < timing["elapsed_seconds"] <= plan["max_seconds"] == 1800
    assert not any(ledger["previous_usage"].values()) and not ledger["usage"]["reserved_active"]
    assert plan["catalog_hash"] == state["initial_catalog_hash"]
    assert plan["discovered_count"] == state["discovered_count"] == 234
    targets = {r["config_id"]: r for r in state["targets"]}
    assert len(targets) == len(plan["targets"]) == len(state["targets"]) == 30
    assert len(set(b["qualification_id"] for b in batches)) == len(batches) == ledger["actual_batches"]
    assert len({r["idempotency_key"] for r in ledger["batches"]}) == len(plan["batches"]) == 6
    frozen = {t["config_id"]: t for t in plan["targets"]}
    assert set(frozen) == set(targets)
    reports, costs, traces = {}, {}, {}
    archive = {} if raw else read("history-audit.json")
    observed = Counter()
    for approved, account in zip(plan["batches"], ledger["batches"], strict=True):
        assert all(account[k] == v for k, v in approved.items())
        if not account["qualification_id"]:
            assert account["status"] == "skipped" and not any(account["usage"].values())
            continue
        batch, = [r for r in batches if r["qualification_id"] == account["qualification_id"]]
        for field in ("max_evaluations", "max_seconds", "scope", "config_ids", "status", "failure_code"):
            assert batch[field] == account[field]
        assert batch["status"] == "completed" and not batch["cancel_requested"]
        elapsed = (datetime.fromisoformat(batch["finished_at"]) - datetime.fromisoformat(batch["created_at"])).total_seconds()
        assert 0 < elapsed <= batch["max_seconds"]
        assert batch["reserved_evaluations"] == batch["started_evaluations"] + batch["charged_unknown"] + batch["unused"]
        assert batch["reserved_evaluations"] <= batch["max_evaluations"]
        assert set(account["config_usage"]) == set(batch["config_ids"])
        checks = 0
        for report in batch["reports"]:
            cid = report.get("config_id", report.get("base_config_id"))
            scope = batch["scope"]
            key = (scope, cid)
            assert cid in batch["config_ids"] and key not in reports
            reports[key] = report
            if scope == "base":
                assert report["environment"] == plan["environment"]["environment_id"]
            else:
                assert report["implementation_id"] == targets[cid]["implementation_id"]
                assert report["qualification_id"] == batch["qualification_id"]
                assert report["policy_hash"] == plan["environment"]["policy_hash"]
                assert digest(report["numeric_runtime_fingerprint"]) == report["numeric_runtime_fingerprint_sha256"]
                assert report["numeric_runtime_fingerprint_sha256"] == plan["environment"]["numeric_runtime_fingerprint_sha256"]
                assert digest(report) == batch["report_hashes"][cid]
            expected = BASE if scope == "base" else CERT
            series = report["checks"]
            assert [r["check"] for r in series] == expected[:len(series)]
            checks += len(series)
            passed = len(series) == 6 and all(t["status"] == "passed" for t in series)
            assert passed == (report["status"] == "qualified") == report["pilot_500_compatible"]
            usage = {k: sum(t[k] for t in series) for k in ("started_evaluations", "charged_unknown")}
            assert account["config_usage"][cid] == usage
            costs[key] = usage["started_evaluations"]
            paths = {}
            for test in series:
                name = test["check"]
                token = "/".join([batch["qualification_id"], cid, name])
                facts = read_history(raw, batch["qualification_id"], cid, test) if raw else archive[token]
                assert token not in traces and facts["history_sha256"] == test["history_sha256"]
                assert facts["rows"] == test["started_evaluations"] == sum(facts["statuses"].values())
                traces[token] = facts
                paths[name] = facts["trace_sha256"]
                if test["status"] != "passed":
                    if test["outcome"] == "SEED_REPLAY_MISMATCH":
                        assert name.endswith("_replay") and paths[name] != paths[name.removesuffix("_replay")]
                    assert account["problems"][cid] == test["outcome"]
                    observed["failed_checks"] += 1
                    continue
                if name == "controlled_failure":
                    assert test["outcome"] == "OBJECTIVE_EVALUATION_FAILED" and facts["statuses"] == {"failed": 1}
                    observed["intentional_faults"] += 1
                else:
                    assert facts["statuses"] == {"successful": facts["rows"]}
                    if not name.startswith("shifted_5d"):
                        assert facts["rows"] == 500
                    if name.endswith("_replay"):
                        assert paths[name] == paths[name.removesuffix("_replay")]
                        observed["matching_replays"] += 1
        assert checks == batch["checks_completed"]
        for field in ("started_evaluations", "charged_unknown", "reserved_active"):
            total = sum(v.get(field, 0) for v in account["config_usage"].values())
            assert total == account["usage"][field] == batch[field]
            observed[field] += total
    if not raw:
        assert archive == traces
    for field in ledger["usage"]:
        assert observed[field] == ledger["usage"][field]
    assert sum(ledger["usage"].values()) <= ledger["max_evaluations"] == plan["max_evaluations"] == 153992
    with (HERE / "configuration-results.csv").open(encoding="utf-8") as file:
        csv_rows = list(csv.DictReader(file))
    by_id = {r["config_id"]: r for r in csv_rows}
    assert set(by_id) == set(targets) and len(csv_rows) == len(targets)
    for cid, target in targets.items():
        assert target["implementation_id"] == frozen[cid]["implementation_id"]
        base = reports["base", cid]
        cert = reports.get(("budget_horizon.v1", cid))
        ok = base["status"] == "qualified"
        if ok:
            assert digest(base) == target["qualification_sha256"]
        if frozen[cid]["action"] == "base+certificate":
            ok = ok and cert is not None and cert["status"] == "qualified"
            if ok:
                assert digest(cert) == target["certificate_sha256"]
        else:
            assert cert is None
        assert target["eligible"] == ok
        line = by_id[cid]
        assert line["eligible"] == str(ok) and line["implementation_id"] == target["implementation_id"]
        assert line["base_status"] == base["status"] and line["family_id"] == target["family_id"]
        assert int(line["base_fe"]) == costs["base", cid]
        assert int(line["certificate_fe"]) == costs.get(("budget_horizon.v1", cid), 0)
        assert int(line["total_fe"]) == int(line["base_fe"]) + int(line["certificate_fe"])
        assert line["failure"] == "|".join(b["problems"][cid] for b in ledger["batches"] if cid in b["problems"])
    assert sum(int(r["unknown_fe"]) for r in csv_rows) == observed["charged_unknown"]
    ready = [t for t in targets.values() if t["eligible"]]
    counts = dict(implementations=len({r["implementation_id"] for r in ready}),
                  families=len({r["family_id"] for r in ready}), configurations=len(ready),
                  pilot_compatible=sum(r["pilot_500_compatible"] is True for r in ready))
    assert counts == state["selected_counts"] == state["counts"]
    assert sum(c["rows"] for c in traces.values()) == observed["started_evaluations"]
    if raw:
        assert len(list(raw.glob("*/*/*.jsonl"))) == len(traces)
    return traces, {**counts, **observed, "history_files": len(traces), "batches": len(batches),
                    "elapsed_seconds": timing["elapsed_seconds"],
                    "p8_14": "PASS" if 20 <= counts["implementations"] <= 30 else "FAIL"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--histories", type=Path, help="Local catalog-artifacts directory (optional)")
    args = parser.parse_args()
    traces, summary = verify(args.histories)
    if args.histories:
        assert traces == read("history-audit.json")
    saved = read("numeric-summary.json")
    assert all(saved[k] == v for k, v in summary.items())
    assert saved["catalog_hash"] == read("catalog-manifest.json")["catalog_hash"]
    assert saved["unused"] + summary["started_evaluations"] + summary["charged_unknown"] == 153992
    print(json.dumps(summary, indent=2))
