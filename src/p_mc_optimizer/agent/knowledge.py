"""Join descriptive evidence to immutable job records, never to a future catalog."""
from __future__ import annotations

from collections import defaultdict

from p_mc_optimizer.catalog import CatalogStore
from p_mc_optimizer.catalog.configuration_exclusions import catalog_exclusion
from p_mc_optimizer.research.contracts import SourceSnapshot
from p_mc_optimizer.research.library_retrieval import LibraryRetriever
from p_mc_optimizer.research.method_evidence import consolidate, extract, installed_classes, public_claim
from p_mc_optimizer.research.source_policy import effective_permissions

from . import storage as db


def browse(engine, *, offset=0, limit=10):
    """Explicit, local-only page. Preview does not qualify or enable anything."""
    snapshot = engine.search_settings.get_sources()
    docs = LibraryRetriever(engine.library).documents(snapshot, limit=limit + 1, offset=offset)
    available = installed_classes()
    catalog = CatalogStore(engine.repo.path).list_configurations(limit=None)
    configs = defaultdict(list)
    for item in catalog["items"]:
        reason = catalog_exclusion(item)
        configs[item["implementation_id"]].append({
            "config_id": item["config_id"], "eligible": reason is None, "reason": reason,
            "pilot_500_compatible": item.get("pilot_500_compatible") is True and not reason,
            "qualification_sha256": db.digest(item["qualification"]) if item["qualification"] else None,
        })
    rows, errors = [], []
    for doc in docs[:limit]:
        grants = effective_permissions(doc["source_id"], snapshot, engine.search_settings.get_sources())
        if not grants["store"]:
            errors.append({"document_id": doc["document_id"], "reason": "SOURCE_PERMISSION_REVOKED"})
            continue
        text = engine.library.load_text(doc["text_sha256"])
        if not text:
            errors.append({"document_id": doc["document_id"], "reason": "SOURCE_SNAPSHOT_CHANGED"})
            continue
        doc["document_version"] = (doc.get("discovery") or {}).get("document_version")
        for claim in extract(doc, text, grants, available):
            rows.append({**claim, "stale": doc["stale"]})
    claims = consolidate(rows)
    for row in claims:
        row["configurations"] = configs.get(row["match"]["implementation_id"], [])
    return {"catalog_hash": catalog["catalog_hash"], "source_revision": snapshot.revision,
            "documents": len(docs[:limit]), "has_next": len(docs) > limit, "errors": errors, "items": claims}


def attach(executor, job, passage, text):
    """Persist claims beside the original private source ref. Never send them as instructions."""
    if not passage.get("observation_id"):
        return
    frozen = SourceSnapshot.model_validate(job["source_policy"]["source_snapshot"])
    grants = effective_permissions(passage["source_id"], frozen, executor.search_settings.get_sources())
    if not grants["store"] or not grants["send_to_model"]:
        raise db.RefError("SOURCE_PERMISSION_REVOKED", "دسترسی به شاهد برای این کار مجاز نیست.")
    doc = {**passage, "text_sha256": passage["document_sha256"], "source_revision": frozen.revision,
           "final_url": passage["document_url"], "truncated": passage.get("document_truncated")}
    passage["permissions"] = grants
    if "## " in passage["text"]:
        passage["method_evidence"] = extract(doc, text, grants, installed_classes(),
                                             span=(passage["start"], passage["end"]))


def method_trace(records, inventory):
    """Only join a method to decisions after its observation. Never infer causation from a citation."""
    seen, claims, decisions = defaultdict(list), [], []
    cards = {(c["implementation_id"], c["config_id"]): c for c in inventory.get("cards", ())}
    for record in records:
        if record["kind"] == "source":
            for claim in record.get("method_evidence", ()):
                claims.append(claim)
                key = claim["match"]["implementation_id"]
                if key and claim["evidence_id"] not in seen[key]:
                    seen[key].append(claim["evidence_id"])
        elif record["kind"] == "routing_decision":
            for group in ("eligible", "excluded"):
                for option in record.get(group, ()):
                    key = option.get("implementation_id") or option["solver_id"]
                    config = option.get("config_id")
                    if not seen.get(key):
                        continue
                    card = cards.get((key, config), {})
                    decisions.append({
                        "decision_ref": record["ref"], "policy": record["policy_version"],
                        "catalog_hash": option.get("catalog_hash") or inventory.get("catalog_hash"),
                        "implementation_id": key, "config_id": config,
                        "qualification_sha256": card.get("qualification_sha256") or option.get("qualification_sha256"),
                        "certificate_hash": card.get("certificate_hash"), "evidence_ids": list(seen[key]),
                        "disposition": group, "reasons": option.get("reason_codes") or
                        ([option["reason_code"]] if option.get("reason_code") else record["reason_codes"]),
                        "run_ref": None, "observation": None,
                    })
        elif record["kind"] == "routing_outcome" and record.get("phase") == "dispatch":
            actual = record.get("actual") or {}
            for entry in decisions:
                if (record["decision_ref"] == entry["decision_ref"] and record.get("run_ref")
                        and entry["config_id"] and entry["config_id"] == actual.get("config_id")
                        and entry["implementation_id"] == actual.get("implementation_id")
                        and entry["catalog_hash"] == actual.get("catalog_hash")):
                    entry.update(run_ref=record["run_ref"], observation=actual.get("backend_status"))
    return {"claims": [public_claim(row) for row in consolidate(claims)], "decisions": decisions}


def public_source(row):
    """Do not publish private snippets, document titles or verbatim descriptive fields."""
    if row.get("source_kind") == "uploaded_document":
        return row
    if not (row.get("permissions") or {}).get("redistribute"):
        row = {k: v for k, v in row.items() if k not in ("text", "title", "method_evidence")}
        return {**row, "content_withheld": "REDISTRIBUTION_NOT_ALLOWED"}
    return {k: v for k, v in row.items() if k != "method_evidence"}


def export_report(executor, job, sources, value):
    """Apply current restrictions on a copy, including pre-P8 snapshots."""
    from p_mc_optimizer.application.errors import ApiError
    from .source_read import validate_history

    try:
        validate_history(executor, job, sources, for_model=False)
    except db.RefError as error:
        raise ApiError(409, error.code, error.message_fa) from error
    if not sources:
        return value
    frozen = SourceSnapshot.model_validate(job["source_policy"]["source_snapshot"])
    current = executor.search_settings.get_sources()
    restricted = {r["source_id"] for r in sources if r.get("source_id") and not (
        (r.get("permissions") or {}).get("redistribute")
        and effective_permissions(r["source_id"], frozen, current)["redistribute"])}
    if not restricted:
        return value
    facts = dict(value["facts"], private_narrative=True)

    def updated(row):
        return {**row, "permissions": {**(row.get("permissions") or {}), "redistribute": False}}

    facts["records"] = [public_source(updated(row)) if row["kind"] == "source"
                        and row.get("source_id") in restricted else row for row in facts.get("records", ())]
    trace = facts.get("method_evidence")
    if trace:
        claims = [public_claim(updated(row)) if row["source_id"] in restricted else row for row in trace["claims"]]
        facts["method_evidence"] = {**trace, "claims": claims}
    # A model may have quoted the restricted document. Do not expose its free-form
    # response on the export path. The original local answer remains unchanged.
    return {**value, "facts": facts, "final": None, "narrative_origin": "deterministic_fallback",
            "answer_markdown": "مجوز بازنشر متن یکی از منابع موجود نیست. شواهد ساخت‌یافتهٔ اجرا در ادامه آمده‌اند."}
