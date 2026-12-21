"""Verify HiGHS evidence through the actual Agent run and reporting paths."""

import html
import json

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.problems.scipy_solver import LP, MILP

from test_engine import checked, reply, result_of, setup, start, tool


FIELDS = ("objective_bound", "mip_gap", "nodes")


@pytest.mark.parametrize(
    ("solver", "kind", "sense", "lower", "upper", "point", "value"),
    [
        (LP, "real", "minimize", 1, 2, 1, 7),
        (LP, "real", "maximize", 0, 1, 1, 7),
        (MILP, "integer", "maximize", 0, 3, 3, 11),
    ],
    ids=("lp-min-offset", "lp-max-offset", "milp-max-offset"),
)
def test_p3_highs_metadata_reaches_model_trusted_record_and_report(tmp_path, solver, kind, sense, lower, upper, point, value):
    model = {
        "variables": [{"name": "x", "type": kind, "lower": lower, "upper": upper}],
        "objectives": [{"name": "f", "sense": sense, "expression": "2*x + 5"}],
    }
    outbound = []
    seen = {}

    def provider(body):
        outbound.append(body)
        if len(outbound) == 1:
            return reply(calls=[tool("solve", "run_solver", {"problem": model, "solver_id": solver})])
        solved = result_of(body, "solve")
        assert solved["status"] == "succeeded", solved
        run = solved["data"]
        if len(outbound) == 2:
            seen["run"] = run
            return reply(calls=[tool("check", "verify_solution", {
                "problem_ref": run["problem_ref"], "target_ref": run["run_ref"],
            })])
        checked_result = result_of(body, "check")["data"]
        return reply(content={
            "kind": "final", "answer_type": "computed_result",
            "answer_markdown": "جواب با ارزیاب مستقل بررسی شد.",
            "problem_ref": run["problem_ref"], "result_refs": [run["run_ref"]],
            "verification_refs": [checked_result["verification_ref"]], "source_refs": [],
        })

    engine, client = setup(tmp_path / "workspace", provider)
    identity = start(client, "تابع خطی را با کران مشخص حل و بررسی کن.", search_allowed=False)
    assert engine.run_one()
    report_route = f"/agent/jobs/{identity}/report"
    report = checked(client.get(report_route))
    selected = report["facts"]["selected"]
    run = seen["run"]
    assert report["status"] == "completed" and report["termination_reason"] == "final_answer"
    with engine.repo.connect() as conn:
        stored = db.get_ref(conn, identity, run["run_ref"], {"run"})
    assert stored["trusted"] is True and selected["run"] == stored
    expected = {"objective_bound": None, "mip_gap": None, "nodes": None}
    if solver == MILP:
        assert type(run["nodes"]) is int and run["nodes"] >= 0
        expected = {"objective_bound": value, "mip_gap": 0.0, "nodes": run["nodes"]}
    assert {key: run[key] for key in FIELDS} == expected
    assert {key: stored[key] for key in FIELDS} == expected
    assert run["optimality_status"] == "solver_reported_optimal"
    assert selected["candidate"]["values"] == {"x": point}
    assert selected["check"]["objective_values"] == [value]
    assert report["usage"]["live_api_attempts"] == 0
    assert report["usage"]["known_objective_evaluations"] == 1
    assert report["usage"]["offline_model_calls"] == len(outbound) == 3
    methods = report["facts"]["presentation"]["methods"]
    assert len(methods) == 1 and "historical_lp_metadata" not in methods[0]

    export = client.get(report_route + "?format=html")
    assert export.status_code == 200 and "جواب و شواهد بررسی" in export.text
    assert "محدودیت فرادادهٔ تاریخی" not in export.text
    raw_evidence = export.text.split('<summary>شواهد و مصرف</summary><pre dir="ltr">', 1)[1].split("</pre>", 1)[0]
    html_evidence = json.loads(html.unescape(raw_evidence))
    assert html_evidence["facts"]["selected"]["run"] == stored
    assert html_evidence["usage"]["evaluation_coverage"] == "partial"

    (tmp_path / "contract-evidence.json").write_text(json.dumps({
        "fixture_http_calls": len(outbound), "live_api_attempts": report["usage"]["live_api_attempts"],
        "solver": solver, "sense": sense, "reported_objective_values": run["reported_objective_values"],
        "point": selected["candidate"]["values"], "verification": selected["check"]["status"],
        "provider_tool_output": {key: run[key] for key in FIELDS},
        "trusted_record": {key: stored[key] for key in FIELDS},
        "html_embedded_record": {key: html_evidence["facts"]["selected"]["run"][key] for key in FIELDS},
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
