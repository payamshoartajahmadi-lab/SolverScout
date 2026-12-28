"""P9 preview, separately approved local execution, and read-only analytical replay.

Run from the checkout with python -m scripts.p9_evaluation --help.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic

from .p9_analysis import export
from .p9_ledger import Ledger, adjudicate, inputs
from .p9_plan import KIND, LIMITS, ROOT, build, digest, git, read, require, sha, verify_plan, write


def preview(source, reference_hash, commit, out):
    plan = build(source, reference_hash, commit)
    out.mkdir(parents=True, exist_ok=True)
    require(not (out / "plan.json").exists(), "EXISTING_PLAN")
    (out / "usage.jsonl").touch(exist_ok=False)
    write(out / "plan.json", plan)
    stamp = sha(out / "plan.json")
    write(out / "approval.json", dict(plan_sha256=stamp, authorization="PENDING", limits=LIMITS,
                                      code_sha=commit, reference_sha256=reference_hash))
    export(plan, {}, out)
    return stamp


def worker():
    """Only the fixed problem, seed, route, legal cards, budgets and two working paths cross stdin."""
    sys.path.insert(0, str(ROOT / "tests" / "agent"))
    from p9_product import run_job
    payload = json.load(sys.stdin)
    run_job(folder=Path(payload.pop("folder")), source=Path(payload.pop("source")), **payload)


def dispatch(spec, row, source, folder):
    payload = dict(inputs(spec, row), budget=spec["per_job"], folder=str(folder), source=str(source))
    environment = {key: os.environ[key] for key in ("PATH", "PYTHONPATH", "LANG", "TMPDIR", "SYSTEMROOT")
                   if key in os.environ}
    environment.update(OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", HOME=str(folder))
    call = [sys.executable, "-B", "-c", "from scripts.p9_evaluation import worker; worker()"]
    with (folder / "worker.log").open("xb") as log:
        proc = subprocess.run(call, cwd=ROOT, env=environment, input=json.dumps(payload).encode(),
                              stdout=log, stderr=subprocess.STDOUT, shell=False)
    require(proc.returncode == 0, "WORKER_STOPPED")


@contextmanager
def lock(root):
    # The approved local campaign has one writer. No stale lock after process termination.
    import fcntl
    with (root / "lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def authorize(plan_path, approved_sha, max_fe, source, oracle, root):
    require(__debug__ and sha(plan_path) == approved_sha and max_fe == LIMITS["objective_evaluations"],
            "APPROVAL_MISMATCH")
    plan = read(plan_path)
    spec = plan["spec"]
    require(spec["data_kind"] == KIND and spec["limits"] == LIMITS, "NOT_NUMERICAL_PLAN")
    require(not any(oracle.resolve().is_relative_to(p.resolve()) for p in (ROOT, root, source)),
            "REFERENCE_EXPOSED")
    require(sha(oracle) == spec["reference_sha256"], "REFERENCE_CHANGED")
    verify_plan(plan, source)
    return plan


def run(plan_path, approved_sha, max_fe, source, oracle, decision):
    source = source.resolve()
    # Do not let a resume select an empty output directory or reset a spent budget.
    root = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")) / "p9-campaigns" / approved_sha
    plan = authorize(plan_path, approved_sha, max_fe, source, oracle, root)
    spec = plan["spec"]
    checkout = git("rev-parse", "HEAD")
    if not decision:
        root.mkdir(parents=True, exist_ok=False)
        (root / "usage.jsonl").touch(exist_ok=False)
        write(root / "authorized.json", dict(plan_sha256=approved_sha, limits=LIMITS, checkout=checkout))
    with lock(root):
        require(read(root / "authorized.json") == dict(plan_sha256=approved_sha, limits=LIMITS, checkout=checkout),
                "AUTHORIZATION_OR_CHECKOUT_CHANGED")
        book = Ledger(plan, approved_sha, root)
        require(not book.pending, "UNSETTLED_RESERVATION")
        book.audit(oracle)
        if decision:
            book.append("resume", decision=decision)
        for row in plan["rows"][len(book.results):]:
            try:
                require(git("rev-parse", "HEAD") == checkout, "CHECKOUT_CHANGED")
                authorize(plan_path, approved_sha, max_fe, source, oracle, root)
                folder = book.folder(row)
                folder.mkdir(exist_ok=False)
                book.reserve(row, checkout)
                start = monotonic()
                dispatch(spec, row, source, folder)
                elapsed = monotonic() - start
                result = adjudicate(spec, row, folder, oracle, checkout, elapsed)
                book.append("settle", row_id=row["row_id"], result=result)
                export(plan, book.display(), root)
                print(row["ordinal"], result["status"], result["known_fe"], flush=True)
            except Exception as exc:
                write(root / ("halt-" + book.last + ".json"),
                      dict(row_id=row["row_id"], pending=bool(book.pending), error=str(exc)[:240]))
                export(plan, book.display(), root)
                raise
        export(plan, book.audit(oracle), root)
    return str(root)


def replay(plan_path, stamp, history, out, oracle=None):
    require(sha(plan_path) == stamp, "PLAN_DIGEST")
    plan = read(plan_path)
    require(plan["spec_sha256"] == digest(plan["spec"]), "SPEC_CHANGED")
    book = Ledger(plan, stamp, history)
    require(not book.results or oracle is not None, "ANALYSIS_REFERENCE_REQUIRED")
    require(out.resolve() != history.resolve(), "READ_ONLY_HISTORY")
    return export(plan, book.audit(oracle), out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    preview_command = commands.add_parser("preview")
    execute = commands.add_parser("run")
    replay_command = commands.add_parser("replay")
    for cmd in (preview_command, execute):
        cmd.add_argument("--source", type=Path, required=True)
    for cmd in (preview_command, replay_command):
        cmd.add_argument("--out", type=Path, required=True)
    preview_command.add_argument("--reference-sha256", required=True)
    preview_command.add_argument("--commit", required=True)
    for cmd in (execute, replay_command):
        cmd.add_argument("--plan", type=Path, required=True)
        cmd.add_argument("--reference", type=Path, required=cmd is execute)
    replay_command.add_argument("--history", type=Path, required=True)
    replay_command.add_argument("--plan-sha256", required=True)
    execute.add_argument("--approve-sha256", required=True)
    execute.add_argument("--max-fe", type=int, required=True)
    execute.add_argument("--resume-decision")
    args = parser.parse_args()
    if args.action == "preview":
        print(preview(args.source, args.reference_sha256, args.commit, args.out))
    elif args.action == "run":
        print(run(args.plan, args.approve_sha256, args.max_fe, args.source, args.reference, args.resume_decision))
    else:
        print(replay(args.plan, args.plan_sha256, args.history, args.out, args.reference))


if __name__ == "__main__":
    main()
