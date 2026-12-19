"""Offline runner regression using the shape and known usage of P3.1 live A.

Only the HTTP transport and computation are simulated. The catalog acceptance
logic and dispatch accounting are real. No network, solver or paid model runs.
"""

from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal
import json
import sys
from types import SimpleNamespace

import httpx
import pytest

from scripts import p3_live_acceptance as runner


# Selected fields from A-report.json, summary.json and dispatches.jsonl of the
# ccb01f6 P3.1 live campaign (synthetic problem, paid responses). The unchanged
# full historical report and actual responses are separate from this fixture.
A_JOB = "abdd3c50-87b8-4b8c-9fa3-71ba217b8a8c"
ABC = "mealpy:swarm_based.ABC:OriginalABC"
PSO = "mealpy:swarm_based.PSO:OriginalPSO"
DE30 = "e1984096244b837198b08c35cb70a33622d4220e39f7b207a042e04dd65a8771"
DE40 = "714f22442d17d3793694e734cf059df9121d2a07dd79b3d3497357796fc15fb2"
ABC_CONFIG = "2c4cf36fd0e40c2ef065e4ce80b34ce5a8084e271132bd30f852a03d1160c0c6"
PSO_CONFIG = "3bc694544b4307603a59b10a57cb655547ea942ac4b50a0bf76288fd372e437b"
CONFIGS = {runner.DE: DE40, ABC: ABC_CONFIG, PSO: PSO_CONFIG}
PRODUCT_ERROR = {
    "error_code": "RESEARCH_EVIDENCE_INSUFFICIENT",
    "message_fa": "مشاور سه گزینهٔ دارای شواهد کافی پیدا نکرد.",
}
FAILURE_REPORT = {
    "job_id": A_JOB,
    "job_status": "failed",
    "phase": "reporting",
    "error": PRODUCT_ERROR,
    "selection_status": "not_reached",
    "candidate_plan": None,
    "advisor_plan_v2": {
        "schema_version": "2.0",
        "status": "insufficient_evidence",
        "candidates": [],
        "reason_codes": ["no_evidence_refs"],
        "research_findings": [],
        "uncertainty_notes": (
            "سه کارت واجد شرایط‌اند، اما فهرست شواهد ارائه‌شده خالی است و بنابراین شناسهٔ "
            "شواهد معتبری برای ارجاع در نامزدها وجود ندارد. از این رو نامزدی انتخاب نشده است."
        ),
    },
    "trials": [],
    "verification": None,
    "budget": {
        "allocated": 500, "charged_unknown": 0, "known_started": 500,
        "max_objective_evaluations": 5502, "reserved_active": 0,
        "unallocated": 5002, "unused": 0,
    },
    "llm_calls": [
        {"status": "failed", "error_code": "LLM_SCHEMA_INVALID", "attempt_no": 1,
         "usage": {"prompt_tokens": 4598, "completion_tokens": 995, "total_tokens": 5593},
         "usage_status": "reported"},
        {"status": "succeeded", "error_code": None, "attempt_no": 2,
         "usage": {"prompt_tokens": 5416, "completion_tokens": 1038, "total_tokens": 6454},
         "usage_status": "reported"},
    ],
    "best_x": None,
    "objective_raw": None,
    "selected_algorithm_id": None,
    "selected_config_id": None,
}
A_HTML = "<html lang='fa'><body>آزمون خروجی ذخیره‌شده</body></html>".encode()
EXPECTED_JOURNAL = [
    {"event": "reserved", "case": "A", "send": 1, "request_bytes": 15928, "max_output_tokens": 4096},
    {"event": "body_received", "case": "A", "send": 1, "http_status": 200,
     "usage": FAILURE_REPORT["llm_calls"][0]["usage"], "usage_status": "reported"},
    {"event": "reserved", "case": "A", "send": 2, "request_bytes": 19322, "max_output_tokens": 4096},
    {"event": "body_received", "case": "A", "send": 2, "http_status": 200,
     "usage": FAILURE_REPORT["llm_calls"][1]["usage"], "usage_status": "reported"},
]


