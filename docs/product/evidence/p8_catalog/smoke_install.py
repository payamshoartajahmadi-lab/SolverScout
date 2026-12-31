"""Offline installed-package smoke. No portfolio approval and no external network."""
import importlib.metadata
import json
from pathlib import Path
import platform
import secrets
import sys
import tempfile

from fastapi.testclient import TestClient
import p_mc_optimizer
from p_mc_optimizer.api.app import TOKEN_HEADER, create_app
from p_mc_optimizer.catalog.store import CatalogStore


def main():
    if not __debug__ or not Path(p_mc_optimizer.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError("Run under the freshly installed venv using python -I.")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        token = secrets.token_hex(24)

        def session():
            return TestClient(create_app(root, token, agent_autostart=False), headers={TOKEN_HEADER: token})

        api = session()
        store = CatalogStore(root / "state.sqlite3")
        assert not store.qualification_ledger()["batches"]
        assert store.list_configurations(limit=1)["total"] == 0
        plan = api.post("/catalog/portfolio/preview", json={}).raise_for_status().json()
        path = "/catalog/portfolio/" + plan["plan_id"]
        assert api.get(path).raise_for_status().json()["status"] == "preview"
        assert api.post(path + "/cancel", json={}).raise_for_status().json()["status"] == "cancelled"
        api.close()
        restarted = session()
        result = restarted.get(path).raise_for_status().json()
        restarted.close()
        assert result["status"] == "cancelled" and not any(result["usage"].values())
        assert not store.qualification_ledger()["batches"]
        print(json.dumps({"installed": importlib.metadata.version("p-mc-optimizer"),
                          "python": platform.python_version(), "system": platform.system(),
                          "arch": platform.machine(), "isolated_import": True, "starting_rows": 0,
                          "discovered": plan["discovered_count"], "proposed": len(plan["targets"]),
                          "after_reopen": result["status"], "usage": result["usage"],
                          "reservations": 0}, indent=2))


if __name__ == "__main__":
    main()
