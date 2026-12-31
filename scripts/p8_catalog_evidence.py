"""Regenerate P8 review data offline. Never approves, reserves or executes a qualification."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / folder) for folder in ("src", "tests", "tests/agent")]

from p_mc_optimizer.application.portfolio import PortfolioPreparation
from p_mc_optimizer.catalog.configuration import digest
from p_mc_optimizer.catalog.store import CatalogStore
from p_mc_optimizer.persistence import Repository


def write(folder, name, data):
    (folder / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sample(folder, temp):
    import pytest
    from test_p8_library import generate_fixture, backup_drill
    from test_p8_method_evidence import simulate

    _, _, diff = generate_fixture(temp / "library")
    write(folder, "source-diff.json", diff)
    write(folder, "backup-drill.json", backup_drill(temp / "restore"))
    with pytest.MonkeyPatch.context() as mp:
        _, client, url, report, _, calls = simulate(temp / "job", mp)
        facts = report["facts"]
        trace = facts["method_evidence"]
        decision, = [d for d in trace["decisions"] if d.get("run_ref")]
        run, = [r for r in facts["records"] if r["ref"] == decision["run_ref"]]
        assert run["config_id"] == decision["config_id"] and run["catalog_hash"] == decision["catalog_hash"]
        assert decision["evidence_ids"] == [c["evidence_id"] for c in trace["claims"]]
        case = {"synthetic": True, "job_id": report["job_id"], "live_model_calls": 0, "real_solver_runs": 0}
        write(folder, "method-evidence.json", {**case, "claims": trace["claims"]})
        write(folder, "decision-trace.json", {
            **case, "decisions": trace["decisions"], "simulated_calls": len(calls),
            "simulated_usage": report["usage"], "simulated_run": {
                k: run.get(k) for k in ("ref", "sha256", "solver_id", "config_id", "catalog_hash", "status")
            }, "termination_reason": report["termination_reason"],
        })
        page = client.get(url + "?format=html")
        page.raise_for_status()
        assert decision["run_ref"] in page.text and trace["claims"][0]["version_id"] in page.text
        (folder / "example.html").write_bytes(page.content)


def manifest(args, temp):
    if args.reference:
        # Only read a pre-existing, dedicated review database. Never point at the user's application.
        if not (args.reference / "state.sqlite3").is_file() or not args.plan or not args.baseline:
            raise ValueError("Reference requires an existing isolated state.sqlite3, --plan and --baseline.")
        plan = json.loads(args.plan.read_text())
        baseline = json.loads(args.baseline.read_text())
        service = PortfolioPreparation(CatalogStore(args.reference / "state.sqlite3"))
    else:
        store = CatalogStore(Repository(temp / "catalog").path)
        service = PortfolioPreparation(store)
        initial = store.list_configurations(limit=1)
        plan = service.preview()
        baseline = {"initial_total": initial["total"], "initial_catalog_hash": initial["catalog_hash"],
                    "prior_fe": sum(plan["previous_usage"].values())}
    original = {k: v for k, v in plan.items() if k not in ("plan_id", "status", "usage")}
    if digest(original) != plan["plan_id"]:
        raise ValueError("The plan digest does not match the preview.")
    state = service.status(plan["plan_id"])
    if state["status"] == "running":
        raise RuntimeError("Wait for the active plan to settle.")
    if state["status"] == "preview" and digest(service._plan(plan["request_id"])) != plan["plan_id"]:
        raise ValueError("Reference inventory differs from the frozen preview.")
    reference = {k: state[k] for k in ("plan_id", "status", "initial_catalog_hash", "catalog_hash",
                                       "discovered_count", "counts", "selected_counts", "targets")}
    reference["baseline"] = baseline
    reference["selected_families"] = len({row["family_id"] for row in state["targets"]})
    reference["exclusion_reasons"] = dict(Counter(row["reason"] for row in state["exclusions"]))
    reference["deficit_to_20"] = max(0, 20 - state["selected_counts"]["implementations"])
    write(args.output, "catalog-manifest.json", reference)
    write(args.output, "numeric-plan.json", plan)
    ledger = {k: state.get(k) for k in ("plan_id", "status", "approved_at", "max_evaluations", "max_seconds",
                                          "previous_usage", "usage", "batches", "error_code")}
    ledger["actual_batches"] = sum(bool(b["qualification_id"]) for b in ledger["batches"])
    ledger["charged_or_reserved"] = sum(ledger["usage"].values())
    ledger["live_model_calls"] = 0
    assert ledger["charged_or_reserved"] <= ledger["max_evaluations"]
    assert sum(sum(batch["usage"].values()) for batch in ledger["batches"]) == ledger["charged_or_reserved"]
    write(args.output, "cost-ledger.json", ledger)
    if ledger["actual_batches"]:
        write(args.output, "qualification-reports.json", [
            service.catalog.batch(row["qualification_id"]) for row in ledger["batches"] if row["qualification_id"]
        ])
    write(args.output, "environment.json", {"code_sha": args.sha, "plan_environment": plan["environment"]})


def summarize(args):
    rows = []
    for case in ET.parse(args.junit).iter("testcase"):
        outcome = next((name for name in ("error", "failure", "skipped") if case.find(name) is not None), "pass")
        rows.append({"module": case.attrib["classname"], "test": case.attrib["name"], "status": outcome})
    counts = Counter(row["status"] for row in rows)
    if not counts["pass"] or counts["failure"] or counts["error"]:
        raise RuntimeError(f"Check the supplied suite before packaging evidence: {counts}")
    write(args.output, "tests.json", {"code_sha": args.sha, "counts": dict(counts),
          "p8_counts": dict(Counter(r["status"] for r in rows if "test_p8_" in r["module"])),
          "cases": rows})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--junit", type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Use normal Python so that fixture assertions are active.")
    args.sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if args.output.exists() and any(args.output.iterdir()):
        parser.error("Use a new output directory to avoid mixing review rounds.")
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as work:
        manifest(args, Path(work))
        sample(args.output, Path(work))
    if args.junit:
        summarize(args)
    checksums = [f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.name}\n"
                 for file in sorted(args.output.iterdir()) if file.is_file()]
    (args.output / "SHA256SUMS").write_text("".join(checksums), encoding="utf-8")


if __name__ == "__main__":
    main()
