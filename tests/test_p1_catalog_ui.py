"""Offline Streamlit interaction and display for independent catalog configurations."""

from copy import deepcopy
import csv
import io
import sys
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from p_mc_optimizer.application.demo import DemoPreparation, TARGETS
from p_mc_optimizer.reporting import TRIAL_COLUMNS, csv_bytes, html_bytes, trial_report_csv
from p_mc_optimizer.reporting.presentation import build_report_view_model, render_view_model_html


DE = "mealpy:evolutionary_based.DE:OriginalDE"
DE30 = "e1984096244b837198b08c35cb70a33622d4220e39f7b207a042e04dd65a8771"
DE40 = "714f22442d17d3793694e734cf059df9121d2a07dd79b3d3497357796fc15fb2"
CATALOG = "c" * 64


@pytest.fixture
def ui_session():
    original = sys.modules["__main__"]
    absent = object()
    attributes = {name: getattr(original, name, absent) for name in ("__file__", "__spec__")}
    argv, arguments = sys.argv, sys.argv[:]
    yield
    sys.modules["__main__"] = original
    for name, value in attributes.items():
        if value is absent:
            vars(original).pop(name, None)
        else:
            setattr(original, name, value)
    argv[:] = arguments
    sys.argv = argv


def _row(config_id, pop_size, *, default=False):
    return {
        "implementation_id": DE, "config_id": config_id, "class_name": "OriginalDE",
        "status": "qualified", "is_default": default, "disabled": False,
        "configuration": {"parameters": [{"name": "pop_size", "value": pop_size}]},
    }


def _workflow_page():
    import streamlit as st

    from p_mc_optimizer.ui.results import _summary
    from p_mc_optimizer.ui.wizard import CATALOG_FIXED, DRAFT_KEY, _configuration, _payload, _requirements, _selected_solver

    if DRAFT_KEY not in st.session_state:
        st.session_state[DRAFT_KEY] = {"values": {}}

    def attempt(method, route, *args, **kwargs):
        st.session_state.requests.append((method, route))
        if route == "/catalog/configurations?status=qualified&limit=250":
            return {"items": st.session_state.cards, "total": len(st.session_state.cards),
                    "catalog_hash": st.session_state.catalog_hash}
        if route == "/jobs/saved/report":
            return st.session_state.saved
        raise AssertionError((method, route))

    if st.button("بازگشایی گزارش"):
        st.session_state.reopened = True
    if st.session_state.get("reopened"):
        report = attempt("GET", "/jobs/saved/report")
        _summary(report, {"job_status": "completed"}, None, None, True, "tab")
        return
    config = _configuration(attempt, CATALOG_FIXED, None)
    _, fixed = _selected_solver(attempt, CATALOG_FIXED, config, False)
    _requirements(CATALOG_FIXED, None, config, open_connections=None, open_library=None)
    if fixed:
        st.session_state.request = _payload(
            st.session_state.problem, CATALOG_FIXED, {
                "max_objective_evaluations": 1002, "max_compute_seconds": 30,
                "master_seed": 1405, "explain_via_llm": False,
            }, {},
            config, None, fixed,
        )


def test_fixed_wizard_selects_de40_and_reopens_saved_configuration(ui_session):
    page = AppTest.from_function(_workflow_page)
    page.session_state["requests"] = []
    page.session_state["cards"] = [_row(DE40, 40), _row(DE30, 30, default=True), {
        **_row("f" * 64, 30), "implementation_id": "mealpy:swarm_based.GWO:OriginalGWO", "class_name": "OriginalGWO",
        "budget_policy_status": "NUMERIC_POLICY_QUALIFICATION_REQUIRED",
    }]
    page.session_state["catalog_hash"] = CATALOG
    page.session_state["problem"] = {"kind": "structured_problem", "problem": {
        "schema_version": "1.0", "deterministic": True,
        "variables": [{"name": name, "type": "real", "lower": -5, "upper": 5} for name in ("x1", "x2")],
        "objective": {"sense": "minimize", "source": {"kind": "expression", "expression": "x1**2+x2**2"}},
        "parameters": {}, "constraints": [],
    }}
    saved = {
        "selected_algorithm_id": DE, "selected_config_id": DE40,
        "solution_origin": {"trial_id": "trial", "execution_id": "main-execution"},
        "trials": [{"phase": "main", "trial_id": "trial", "catalog_hash": CATALOG, "config_id": DE40,
                    "configuration_snapshot": {"pop_size": 40}}],
    }
    page.session_state["saved"] = deepcopy(saved)
    page.run()
    assert not page.exception
    select = page.selectbox[0]
    assert any("pop_size=30" in label and "پیش‌فرض" in label for label in select.options)
    assert any("pop_size=40" in label and DE40[:8] in label for label in select.options)
    assert all("OriginalGWO" not in label for label in select.options)
    assert any("پیکربندی‌های تأییدشدهٔ سازگار با این مسیر: 2" in line.value for line in page.caption)
    assert any("نیازمند تأیید سیاست عددی" in line.value for line in page.info)
    select.select(DE40).run()
    assert not page.exception
    policy = page.session_state["request"]["policy"]
    assert (policy["fixed_implementation_id"], policy["fixed_config_id"]) == (DE, DE40)
    assert page.session_state["request"]["catalog_hash"] == CATALOG

    page.session_state["cards"] = [_row(DE30, 30, default=True)]
    page.button[0].click().run()
    assert not page.exception
    assert page.session_state["saved"] == saved
    assert page.session_state["requests"][-1] == ("GET", "/jobs/saved/report")
    assert any(value.value == DE40 for value in page.text)
    assert any('"pop_size":40' in value.value.replace(" ", "") for value in page.json)