def synthetic_completed_report():
    """Positive control for the runner gate, without estimating a solution."""
    report = deepcopy(FAILURE_REPORT)
    report.update(
        job_status="completed",
        error=None,
        selection_status="selected",
        candidate_plan={"candidates": [
            {"algorithm_id": method, "config_id": config} for method, config in CONFIGS.items()
        ]},
        trials=[
            {"phase": "pilot", "execution_status": "completed", "implementation_id": method,
             "config_id": config, "replicate_index": repeat}
            for method, config in CONFIGS.items() for repeat in range(3)
        ] + [{"phase": "main", "execution_status": "completed",
              "implementation_id": runner.DE, "config_id": DE40}],
        configuration_decision={"mapping": CONFIGS, "profile_sha256": "profile"},
        configuration_profile={"sha256": "profile", "source": {"job_id": A_JOB}},
        selected_algorithm_id=runner.DE,
        selected_config_id=DE40,
        best_x=[1, -1],
        objective_raw=-1,
        verification={"validation_status": "passed"},
        budget={"known_started": 5502},
    )
    return report


def prepare_campaign(monkeypatch, tmp_path, report, *, claim_failure=False, early_exit=False, b_engine_failure=False):
    """Call real main with a matching approved synthetic plan and local HTTP mocks."""
    directory = tmp_path / "campaign"
    profile = {"profile_id": "offline", "revision": 3}
    credential = {"generation": 1}
    previous_test = {"status": "succeeded"}
    settings = {"base_url": runner.PROFILE_URL, "model": runner.MODEL}
    rates = Decimal("0.10"), Decimal("0.50"), Decimal("0.15")
    monkeypatch.setattr(runner, "read_profile", lambda _: (profile, credential, previous_test, settings))
    monkeypatch.setattr(runner, "source_manifest", lambda: {"offline_fixture": "runner"})
    monkeypatch.setattr(runner.subprocess, "check_output",
                        lambda args, **_: "fixture-sha\n" if "rev-parse" in args else "")
    plan_hash = runner.checksum(runner.plan_for("fixture-sha", profile, credential, previous_test, settings, rates))
    monkeypatch.setattr(sys, "argv", ["p3_live_acceptance.py",
                                     "--profile-source", str(tmp_path / "profile"),
                                     "--campaign-dir", str(directory), "--run",
                                     "--tested-sha", "fixture-sha", "--approved-plan-sha256", plan_hash,
                                     "--input-rate", "0.10", "--output-rate", "0.50", "--cost-limit", "0.15"])
    monkeypatch.setattr(runner, "save_compute_settings", lambda *_: None)
    monkeypatch.setattr(runner, "bind_profile", lambda *_: None)
    bound = {"budget": None, "B_calls": 0}

    def claim_job(_owner, **_):
        if claim_failure:
            return None
        return {"job_id": A_JOB}

    def run_one():
        path = directory / "summary.json"
        bound["before_b"] = read_summary(directory) if path.exists() else None
        raise ValueError("P3_SYNTHETIC_ENGINE_FAILED")

    state = SimpleNamespace(repo=SimpleNamespace(claim_job=claim_job),
                            gateway=SimpleNamespace(profile_snapshot=lambda *_: None),
                            agent=SimpleNamespace(run_one=run_one))

    def local_request(request):
        path = request.url.path
        if request.method == "POST":
            if path in {"/catalog/discover", "/catalog/configurations"}:
                result = {}
            elif path == "/catalog/qualifications":
                result = {"max_evaluations": 12000, "status": "completed", "reports": [
                    {"status": "qualified", "pilot_500_compatible": True} for _ in range(4)
                ]}
            elif path == "/jobs":
                result = {"job_id": A_JOB}
            elif path == "/agent/jobs" and b_engine_failure:
                body = json.loads(request.content)
                assert body["review_formulation"] is True and body["budget_overrides"] == runner.B_BUDGET
                bound["B_calls"] += 1
                result = {"job_id": "synthetic-B"}
            else:
                pytest.fail(f"Unexpected POST {path}")
            return httpx.Response(200, json=result)
        if path == "/catalog/configurations":
            return httpx.Response(200, json={"catalog_hash": "fixture-catalog"})
        if path == f"/jobs/{A_JOB}/report":
            return httpx.Response(200, json={"report": report, "artifacts": [
                {"kind": "report_html", "artifact_id": "fixture-html"}
            ]})
        if path == "/artifacts/fixture-html":
            return httpx.Response(200, content=A_HTML)
        pytest.fail(f"Unexpected GET {path}")

    @contextmanager
    def local_server(_data, budget):
        bound["budget"] = budget
        with httpx.Client(base_url="http://127.0.0.1:12345", transport=httpx.MockTransport(local_request)) as client:
            yield state, client, "http://127.0.0.1:12345", "synthetic-token"

    monkeypatch.setattr(runner, "local_server", local_server)
    monkeypatch.setattr(runner, "resolve_configuration", lambda method, overrides: SimpleNamespace(
        config_id=DE30 if method == runner.DE and overrides == {"pop_size": 30} else CONFIGS[method]))

    def run_claimed(*_args, **_kwargs):
        # Reproduce the actual ledger's reservation sizes and reported usage.
        # The exchange callback is a local stub, and performs no HTTP I/O.
        if early_exit:
            raise ValueError("P3_SYNTHETIC_RUN_FAILED")
        for reserved, outcome in zip(EXPECTED_JOURNAL[::2], EXPECTED_JOURNAL[1::2]):
            body = json.dumps({"model": runner.MODEL, "max_completion_tokens": 4096,
                               "response_format": {"json_schema": {"name": "advisor_v2"}}}).encode()
            request = httpx.Request("POST", runner.PROFILE_URL + "/chat/completions",
                                    content=body.ljust(reserved["request_bytes"], b" "))
            bound["budget"].send(lambda *_: httpx.Response(200, json={"usage": outcome["usage"]}), request)

    monkeypatch.setattr(runner, "run_claimed", run_claimed)

    def fake_b(*_args, **_kwargs):
        bound["B_calls"] += 1
        pytest.fail("A failed and B was started")

    if not b_engine_failure:
        monkeypatch.setattr(runner, "agent_case", fake_b)
    return directory, bound


