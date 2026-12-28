"""P9-05 and P9-07. Mocked worker evidence only."""
from copy import deepcopy
from pathlib import Path

import pytest

from scripts.p9_binding import bind


def _mock(tmp_path, monkeypatch, route, **kwargs):
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "agent"))
    from test_p9_product import mock_job
    return mock_job(tmp_path, monkeypatch, route=route, **kwargs)


@pytest.mark.parametrize("route,tie,solver", [("A", False, "ABC"), ("A", True, "DE"),
                                              ("F-DE", False, "DE"), ("F-ABC", False, "ABC")])
def test_p9_05_07_replay_valid(tmp_path, monkeypatch, route, tie, solver):
    report, kwargs = _mock(tmp_path, monkeypatch, route, tie=tie)
    result = bind(report, **kwargs)
    assert result["solver_id"] == kwargs["cards"][solver]["solver_id"]
    assert result["verified_objective"] == 0 and result["verify_fe"] == 1
    assert result["pilot_fe"] == (1000 if route == "A" else 0)
    assert result["profile_fe"] == (500 if route == "A" else 0)


def test_p9_07_swap_distinct_jobs_same_problem(tmp_path, monkeypatch):
    left, kwargs = _mock(tmp_path / "left", monkeypatch, "F-DE")
    right, _ = _mock(tmp_path / "right", monkeypatch, "F-DE")
    assert bind(left, **kwargs)["job_id"] != bind(right, **kwargs)["job_id"]
    for kind in ("candidate", "verification", "run"):
        modified = deepcopy(left)
        records = modified["facts"]["records"]
        index = next(i for i, row in enumerate(records) if row["kind"] == kind)
        records[index] = next(row for row in right["facts"]["records"] if row["kind"] == kind)
        with pytest.raises(ValueError):
            bind(modified, **kwargs)
    for wrong in (dict(seed=1406), dict(route="F-ABC"), dict(problem=dict(kwargs["problem"], title="edited"))):
        with pytest.raises(ValueError):
            bind(left, **(kwargs | wrong))
    kwargs["cards"]["DE"]["qualification_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="FIXED_CONFIGURATION"):
        bind(left, **kwargs)


def test_p9_05_reject_modified_pilots_and_unverified_result(tmp_path, monkeypatch):
    from p_mc_optimizer.agent.storage import digest

    report, kwargs = _mock(tmp_path, monkeypatch, "A")
    for field, wrong in (("seed", 7), ("evaluation_limit", 499), ("history_complete", False),
                         ("history_sha256", None), ("successful_evaluations", 499), ("trusted", False)):
        damaged = deepcopy(report)
        pilot = next(row for row in damaged["facts"]["records"] if row["kind"] == "run")
        pilot[field] = wrong
        # A new content digest by itself cannot vouch for a pilot.
        pilot["sha256"] = digest({k: v for k, v in pilot.items() if k not in ("ref", "kind", "sha256")})
        with pytest.raises(ValueError):
            bind(damaged, **kwargs)
    for change in (
        lambda f: f["selected"].update(verification_ref="another-job"),
        lambda f: f["result_binding"]["selected"].update(config_id="another-config"),
        lambda f: f["configuration_profile_stages"][0].update(seed=1),
        lambda f: f["selected"]["check"].update(status="unverified"),
        lambda f: f["execution_trace"]["outcomes"][1].update(settled=False),
        lambda f: f["execution_trace"]["plans"][2].update(seconds=9),
        lambda f: f["execution_trace"]["plans"][3].update(comparison_winner=None),
        lambda f: f["selected"]["check"].update(objective_values=[float("nan")]),
        lambda f: f["records"].pop(next(i for i, row in enumerate(f["records"]) if row["kind"] == "verification")),
    ):
        damaged = deepcopy(report)
        change(damaged["facts"])
        with pytest.raises(ValueError):
            bind(damaged, **kwargs)
