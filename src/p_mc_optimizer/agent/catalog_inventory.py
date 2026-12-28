"""Job-local authorization boundary for Catalog V2 (independent of source claims)."""
from __future__ import annotations

from p_mc_optimizer.catalog.configuration import digest
from p_mc_optimizer.catalog.configuration_exclusions import certificate_exclusion, configuration_exclusion
from p_mc_optimizer.catalog.models import CatalogSnapshot, cards_hash

from . import storage as db


def _entry(card, certificate):
    return {"implementation_id": card.implementation_id, "config_id": card.config_id,
            "card_sha256": digest(card.model_dump(mode="json")),
            "qualification_sha256": digest(card.qualified_report.model_dump(mode="json")),
            "pilot_500_compatible": card.pilot_500_compatible,
            "certificate_hash": (certificate or {}).get("certificate_hash")}


def _admitted(card, certificate):
    return (configuration_exclusion(card.configuration, card.qualified_report) is None
            and certificate_exclusion(card.implementation_id, card.config_id, certificate) is None)


def frozen(conn, job_id, store, *, current=None, certificates=None):
    """Freeze once at first discovery, profile reservation or explicit selection.

    A new qualification cannot enter a pending job. A revoked pair can still exit.
    Keep the digests separate from the original immutable CatalogSnapshot contract.
    """
    records = db.refs(conn, job_id, "catalog_inventory")
    if records:
        record = records[0]
        payload = {key: value for key, value in record.items() if key not in {"ref", "kind", "sha256"}}
        if (len(records) != 1 or record.get("job_id") != job_id or record.get("schema_version") != "agent_catalog.v1"
                or digest(payload) != record["sha256"]):
            raise db.RefError("CATALOG_CONFIGURATION_CHANGED", "هویت فهرست مجاز این کار تغییر کرده است.")
        return record
    snapshot, defaults = current or store.read_execution_catalog(conn)
    inventory = store.list_configurations(limit=None)
    if inventory["catalog_hash"] != snapshot.catalog_hash:
        raise db.RefError("CATALOG_CONFIGURATION_CHANGED", "کاتالوگ هنگام ثبت فهرست تغییر کرد.")
    if certificates is None:
        certificates = {item["config_id"]: item["budget_policy_qualification"] for item in inventory["items"]}
    payload = {
        "schema_version": "agent_catalog.v1", "job_id": job_id, "catalog_hash": snapshot.catalog_hash,
        "defaults": defaults,
        "known_config_ids": [item["config_id"] for item in inventory["items"]],
        "cards": [_entry(card, certificates.get(card.config_id)) for card in snapshot.cards
                  if _admitted(card, certificates.get(card.config_id))],
    }
    identity = db.add_ref(conn, job_id, "catalog_inventory", payload)
    return dict(payload, ref=identity, kind="catalog_inventory", sha256=digest(payload))


def allows(inventory, card, certificate):
    return _entry(card, certificate) in inventory["cards"]


def restrict(items, inventory):
    """Expose current denials, but retain the job's identity for surviving pairs."""
    known = set(inventory["known_config_ids"])
    items[:] = [item for item in items if not item.get("config_id") or item["config_id"] in known]
    admitted = {(row["implementation_id"], row["config_id"]): row for row in inventory["cards"]}
    for item in items:
        if not item.get("config_id"):
            continue
        entry = admitted.get((item["id"], item["config_id"]))
        item["catalog_hash"] = inventory["catalog_hash"]
        item["is_default"] = inventory["defaults"].get(item["id"]) == item["config_id"]
        if item["available"] and (entry is None or any(item.get(key) != entry[key] for key in
                ("qualification_sha256", "certificate_hash", "pilot_500_compatible"))):
            item.update(available=False, reason_code="CATALOG_CONFIGURATION_CHANGED")


def profile_catalog(conn, job_id, store):
    """Give ELA the intersection of live and originally authorized configurations."""
    snapshot, defaults = store.read_execution_catalog(conn)
    certificates = store.numeric_execution_snapshot(snapshot)["certificates"]
    inventory = frozen(conn, job_id, store, current=(snapshot, defaults), certificates=certificates)
    cards = tuple(card for card in snapshot.cards
                  if _admitted(card, certificates.get(card.config_id))
                  and allows(inventory, card, certificates.get(card.config_id)))
    return CatalogSnapshot(catalog_hash=cards_hash(cards), cards=cards), inventory["defaults"]