def read_summary(directory):
    return json.loads((directory / "summary.json").read_bytes())


def assert_a_artifacts(directory, report):
    assert json.loads((directory / "A-report.json").read_bytes()) == report
    assert (directory / "A-report.html").read_bytes() == A_HTML
    assert [json.loads(line) for line in (directory / "dispatches.jsonl").read_text().splitlines()] == EXPECTED_JOURNAL


def test_replays_real_failure_shape_and_keeps_job_error_usage_and_reports(monkeypatch, tmp_path):
    directory, bound = prepare_campaign(monkeypatch, tmp_path, deepcopy(FAILURE_REPORT))
    with pytest.raises(ValueError, match="RESEARCH_EVIDENCE_INSUFFICIENT"):
        runner.main()
    summary = read_summary(directory)
    assert summary["status"] == "FAIL"
    assert summary["A_job_id"] == A_JOB and summary["B_job_id"] is None
    assert summary["A_job_status"] == "failed"
    assert summary["A_error"] == PRODUCT_ERROR
    assert summary["failure"]["case"] == "A"
    assert "RESEARCH_EVIDENCE_INSUFFICIENT" in summary["failure"]["reason"]
    assert summary["sends"] == {"A": 2, "B": 0} and summary["stopped_by"] is None
    assert bound["B_calls"] == 0
    assert_a_artifacts(directory, FAILURE_REPORT)


