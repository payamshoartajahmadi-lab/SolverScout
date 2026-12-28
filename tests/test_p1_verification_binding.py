"""Synthetic end-to-end checks for the durable verification and its report exports."""

import json
from hashlib import sha256
from uuid import uuid4

import pytest

from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.domain.models import DomainError, EvaluationRecord
from p_mc_optimizer.persistence import Repository
from p_mc_optimizer.persistence.repository import MAX_VERIFICATION_HISTORY_BYTES, json_text
from p_mc_optimizer.profiling.stages import validation_result
from p_mc_optimizer.workflow.catalog_v2 import CatalogWorkflow
from test_p1_fix_workflow import emit_record
from test_p1_workflow import fixed, freeze_fixed, report_of


IDENTITY_ERROR = "NUMERIC_OUTCOME_IDENTITY_MISMATCH"
VERIFY_MODES = (
    "valid", "valid_replay", "returned_id", "stored_id", "cached_id",
    "returned_objective", "wrong_point", "cache_only", "stored_repeat", "malformed_history",
    "oversized_history", "stale_publication",
)
STORED_MUTATIONS = {"stored_id", "stored_repeat", "malformed_history", "oversized_history"}


def simulated_stage(request, history_path, on_event, changes, mode):
    assert request.phase == "verification"
    records = []
    for sequence in (1, 2):
        assert on_event({"kind": "started", "sequence": sequence})
        records.append(request.verification_reference.model_copy(update={
            "phase": request.phase, "sequence": sequence, "evaluation_id": str(uuid4()),
            "execution_id": request.execution_id, "stage_execution_id": request.execution_id,
            "trial_id": None, "attempt_id": None,
        }))
    if mode == "wrong_point":
        records = [row.model_copy(update={"x": [0.5, 0.5]}) for row in records]
        assert records[0].x != request.verification_reference.x
    data = "".join(row.model_dump_json() + "\n" for row in records).encode()
    history_path.write_bytes(data)
    validated = validation_result(request, records, "completed")
    assert validated.validation_status == "passed"
    return report_of(
        request, history_complete=True, history_sha256=sha256(data).hexdigest(),
        started_evaluations=2, successful_evaluations=2, validation=validated.model_copy(update=changes),
    )


def verification_row(repo, job_id):
    return next(row for row in repo.list_executions(job_id) if row["phase"] == "verification")


def alter_stored_verification(repo, job_id, mode, other_id):
    stage = verification_row(repo, job_id)
    outcome = stage["outcome"]
    with repo.transaction() as connection:
        if mode == "stored_id":
            outcome["validation"]["reference_evaluation_id"] = other_id
        elif mode == "stored_repeat":
            outcome["validation"]["repeat_objective_raw"][0] += 1.0
        else:
            # Keep the artifact manifest consistent so parsing, not the digest, must reject it.
            artifact_id = stage["history_artifact_id"]
            artifact_path = repo.artifact_path(artifact_id)
            data = artifact_path.read_bytes()
            if mode == "oversized_history":
                # Still two valid JSON rows, but past the bounded artifact size.
                data = b" " * MAX_VERIFICATION_HISTORY_BYTES + data
            else:
                _, rest = data.split(b"\n", 1)
                data = b"{not JSON}\n" + rest
            artifact_path.write_bytes(data)
            outcome["history_sha256"] = sha256(data).hexdigest()
            connection.execute("UPDATE artifacts SET size=?, sha256=? WHERE artifact_id=?",
                               (len(data), outcome["history_sha256"], artifact_id))
        connection.execute("UPDATE stage_executions SET outcome=? WHERE stage_execution_id=?",
                           (json_text(outcome), stage["execution_id"]))
    return outcome


def assert_verified_history(repo, stage, best, verification):
    data = repo.artifact_path(stage["history_artifact_id"]).read_bytes()
    assert sha256(data).hexdigest() == stage["outcome"]["history_sha256"]
    records = [EvaluationRecord.model_validate_json(line) for line in data.splitlines()]
    assert [row.sequence for row in records] == [1, 2]
    assert len({best["evaluation_id"], *(row.evaluation_id for row in records)}) == 3
    assert all(row.execution_id == stage["execution_id"] and row.job_id == best["job_id"]
               and row.x == best["x"] and row.status == "successful" for row in records)
    assert verification["repeat_objective_raw"] == [row.objective_raw for row in records]
    assert verification == stage["outcome"]["validation"]


