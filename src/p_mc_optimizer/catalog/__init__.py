"""Local installed implementation catalog and versioned numeric adapter."""
from importlib import import_module

from p_mc_optimizer.catalog.shortlist import shortlist

_EXPORTS = {
    "CatalogSnapshot": "models", "SolverCardV2": "models",
    "CATALOG_SCHEMA": "store", "CatalogStore": "store", "catalog_trial_request": "trials",
}
__all__ = [*_EXPORTS, "shortlist"]


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(name)
    value = getattr(import_module(f"{__name__}.{_EXPORTS[name]}"), name)
    globals()[name] = value
    return value
