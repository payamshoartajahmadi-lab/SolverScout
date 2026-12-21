import json

from streamlit.testing.v1 import AppTest

from p_mc_optimizer.reporting import html_bytes, json_bytes
from p_mc_optimizer.reporting.landscape import configuration_analysis_view
from test_p1_catalog_ui import ui_session


DE = "mealpy:evolutionary_based.DE:OriginalDE"


def _settings_page():
    import streamlit as st

    from p_mc_optimizer.ui.wizard import CATALOG, CATALOG_FIXED, DRAFT_KEY, _adaptive_configuration

    if DRAFT_KEY not in st.session_state:
        st.session_state[DRAFT_KEY] = {"values": {}}
    policy = st.radio("روش", [CATALOG, CATALOG_FIXED])
    st.text(str(_adaptive_configuration(policy)))


def test_p2_wizard_accepts_optional_analysis_and_keeps_fixed_explicit(ui_session):
    page = AppTest.from_function(_settings_page).run()
    assert not page.exception and page.text[0].value == "False"
    page.checkbox[0].check().run()
    assert not page.exception and page.text[0].value == "True"
    page.radio[0].set_value("catalog_fixed").run()
    assert not page.exception and page.checkbox[0].proto.disabled
    assert page.text[0].value == "False"


def test_p2_saved_configuration_view_uses_shortlist_and_verified_status_separately():
    source = {"history_artifact_id": "stored-profile"}
    report = {
        "schema_version": "2.0", "solution_status": "validation_failed", "selected_algorithm_id": "algo-other",
        "configuration_profile": {"source": source, "extraction_seconds": 0.001, "landscape_features": {
            "sample_count": 492, "interaction_strength": 0.75, "quadratic_model_r2": None,
        }},
        "configuration_decision": {"recommendations": [{
            "implementation_id": DE, "proposed_config_id": "a" * 64, "effective_config_id": "b" * 64,
            "default_config_id": "b" * 64, "proposed_population": 40, "effective_population": 30,
            "reason": "proposed_configuration_unqualified",
        }]},
        "trials": [],
    }
    original = json.loads(json_bytes(report))
    html = html_bytes(report).decode()
    assert dict(configuration_analysis_view(report))["برازش درجهٔ دو (R²)"] == "نامعلوم"
    assert "پیشنهاد پیکربندی" in html and "a" * 64 in html and "b" * 64 in html
    assert "این تنظیم در مقایسهٔ روش‌ها اجرا شد" not in html
    assert "validation_failed" in html and "algo-other" in html
    assert report == original
    report["trials"] = [{"phase": "pilot", "implementation_id": DE, "config_id": "b" * 64}]
    view = dict(configuration_analysis_view(report))
    assert view["پایلوت‌های شروع‌شده"] == view["تکرارهای معتبر پایلوت"] == 0
    assert "این تنظیم در رتبه‌بندی معتبر پایلوت شرکت کرد" not in html_bytes(report).decode()
    assert configuration_analysis_view({"schema_version": "2.0"}) is None
    assert "پیشنهاد پیکربندی" not in html_bytes({"schema_version": "2.0"}).decode()
