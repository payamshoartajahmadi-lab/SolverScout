import os
import subprocess
import sys
from functools import wraps
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from p_mc_optimizer.api.app import TOKEN_HEADER, create_app
from p_mc_optimizer.catalog.adapter import _installed_classes, current_library_version
from p_mc_optimizer.catalog.registration import _validator_bounds
from p_mc_optimizer.domain.models import DomainError
from p_mc_optimizer.ui.catalog import STATUSES
from p_mc_optimizer.ui.wizard import _catalog_configs


@pytest.fixture
def inventory(tmp_path):
    token = "offline-p1-catalog-fix"
    app = create_app(tmp_path, token, agent_autostart=False)
    app.state.catalog.discover()
    return TestClient(app, headers={TOKEN_HEADER: token}), app.state.catalog


@pytest.mark.parametrize("relative", [
    "swarm_based.GWO:GWO_WOA", "swarm_based.GWO:IGWO",
    "evolutionary_based.GA:SingleGA", "evolutionary_based.CRO:OCRO",
    "evolutionary_based.DE:OriginalDE",
])
def test_registration_checks_unchanged_inherited_bounds_without_running_constructor(inventory, monkeypatch, relative):
    client, store = inventory
    identity = f"mealpy:{relative}"
    cls = _installed_classes(current_library_version())[identity]

    @wraps(cls.__init__)
    def forbid(*args, **kwargs):
        pytest.fail("Catalog registration called the constructor")

    monkeypatch.setattr(cls, "__init__", forbid)

    def register(size):
        return client.post("/catalog/configurations", json={"implementation_id": identity, "overrides": {"pop_size": size}})

    before = store.list_configurations(implementation_id=identity)["total"]
    for outside in (0, 4, 10001):
        response = register(outside)
        assert response.status_code == 422
        assert response.json()["error_code"] == "CATALOG_CONFIGURATION_INVALID"
        assert store.list_configurations(implementation_id=identity)["total"] == before

    for valid in (5, 40, 10000):
        response = register(valid)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "discovered"
        assert response.json()["qualification"] is None

    added = store.list_configurations(implementation_id=identity)["items"]
    if relative == "evolutionary_based.DE:OriginalDE":
        default, = (row for row in added if row["is_default"])
        assert default["config_id"] == "e1984096244b837198b08c35cb70a33622d4220e39f7b207a042e04dd65a8771"
        assert register(40).json()["config_id"] == "714f22442d17d3793694e734cf059df9121d2a07dd79b3d3497357796fc15fb2"


def test_displayed_catalog_statuses_are_valid_api_filters(inventory):
    client, _ = inventory
    assert "registered" not in STATUSES
    for status in STATUSES:
        assert client.get("/catalog/implementations", params={"status": status}).status_code == 200


def test_inherited_bounds_follow_renamed_keywords_and_reject_transformed_arguments():
    class Parent:
        def __init__(self, count=10):
            self.count = self.validator.check_int("count", count, [5, 10000])

    class Renamed(Parent):
        def __init__(self, population=10):
            super().__init__(count=population)

    class Transformed(Parent):
        def __init__(self, population=10):
            super().__init__(count=population + 1)

    assert _validator_bounds(Renamed, ["population"]) == {"population": [(int, [5, 10000])]}
    with pytest.raises(DomainError, match="population"):
        _validator_bounds(Transformed, ["population"])


def test_fixed_catalog_options_filter_by_budget_policy_on_every_page(monkeypatch):
    def row(config_id, budget_status):
        return {"config_id": config_id, "status": "qualified", "budget_policy_status": budget_status}

    page = {"total": 252, "catalog_hash": "a" * 64, "items": [
        row(str(index), "NUMERIC_POLICY_QUALIFICATION_REQUIRED") for index in range(250)
    ]}
    calls = []

    def attempt(method, route):
        calls.append((method, route))
        return {"catalog_hash": page["catalog_hash"], "items": [
            row("qualified", "qualified"), row("outdated", "NUMERIC_POLICY_ENVIRONMENT_MISMATCH"),
        ]}

    assert set(_catalog_configs(attempt, page, dimension=2)) == {"qualified"}
    assert calls == [("GET", "/catalog/configurations?status=qualified&limit=250&offset=250")]
    assert not _catalog_configs(attempt, page, dimension=31)
    monkeypatch.setattr("p_mc_optimizer.ui.wizard.st.warning", lambda _: None)
    assert not _catalog_configs(lambda *_: {"catalog_hash": "b" * 64}, page)


@pytest.mark.parametrize("package_first", [True, False])
def test_package_shortlist_is_callable_regardless_of_import_order(package_first):
    imports = [
        "from p_mc_optimizer.catalog import shortlist as public",
        "from p_mc_optimizer.catalog.shortlist import shortlist as direct",
    ]
    if not package_first:
        imports.reverse()
    code = "\n".join([*imports, "assert callable(public) and public is direct"])
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, "-B", "-c", code], check=True,
                   env={**os.environ, "PYTHONPATH": str(root / "src")}, timeout=15)
