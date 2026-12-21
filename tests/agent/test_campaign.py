"""Offline checks of the bounded campaign runner. No provider sends."""

import sys
from pathlib import Path
from uuid import uuid4

import pytest

from p_mc_optimizer.agent.problems import AgentProblem
from p_mc_optimizer.application.errors import ApiError

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    from qa_single_agent import Ledger, assignment_checks, run_live
finally:
    sys.path.remove(str(SCRIPTS))


def test_charges_survive_restart_and_retry_without_reset(tmp_path):
    ledger = Ledger(tmp_path / "agent-campaign")
    ledger.initialize(str(uuid4()))
    with pytest.raises(ValueError, match="CASE_ORDER"):
        ledger.bind("A3", 1, "authorization", False)
    for number in range(1, 6):
        attempt = ledger.bind("A1", 1, "authorization", number > 1)
        assert attempt["number"] == number
        job_id = str(uuid4())
        ledger.mark(attempt, "running", job_id)
        first_id = str(uuid4())
        ledger.charge(job_id, first_id)
        with pytest.raises(ApiError, match="DUPLICATE_CAMPAIGN_SEND"):
            ledger.charge(job_id, first_id)
        reopened = Ledger(ledger.directory)
        for _ in range(7):
            reopened.charge(job_id, str(uuid4()))
        with pytest.raises(ApiError, match="CAMPAIGN_SEND_CAP"):
            reopened.charge(job_id, str(uuid4()))
        reopened.mark(attempt, "FAIL")
    assert ledger.status()["charged_sends"] == 40
    with pytest.raises(ValueError, match="CAMPAIGN_SEND_CAP"):
        ledger.bind("A2", 1, "authorization", False)


def test_live_runner_requires_explicit_authorization_before_any_access(tmp_path):
    with pytest.raises(ValueError, match="LIVE_AUTHORIZATION_REQUIRED"):
        run_live(tmp_path / "nonexistent", "A1", "x", False, None, False, False)
    assert not (tmp_path / "nonexistent").exists()


def test_assignment_detects_wrong_coefficients_even_if_candidate_fits_claimed_model():
    matrix = [[9, 2, 7], [6, 4, 3], [5, 8, 1]]
    variables = [f"x{i}{j}" for i in range(3) for j in range(3)]
    point = {name: int(name in {"x01", "x10", "x22"}) for name in variables}
    constraints = [
        {"name": f"row{i}", "lhs": "+".join(f"x{i}{j}" for j in range(3)), "relation": "eq", "rhs": "1"}
        for i in range(3)] + [
        {"name": f"col{j}", "lhs": "+".join(f"x{i}{j}" for i in range(3)), "relation": "eq", "rhs": "1"}
        for j in range(3)]

    def model(costs):
        return AgentProblem.model_validate({
            "variables": [{"name": name, "type": "binary"} for name in variables],
            "objectives": [{"name": "cost", "sense": "minimize", "expression": "+".join(
                f"{costs[i][j]}*x{i}{j}" for i in range(3) for j in range(3))}],
            "data_refs": ["csv-fixture"], "constraints": constraints,
        })

    assert all(assignment_checks(model(matrix), point, 9, "csv-fixture").values())
    matrix[0][0] = 99
    checks = assignment_checks(model(matrix), point, 9, "csv-fixture")
    assert not checks["coefficients_match_original_csv"]


def test_a2_admission_limits_numerical_work_independently_of_model_sends(tmp_path):
    ledger = Ledger(tmp_path / "agent-campaign")
    ledger.initialize(str(uuid4()))
    a1 = ledger.bind("A1", 1, "authorization", False)
    ledger.mark(a1, "PASS")
    a2 = ledger.bind("A2", 1, "authorization", False)
    job_id = str(uuid4())
    ledger.mark(a2, "running", job_id)
    job = {"job_id": job_id}
    with pytest.raises(ApiError, match="A2_REQUIRES_FE_METERED_SOLVER"):
        ledger.guard_tool(job, "run_python", {}, {})
    with pytest.raises(ApiError, match="A2_EVALUATION_LIMIT_MISMATCH"):
        ledger.guard_tool(job, "run_solver", {"solver_id": "de.original", "seed": 1405, "evaluation_limit": 3001}, {})
    for method in ("de.original", "pso.original"):
        for seed in (1405, 1406):
            ledger.guard_tool(job, "run_solver", {"solver_id": method, "seed": seed, "evaluation_limit": 3000}, {})
    reopened = Ledger(ledger.directory)
    with pytest.raises(ApiError, match="A2_DUPLICATE_SOLVER_SEED"):
        reopened.guard_tool(job, "run_solver", {"solver_id": "de.original", "seed": 1405, "evaluation_limit": 3000}, {})
    reopened.guard_tool(job, "verify_solution", {}, {})
    assert sum(row["evaluation_limit"] for row in reopened.status()["a2_solver_admissions"]) == 12000
    assert reopened.status()["charged_sends"] == 0
