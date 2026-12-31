"""Read exact, authorized source snapshots with no network access."""
from hashlib import sha256
from pathlib import Path
from time import monotonic

from p_mc_optimizer.research.contracts import SourceSnapshot
from p_mc_optimizer.research.source_policy import SourcePolicyError, SourcePolicy, effective_permissions

from . import storage as db
from .data import DOCUMENT_SUFFIXES, DataError, read_data


def _fail(code, message, **details):
    return db.RefError(code, message, details)


def _missing():
    return _fail("SOURCE_SNAPSHOT_MISSING", "نسخهٔ ذخیره‌شدهٔ منبع در دسترس نیست.")


def _changed():
    return _fail("SOURCE_SNAPSHOT_CHANGED", "محتوای منبع با نسخهٔ ثبت‌شده یکسان نیست.")


def _uploaded_source(executor, job_id, artifact_ref, timeout, cancelled):
    with executor.repo.connect() as conn:
        artifact = db.resolve_file(conn, job_id, artifact_ref, "artifact_ref")
        snapshots = db.refs(conn, job_id, "source_document")
    if Path(artifact["name"]).suffix.lower() not in DOCUMENT_SUFFIXES:
        raise _fail("SOURCE_TEXT_UNAVAILABLE", "فقط فایل PDF، Markdown یا متن قابل خواندن است.")
    try:
        path = executor.artifact_path(artifact)
    except db.RefError as exc:
        raise (_changed() if exc.code == "ARTIFACT_SNAPSHOT_CHANGED" else _missing()) from exc
    snapshot = next((item for item in snapshots if item["original_artifact_ref"] == artifact["ref"]), None)
    if snapshot is None:
        try:
            extracted = read_data(path, artifact["name"], {"document_sha256": artifact["sha256"]}, timeout, cancelled)
        except DataError as exc:
            if exc.code in {"ENCODING_UNSUPPORTED", "DATA_FORMAT_INVALID", "PDF_ENCRYPTED"}:
                raise _fail("SOURCE_TEXT_UNAVAILABLE", "متن فایل قابل استخراج نیست.", parser_code=exc.code) from exc
            raise
        text = extracted["text"]
        if executor.sanitize(text) != text:
            raise _fail("SOURCE_TEXT_UNAVAILABLE", "متن منبع حاوی دادهٔ محرمانه است.")
        body = text.encode("utf-8")
        snapshot = {
            "source_kind": "uploaded_document",
            "original_artifact_ref": artifact["ref"],
            "raw_artifact_sha256": artifact["sha256"],
            "artifact_alias": artifact["alias"],
            "document_id": artifact["ref"],
            "version_id": None,
            "document_sha256": sha256(body).hexdigest(),
            "document_truncated": extracted["document_truncated"],
            "title": artifact["name"],
            "url": None,
            "stale": False,
        }
        with executor.repo.transaction() as conn:
            # The agent normally serializes tools. Also reuse any snapshot created while we parsed.
            existing = next((item for item in db.refs(conn, job_id, "source_document")
                             if item["original_artifact_ref"] == artifact["ref"]), None)
            if existing is None:
                snapshot["storage_name"], _ = db.save_bytes(executor.repo, body, ".txt")
                db.add_ref(conn, job_id, "source_document", snapshot)
            else:
                snapshot = existing
    if snapshot["raw_artifact_sha256"] != artifact["sha256"]:
        raise _changed()
    try:
        path = db.file_path(executor.repo, snapshot["storage_name"])
        body = path.read_bytes()
    except (db.RefError, OSError) as exc:
        raise _missing() from exc
    if sha256(body).hexdigest() != snapshot["document_sha256"]:
        raise _changed()
    return snapshot, body.decode("utf-8")


def _library_text(executor, job, source, *, for_model=True):
    policy = job["source_policy"]
    source_id, url = source.get("source_id"), source.get("document_url") or source.get("url")
    observation_id = source.get("observation_id")
    observation = executor.library.saved_observation(observation_id) if observation_id else None
    if observation:
        targets = (observation["requested_url"], *observation.get("redirect_chain", ()), observation["final_url"])
    else:
        targets = (url,)
    try:
        if source_id not in policy.get("source_ids", ()) or not url:
            raise SourcePolicyError("SOURCE_NOT_ALLOWED")
        frozen = SourceSnapshot.model_validate(policy["source_snapshot"])
        current = executor.search_settings.get_sources()
        grants = effective_permissions(source_id, frozen, current)
        if not grants["store"] or (for_model and not grants["send_to_model"]):
            raise SourcePolicyError("SOURCE_PERMISSION_REVOKED")
        for snapshot in (frozen, current):
            scope = SourcePolicy(snapshot)
            for target in targets:
                scope.match(target, (source_id,))
    except SourcePolicyError as exc:
        raise _fail("SOURCE_PERMISSION_REVOKED", "دسترسی به این منبع در سیاست ثابت کار یا سیاست فعلی مجاز نیست.") from exc
    document_sha = source.get("document_sha256")
    if not document_sha:
        raise _fail("SOURCE_TEXT_UNAVAILABLE", "برای این منبع متن کامل ثبت نشده است.")
    if observation_id and observation is None:
        raise _missing()
    if observation:
        document = observation["document"]
        if (observation["source_id"] != source_id or observation["version_id"] != source["version_id"]
                or observation["document_id"] != source["document_id"]
                or observation["observation_id"] != observation_id or observation["final_url"] != url
                or document["text_sha256"] != document_sha):
            raise _changed()
        if observation.get("raw_available") and executor.library.load_raw(document["bytes_sha256"]) is None:
            raw = executor.library._artifact(document["bytes_sha256"], ".bin")
            raise _changed() if raw is not None and raw.exists() else _missing()
    text = executor.library.load_text(document_sha)
    if text is None:
        artifact = executor.library._artifact(document_sha, ".txt")
        if artifact is not None and artifact.exists():
            raise _changed()
        raise _missing()
    if not text.strip() or executor.sanitize(text) != text:
        raise _fail("SOURCE_TEXT_UNAVAILABLE", "متن قابل ارائه برای این منبع در دسترس نیست.")
    if "passage_sha256" in source:
        start, end = source.get("start"), source.get("end")
        if (type(start) is not int or type(end) is not int or not 0 <= start <= end <= len(text)
                or text[start:end] != source.get("text")
                or sha256(text[start:end].encode()).hexdigest() != source["passage_sha256"]):
            raise _changed()
    return text