@pytest.mark.parametrize(("claim_failure", "early_exit", "reason"), [
    (True, False, "P3_CATALOG_JOB_NOT_CLAIMED"),
    (False, True, "P3_SYNTHETIC_RUN_FAILED"),
])
def test_new_catalog_id_survives_failure_before_report(monkeypatch, tmp_path, claim_failure, early_exit, reason):
    directory, bound = prepare_campaign(monkeypatch, tmp_path, FAILURE_REPORT,
                                        claim_failure=claim_failure, early_exit=early_exit)
    with pytest.raises(ValueError, match=reason):
        runner.main()
    summary = read_summary(directory)
    assert summary["status"] == "FAIL"
    assert summary["A_job_id"] == A_JOB and summary["B_job_id"] is None
    assert summary["failure"] == {"case": "A", "reason": reason}
    assert summary["sends"] == {"A": 0, "B": 0}
    assert not (directory / "A-report.json").exists()
    assert bound["B_calls"] == 0


def test_completed_job_with_null_plan_fails_cleanly(monkeypatch, tmp_path):
    report = synthetic_completed_report()
    report["candidate_plan"] = None
    directory, bound = prepare_campaign(monkeypatch, tmp_path, report)
    with pytest.raises(ValueError, match="P3_CATALOG_CANDIDATE_PLAN_MISSING"):
        runner.main()
    summary = read_summary(directory)
    assert summary["status"] == "FAIL" and summary["A_job_id"] == A_JOB
    assert summary["A_job_status"] == "completed" and summary["A_error"] is None
    assert bound["B_calls"] == 0
    assert_a_artifacts(directory, report)


def test_completed_job_missing_de_rejected_without_key_error(monkeypatch, tmp_path):
    report = synthetic_completed_report()
    report["candidate_plan"]["candidates"][0]["algorithm_id"] = "unexpected-method"
    directory, bound = prepare_campaign(monkeypatch, tmp_path, report)
    with pytest.raises(ValueError, match="P3_CATALOG_ACCEPTANCE_FAILED"):
        runner.main()
    assert read_summary(directory)["status"] == "FAIL"
    assert bound["B_calls"] == 0
    assert_a_artifacts(directory, report)


def test_valid_catalog_gate_can_reach_b(monkeypatch, tmp_path):
    report = synthetic_completed_report()
    directory, bound = prepare_campaign(monkeypatch, tmp_path, report)

    def fake_b(_state, _client, _profile, budget, directory, summary=None):
        assert budget.counts == {"A": 2, "B": 0}
        if summary is not None:
            assert summary["A_job_id"] == A_JOB
        assert_a_artifacts(directory, report)
        bound["B_calls"] += 1
        # The actual B solver and human approval are outside this runner regression.
        # A stub marks B successful solely to check main's positive control.
        if summary is not None:
            summary["B_job_id"] = "synthetic-B"
        return "synthetic-B"

    monkeypatch.setattr(runner, "agent_case", fake_b)
    assert runner.main() == 0
    summary = read_summary(directory)
    assert summary["status"] == "A_B_PASSED_C_PENDING"
    assert summary["A_job_id"] == A_JOB and summary["B_job_id"] == "synthetic-B"
    assert summary["sends"] == {"A": 2, "B": 0}
    assert bound["B_calls"] == 1
    assert_a_artifacts(directory, report)


def test_agent_id_is_persisted_before_engine_can_fail(monkeypatch, tmp_path):
    report = synthetic_completed_report()
    directory, bound = prepare_campaign(monkeypatch, tmp_path, report, b_engine_failure=True)
    with pytest.raises(ValueError, match="P3_SYNTHETIC_ENGINE_FAILED"):
        runner.main()
    summary = read_summary(directory)
    assert summary["status"] == "FAIL" and summary["A_job_id"] == A_JOB
    assert summary["B_job_id"] == "synthetic-B"
    assert summary["failure"] == {"case": "B", "reason": "P3_SYNTHETIC_ENGINE_FAILED"}
    assert summary["sends"] == {"A": 2, "B": 0}
    assert bound["before_b"]["B_job_id"] == "synthetic-B"
    assert bound["B_calls"] == 1
    assert_a_artifacts(directory, report)
