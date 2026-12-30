"""Redact restricted excerpts at download time without changing V2 history or its checksums."""
from __future__ import annotations

from pydantic import ValidationError

from .contracts import ResearchOutcome, SourceSnapshot
from .source_policy import effective_permissions


def public_download(repo, metadata, current):
    """Return None to serve the unmodified artifact. Unknown rights never authorize excerpts."""
    kind = metadata["kind"]
    if kind not in {"research_json", "report_json", "report_html"}:
        return None
    report = repo.get_report(metadata["job_id"])["report"]
    research = report.get("research") or {}
    if not research.get("evidence") and not research.get("documents"):
        return None
    original = (report.get("research_snapshot") or {}).get("source_snapshot")
    frozen = SourceSnapshot.model_validate(original) if original else None
    documents, evidence = research.get("documents", []), research.get("evidence", [])
    if research.get("schema_version") == "2.0" and any("source_id" not in row for row in evidence):
        # V2 passages identify their source through a document in this report.
        # Only the validated contract guarantees a unique readable document for
        # every passage. Otherwise the unknown source must still be withheld.
        try:
            ResearchOutcome.model_validate(research)
        except ValidationError:
            pass
        else:
            evidence = ()
    rights = {}
    for entry in [*documents, *evidence]:
        key = entry.get("source_id")
        if key not in rights:
            rights[key] = bool(frozen and effective_permissions(key, frozen, current)["redistribute"])
    if all(rights.values()):
        return None

    # Legacy report formats can duplicate source text in rationale, evidence and
    # explanation records. Publish the numerical fields plus reference metadata.
    from p_mc_optimizer.reporting import html_bytes, json_bytes
    keys = ("evidence_id", "source_id", "document_id", "requested_url", "final_url", "version_id",
            "observation_id", "text_sha256", "start", "end", "passage_sha256", "validated_at", "stale")
    refs = {group: [{k: row[k] for k in keys if k in row} for row in research.get(group, ())]
            for group in ("documents", "evidence")}
    refs.update(status=research.get("status"), content_withheld="REDISTRIBUTION_NOT_ALLOWED")
    if kind == "research_json":
        return json_bytes(refs)
    # Use the original stored report, never a new model generation.
    projection = {k: v for k, v in report.items() if k in (
        "schema_version", "job_id", "job_status", "solution_status", "partial_result",
        "selected_algorithm_id", "selected_configuration", "solution_origin", "best_x",
        "objective_raw", "progress", "trials", "budget", "effective_selection_policy",
    )}
    projection.update(research=refs, explanation_status="withheld", explanation={
        "source": "template", "summary_fa": "به دلیل محدودیت بازنشر، متن منابع و توضیح مدل حذف شده‌اند.",
        "limitations_fa": [], "evidence_refs": [],
    })
    if kind == "report_html":
        return html_bytes(projection)
    return json_bytes(projection)