@pytest.mark.parametrize("mode", VERIFY_MODES)
def test_verification_cannot_certify_another_reference(fixed, mode):
    repo, _, _, low, high, mock = fixed
    changes = {}

    def dispatch(request, *, history_path, on_event, **_):
        if request.phase == "main":
            return emit_record(request, history_path, on_event)
        return simulated_stage(request, history_path, on_event, changes, mode)

    mock.side_effect = dispatch
    other = freeze_fixed(fixed, high)
    other.run_main_trial()
    other_best = repo.list_executions(other.job_id)[0]["outcome"]["best"]
    other.build_report_data()
    other.explain_result()
    other.finalize_job()
    current = freeze_fixed(fixed, low)
    current.run_main_trial()
    best = repo.list_executions(current.job_id)[0]["outcome"]["best"]
    other_id = other_best["evaluation_id"]
    assert other_id != best["evaluation_id"]
    assert (other_best["x"], other_best["objective_raw"]) == (best["x"], best["objective_raw"])
    if mode == "returned_id":
        changes["reference_evaluation_id"] = other_id
    if mode == "returned_objective":
        changes["reference_objective_raw"] = best["objective_raw"] + 1.0

    corrupted = None
    try:
        if mode == "cache_only":
            current.keep("verification", {
                "validation_status": "passed", "reference_evaluation_id": best["evaluation_id"],
                "reference_objective_raw": best["objective_raw"],
                "repeat_objective_raw": [best["objective_raw"]] * 2,
                "absolute_differences": [0.0] * 3,
            })
        else:
            current.verify_solution()
        if mode in STORED_MUTATIONS:
            corrupted = alter_stored_verification(repo, current.job_id, mode, other_id)
        if mode == "valid_replay" or mode in STORED_MUTATIONS:
            current = CatalogWorkflow(Repository(repo.data_dir), current.job_id, current.worker_id)
            current.verify_solution()
        if mode == "cached_id":
            current.keep("verification", {**current.workflow["verification"], "reference_evaluation_id": other_id})
        current.build_report_data()
        current.explain_result()
        if mode == "stale_publication":
            assert current.report["solution_status"] == "valid_best_found"
            corrupted = alter_stored_verification(repo, current.job_id, "stored_repeat", other_id)
        current.finalize_job()
    except (ApiError, DomainError) as error:
        assert mode not in {"valid", "valid_replay"}
        code = error.error_code if isinstance(error, ApiError) else error.code
        assert code == IDENTITY_ERROR

    assert mock.call_count == (2 if mode == "cache_only" else 3), "An already reserved verification must never run twice"
    job = repo.get_job(current.job_id)
    assert job["job_status"] != "running"
    # Read the persisted report and both serialized artifacts on a reopened repository.
    reopened = Repository(repo.data_dir)
    output = reopened.get_report(current.job_id)
    report = output["report"]
    exported = {artifact["kind"]: reopened.artifact_path(artifact["artifact_id"]) for artifact in output["artifacts"]}
    assert json.loads(exported["report_json"].read_bytes()) == report
    html = exported["report_html"].read_text(encoding="utf-8")
    validation = report.get("verification") or {}
    rows = reopened.list_executions(current.job_id)
    assert all(row["reserved_active"] == 0 for row in rows)
    assert job["budget"]["known_started"] == (1 if mode == "cache_only" else 3)
    assert job["budget"]["charged_unknown"] == 0
    assert report["budget"] == job["budget"]
    assert len(rows) == (1 if mode == "cache_only" else 2)
    assert other_id not in html

    if mode in {"valid", "valid_replay"} or (mode == "cached_id" and report["solution_status"] == "valid_best_found"):
        assert output["complete"] and job["job_status"] == report["job_status"] == "completed"
        assert report["solution_status"] == "valid_best_found"
        assert report["best_evaluation_id"] == validation["reference_evaluation_id"] == best["evaluation_id"]
        assert validation["reference_objective_raw"] == best["objective_raw"]
        assert validation["validation_status"] == "passed"
        assert_verified_history(reopened, verification_row(reopened, current.job_id), best, validation)
        assert '<code>valid_best_found</code>' in html or "جواب معتبر پیدا شد" in html
    else:
        assert not output["complete"] and job["job_status"] == report["job_status"] == "failed"
        assert report["error"]["error_code"] == IDENTITY_ERROR
        assert report["solution_status"] != "valid_best_found"
        assert report.get("best_evaluation_id") is None
        assert report.get("best_x") is None and report.get("objective_raw") is None
        assert report.get("solution_origin") is None
        assert validation.get("validation_status") != "passed"
        assert '<code>valid_best_found</code>' not in html and "جواب معتبر پیدا شد" not in html
        assert "مقدار تابع هدف را در تلرانس مقرر تأیید کردند" not in html
        if mode in {"returned_id", "returned_objective", "wrong_point"}:
            assert verification_row(reopened, current.job_id)["execution_status"] == "unknown_outcome"
        if corrupted is not None:
            stored = verification_row(reopened, current.job_id)
            assert stored["execution_status"] == "completed" and stored["outcome"] == corrupted
    assert mock.call_count == (2 if mode == "cache_only" else 3)