def validate_history(executor, job, records, *, for_model):
    """Reauthorize the exact stored passages before a new send or a historical export."""
    from .knowledge import method_trace, public_source

    sources = [r for r in records if r["kind"] == "source"]
    for source in sources:
        if db.digest({k: v for k, v in source.items() if k not in ("ref", "kind", "sha256")}) != source["sha256"]:
            raise _changed()
        if source.get("source_kind") == "uploaded_document":
            continue
        if "permissions" in source and not source.get("observation_id"):
            raise _missing()
        _library_text(executor, job, source, for_model=for_model)
    if report := job.get("report"):
        facts = report["facts"]
        saved = [r for r in facts.get("records", ()) if r["kind"] == "source"]
        if len(saved) != len(sources):
            raise _missing()
        for row, original in zip(saved, sources):
            # Legacy reports stored the original excerpt, P8 stores the public projection.
            expected = public_source(original) if "permissions" in original else original
            if row != {k: v for k, v in expected.items() if k != "storage_name"}:
                raise _changed()
        claims = (facts.get("method_evidence") or {}).get("claims", [])
        if claims != method_trace(sources, {})["claims"]:
            raise _changed()


def read_source(executor, job, args, timeout, cancelled):
    identity = job["job_id"]
    parent_ref = args["source_ref"]
    deadline = monotonic() + timeout
    if cancelled():
        raise DataError("USER_CANCELLED", "خواندن منبع لغو شد.", status="cancelled")
    if deadline <= monotonic():
        raise DataError("BUDGET_EXHAUSTED", "مهلت خواندن منبع تمام شده است.", status="rejected")
    if parent_ref is None:
        source, text = _uploaded_source(executor, identity, args["artifact_ref"], timeout, cancelled)
    else:
        with executor.repo.connect() as conn:
            source = db.get_ref(conn, identity, parent_ref, {"source"})
        if source.get("source_kind") == "uploaded_document":
            uploaded, text = _uploaded_source(executor, identity, source["original_artifact_ref"],
                                               timeout, cancelled)
            if uploaded["document_sha256"] != source["document_sha256"]:
                raise _changed()
        else:
            text = _library_text(executor, job, source)
    if cancelled():
        raise DataError("USER_CANCELLED", "خواندن منبع لغو شد.", status="cancelled")
    if monotonic() >= deadline:
        raise DataError("DATA_TIMEOUT", "مهلت خواندن منبع پایان یافت.", status="timed_out")
    total, start = len(text), args["offset"]
    if start > total:
        raise _fail("SOURCE_RANGE_INVALID", "مکان شروع از انتهای متن ذخیره‌شده عبور کرده است.",
                    field_path="offset", received=start, total_characters=total)
    end = min(start + args["limit"], total)
    passage = text[start:end]
    payload = {key: source[key] for key in (
        "source_id", "document_url", "observation_id", "document_version", "fetched_at",
        "validated_at", "published_at", "updated_at", "parser_version", "artifact_alias",
        "raw_artifact_sha256", "document_id", "document_sha256", "title", "url",
    ) if key in source}
    payload.update(
        parent_source_ref=parent_ref,
        source_kind=source.get("source_kind", "library_document"),
        original_artifact_ref=source.get("original_artifact_ref"),
        version_id=source.get("version_id"),
        passage_sha256=sha256(passage.encode("utf-8")).hexdigest(),
        text=passage, start=start, end=end, total_characters=total,
        next_offset=end if end < total else None,
        document_truncated=bool(source.get("document_truncated")), stale=bool(source.get("stale")),
    )
    if not passage:
        return {"source_ref": None, **payload}
    from .knowledge import attach
    private = dict(payload)
    attach(executor, job, private, text)
    keys = ("source_kind", "source_id", "document_id", "document_sha256", "version_id", "observation_id", "start", "end")
    with executor.repo.transaction() as conn:
        existing = next((item for item in db.refs(conn, identity, "source")
                         if all(item.get(key, "library_document" if key == "source_kind" else None)
                                == payload.get(key) for key in keys)), None)
        if existing is None:
            ref = db.add_ref(conn, identity, "source", private)
        else:
            ref = existing["ref"]
            payload["parent_source_ref"] = existing.get("parent_source_ref")
    return {"source_ref": ref, **payload}