def _catalog_panel_page():
    import streamlit as st

    from p_mc_optimizer.ui.catalog import _configuration_panel

    def attempt(method, route, data=None):
        if method != "GET":
            st.session_state.sent.append((method, route, data))
            return {"accepted": True}
        return {"items": st.session_state.cards, "total": len(st.session_state.cards)}

    _configuration_panel(attempt, st.session_state.cards)


def test_variant_panel_rejects_duplicate_parameter_and_submits_valid_override(ui_session):
    page = AppTest.from_function(_catalog_panel_page)
    page.session_state["cards"] = [_row(DE30, 30, default=True)]
    page.session_state["sent"] = []
    page.run()
    page.selectbox[0].select(DE).run()
    assert not page.exception
    page.text_area[0].set_value('{"pop_size":40,"pop_size":30}')
    page.button[0].click().run()
    assert page.error and not page.session_state["sent"]
    page.text_area[0].set_value('{"pop_size":40}')
    page.button[0].click().run()
    assert not page.exception
    assert page.session_state["sent"] == [
        ("POST", "/catalog/configurations", {"implementation_id": DE, "overrides": {"pop_size": 40}})]


def test_demo_inventory_paginates_implementations_without_expanding_variants():
    target = sorted(TARGETS)[0]
    pages = [
        {"items": [{"implementation_id": str(i)} for i in range(250)], "total": 251, "catalog_hash": CATALOG},
        {"items": [{"implementation_id": target, "config_id": DE30}], "total": 251, "catalog_hash": CATALOG},
    ]
    calls = []

    def list_implementations(*, limit, offset=0):
        calls.append((limit, offset))
        return pages[offset // 250]

    preparation = SimpleNamespace(catalog=SimpleNamespace(list_implementations=list_implementations))
    assert DemoPreparation._inventory(preparation) == {target: {"implementation_id": target, "config_id": DE30}}
    assert calls == [(250, 0), (250, 250)]


def test_html_and_csv_keep_selected_and_origin_configs_separate():
    selected = {"implementation_id": DE, "config_id": DE30, "catalog_hash": CATALOG,
                "phase": "main", "trial_id": "main", "parameters": {"pop_size": 30}}
    origin = {"implementation_id": DE, "config_id": DE40, "catalog_hash": CATALOG,
              "phase": "pilot", "trial_id": "pilot", "execution_id": "pilot-execution",
              "parameters": {"pop_size": 40}, "effective_parameters": {"pop_size": 40}}
    report = {"schema_version": "2.0", "selected_configuration": selected, "solution_origin": origin,
              "trials": [selected, origin]}
    before = deepcopy(report)
    for html in (html_bytes(report).decode(), render_view_model_html(build_report_view_model(report))):
        assert all(value in html for value in ("پیکربندی منتخب", "پیکربندی مولد جواب", DE30, DE40, "pilot-execution"))
    rows = list(csv.DictReader(io.StringIO(trial_report_csv(report).decode())))
    assert [row["config_id"] for row in rows] == [DE30, DE40]
    assert [row["solution_origin"] for row in rows] == ["False", "True"]
    assert rows[1]["effective_parameters"] == '{"pop_size": 40}'
    assert report == before
    old = {"trials": [{"trial_id": "old", "config_id": DE30}]}
    assert trial_report_csv(old) == csv_bytes(old["trials"], TRIAL_COLUMNS)
