"""Offline portfolio and evidence interactions through the Streamlit API boundary."""
import sys

import pytest
from streamlit.testing.v1 import AppTest


def _page():
    import streamlit as st

    from p_mc_optimizer.ui.portfolio import evidence_panel, portfolio_panel

    identity = "b" * 64
    path = "/catalog/portfolio/" + identity
    st.session_state.setdefault("calls", [])
    st.session_state.setdefault("status", "preview")

    def attempt(method, route, data=None):
        st.session_state.calls.append((method, route, data))
        if route == "/agent/method-evidence?offset=10&limit=10":
            assert method == "GET"
            return {"errors": [], "has_next": False, "items": [{
                "source_id": "guide", "claim": {"class_path": "mealpy.evolutionary_based.DE.OriginalDE"},
                "match": {"installed_version": "3.0.3", "reason": "exact"},
                "stale": True, "conflicts": ["another-claim"], "conflicting_values": [],
                "configurations": [{"eligible": True, "config_id": "approved"},
                                   {"eligible": False, "config_id": "other", "reason": "INACTIVE"}],
            }]}
        if method == "POST":
            if route == "/catalog/portfolio/preview":
                return {"plan_id": identity}
            assert route in {path + "/approve", path + "/cancel"}
            st.session_state.status = "running" if route.endswith("/approve") else "cancelled"
            return {"status": st.session_state.status}
        assert (method, route) == ("GET", path)
        usage = {"started_evaluations": 0, "charged_unknown": 0, "reserved_active": 0}
        caps = {"max_evaluations": 3000, "max_seconds": 300}
        return {
            "status": st.session_state.status, "plan_id": identity,
            "counts": {"implementations": 4, "families": 3, "configurations": 5, "pilot_compatible": 2},
            "selected_counts": {"implementations": 0, "families": 0, "configurations": 0, "pilot_compatible": 0},
            "targets": [{"implementation_id": "de", "config_id": "candidate",
                         "action": "base", "status": "discovered"}],
            "catalog_hash": "a" * 64, "environment": {}, "exclusions": [],
            "previous_usage": usage, "usage": usage, **caps,
            "batches": [{"scope": "base", "config_ids": ["candidate"], "status": "pending", **caps}],
        }

    portfolio_panel(attempt)
    evidence_panel(attempt)


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setitem(sys.modules, "__main__", sys.modules["__main__"])
    view = AppTest.from_function(_page).run()
    assert not view.exception and not view.session_state["calls"]
    return view


def _button(app, label):
    return next(button for button in app.button if button.label == label)


def _posts(app):
    return [call[1:] for call in app.session_state["calls"] if call[0] == "POST"]


def test_preview_is_free_and_only_explicit_approval_posts_the_frozen_caps(app):
    app.button(key="portfolio-preview").click().run()
    assert not app.exception and _button(app, "شروع بررسی").disabled
    assert any("4 پیاده‌سازی" in item.value and "5 تنظیم" in item.value for item in app.caption)
    assert any("از 1 هدف، 0 پیاده‌سازی" in item.value for item in app.markdown)
    assert "3,000" in app.checkbox[0].label and "300 ثانیه" in app.checkbox[0].label
    app.checkbox[0].check().run()
    assert _posts(app) == [("/catalog/portfolio/preview", None)]
    assert not _button(app, "شروع بررسی").disabled
    _button(app, "شروع بررسی").click().run()
    app.run()
    assert not app.exception and app.subheader[0].value == "در حال بررسی"
    assert _posts(app) == [("/catalog/portfolio/preview", None),
                           ("/catalog/portfolio/" + "b" * 64 + "/approve",
                            {"max_evaluations": 3000, "max_seconds": 300})]


def test_preview_cancel_and_reload_never_approve(app):
    app.button(key="portfolio-preview").click().run()
    _button(app, "انصراف از طرح").click().run()
    app.text_input[0].input("b" * 64)
    _button(app, "بازخوانی طرح").click().run()
    assert not app.exception and app.subheader[0].value == "لغو شد" and not app.checkbox
    assert _posts(app) == [("/catalog/portfolio/preview", None),
                           ("/catalog/portfolio/" + "b" * 64 + "/cancel", None)]


def test_local_evidence_browsing_separates_claims_and_configuration_status(app):
    app.number_input(key="p8-document-offset").set_value(11).run()
    assert not app.session_state["calls"]
    app.button(key="p8-evidence").click().run()
    assert not app.exception
    assert app.session_state["calls"] == [("GET", "/agent/method-evidence?offset=10&limit=10", None)]
    assert [item.value for item in app.text] == ["mealpy.evolutionary_based.DE.OriginalDE",
                                                "دارای صلاحیت · approved", "INACTIVE · other"]
    assert any("قدیمی" in item.value for item in app.warning)
    assert any("ادعاهای متفاوت" in item.value for item in app.warning)
