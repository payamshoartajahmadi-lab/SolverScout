"""Exercise exact local source reads through the existing agent and parser."""
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.data import MAX_DOCUMENT_CHARACTERS
from p_mc_optimizer.research.settings import SourcesUpdate
from p_mc_optimizer.research.library_store import LibraryEntry

from test_engine import checked, reply, result_of, setup, start, tool
from test_sources import load_a2


def _upload(client, name, body):
    return checked(client.post("/agent/artifacts", files={"file": (name, body)}), 201)["artifact_ref"]


def _read(engine, job, **args):
    call = {"tool": "read_source", "id": db.new_id(), "arguments": db.dump(args), "timeout": 10}
    return engine.executor.run(engine.get(job), call, lambda: False, lambda: pytest.fail("unexpected fetch"))


def _pdf(text=None):
    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)
    if text:
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 10 Tf 10 50 Td ({text}) Tj ET".encode("ascii"))
        page.replace_contents(content)
    body = BytesIO()
    writer.write(body)
    return body.getvalue()


def test_upload_source_is_citable_from_model_and_reuses_unicode_ranges(tmp_path):
    text = "فاصله 🧪\r\nبررسی\n"
    raw = text.encode()
    seen = []

    def model(request):
        seen.append(True)
        if len(seen) == 1:
            return reply(calls=[tool("read", "read_source", {"artifact_ref": "input_1", "offset": 3, "limit": 5})])
        data = result_of(request, "read")["data"]
        assert data["text"] == text[3:8] and data["raw_artifact_sha256"] == sha256(raw).hexdigest()
        assert data["source_kind"] == "uploaded_document" and data["artifact_alias"] == "input_1"
        return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": "سند خوانده شد.",
                              "source_refs": [data["source_ref"]]})

    engine, client = setup(tmp_path, model)
    artifact = _upload(client, "source.md", raw)
    job = start(client, "متن این فایل را بخوان.", upload_refs=[artifact], search_allowed=False)
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert report["usage"]["fresh_documents"] == report["usage"]["live_api_attempts"] == 0
    assert report["usage"]["tool_invocations"] == 1 and report["usage"]["offline_model_calls"] == 2
    first = _read(engine, job, artifact_ref=artifact, offset=3, limit=5)["data"]
    next_page = _read(engine, job, source_ref=first["source_ref"], offset=first["next_offset"])["data"]
    assert first["document_sha256"] == sha256(text.encode()).hexdigest()
    assert first["passage_sha256"] == sha256(text[3:8].encode()).hexdigest()
    assert next_page["text"] == text[8:] and next_page["next_offset"] is None
    assert next_page["parent_source_ref"] == first["source_ref"]
    assert _read(engine, job, artifact_ref="input_1", offset=3, limit=5)["data"] == first
    eof = _read(engine, job, source_ref=next_page["source_ref"], offset=len(text))["data"]
    assert eof["source_ref"] is None and eof["text"] == "" and eof["next_offset"] is None
    assert _read(engine, job, artifact_ref=artifact, offset=len(text) + 1)["error"]["code"] == "SOURCE_RANGE_INVALID"
    with engine.repo.connect() as conn:
        assert len(db.refs(conn, job, "source")) == 2
        assert len(db.refs(conn, job, "source_document")) == 1
        document = db.refs(conn, job, "source_document")[0]
    other = start(client, "کار دیگر")
    assert _read(engine, other, source_ref=first["source_ref"])["error"]["code"] == "INVALID_REFERENCE"
    assert _read(engine, other, artifact_ref=artifact)["error"]["code"] == "INVALID_REFERENCE"
    assert _read(engine, job, source_ref=first["source_ref"], artifact_ref=artifact)["error"]["code"] == "INVALID_TOOL_ARGUMENTS"
    snapshot = db.file_path(engine.repo, document["storage_name"])
    snapshot.write_bytes(b"changed")
    assert _read(engine, job, artifact_ref=artifact)["error"]["code"] == "SOURCE_SNAPSHOT_CHANGED"
    snapshot.unlink()
    assert _read(engine, job, artifact_ref=artifact)["error"]["code"] == "SOURCE_SNAPSHOT_MISSING"
    assert len(seen) == 2


def test_read_source_pdf_text_ocr_empty_and_truncated_upload(tmp_path):
    engine, client = setup(tmp_path, lambda _: pytest.fail("unexpected model call"))
    refs = [_upload(client, name, body) for name, body in [
        ("source.pdf", _pdf("Test source")),
        ("blank.pdf", _pdf()),
        ("blank.txt", b" \n\n"),
        ("long.txt", ("ی" * (MAX_DOCUMENT_CHARACTERS + 1)).encode()),
    ]]
    job = start(client, "متن این فایل‌ها را بخوان.", upload_refs=refs)
    data = _read(engine, job, artifact_ref="input_1")["data"]
    assert data["text"].strip() == "Test source"
    assert data["original_artifact_ref"] == refs[0] and data["raw_artifact_sha256"]
    assert _read(engine, job, artifact_ref="input_2")["error"]["code"] == "OCR_REQUIRED"
    assert _read(engine, job, artifact_ref="input_3")["error"]["code"] == "SOURCE_TEXT_UNAVAILABLE"
    tail = _read(engine, job, artifact_ref="input_4", offset=MAX_DOCUMENT_CHARACTERS - 1)["data"]
    assert tail["text"] == "ی" and tail["next_offset"] is None and tail["document_truncated"] is True


def test_read_library_keeps_exact_stored_hash_and_checks_revocation(tmp_path):
    engine, client = setup(tmp_path, lambda _: pytest.fail("unexpected model call"))
    fixture = load_a2()
    evidence = fixture.prepare_a2_sources(engine.library, engine.search_settings)
    source_id = evidence["source_ids"][0]
    job = start(client, "منبع روش را بخوان.", source_ids=[source_id], allow_stale_sources=True, web_allowed=False)
    lookup = {"tool": "search_sources", "id": db.new_id(), "arguments": '{"query":"OriginalDE","mode":"local"}', "timeout": 10}
    matches = engine.executor.run(engine.get(job), lookup, lambda: False, lambda: pytest.fail("unexpected fetch"))
    match = matches["data"]["passages"][0]
    canonical = (fixture.PUBLIC_DOCS / evidence["snapshots"][0]["text_file"]).read_bytes()
    ref = match["source_ref"]
    snapshot = engine.search_settings.get_sources()
    replaced, previous = engine.library.previous_document(source_id, match["document_url"])
    updated = "نسخهٔ تازهٔ منبع"
    updated_sha256 = sha256(updated.encode()).hexdigest()
    current, = engine.library.publish_documents([
        LibraryEntry(replaced.model_copy(update={"text_sha256": updated_sha256,
                                                "bytes_sha256": updated_sha256}),
                     updated, title="نسخهٔ تازه", observed_at=datetime.now(UTC).isoformat())
    ], snapshot, origin="dynamic_source_read_regression")
    assert current["version_id"] != previous["version_id"]
    page = _read(engine, job, source_ref=ref, offset=3, limit=10)["data"]
    assert page["text"] == canonical.decode()[3:13]
    assert page["document_sha256"] == sha256(canonical).hexdigest() == match["document_sha256"]
    assert page["version_id"] == match["version_id"] and page["stale"]
    assert page["source_kind"] == "library_document" and page["parent_source_ref"] == ref
    cache = engine.library._artifact(match["document_sha256"], ".txt")
    cache.write_bytes(b"changed")
    assert _read(engine, job, source_ref=ref)["error"]["code"] == "SOURCE_SNAPSHOT_CHANGED"
    cache.unlink()
    assert _read(engine, job, source_ref=ref)["error"]["code"] == "SOURCE_SNAPSHOT_MISSING"
    cache.write_bytes(canonical)
    current = engine.search_settings.get_sources()
    engine.search_settings.update_sources(SourcesUpdate(expected_revision=current.revision, sources=[
        row.model_copy(update={"enabled": False}) if row.source_id == source_id else row
        for row in current.sources
    ]))
    assert _read(engine, job, source_ref=ref)["error"]["code"] == "SOURCE_PERMISSION_REVOKED"
    with engine.repo.connect() as conn:
        history = db.get_ref(conn, job, page["source_ref"], {"source"})
    assert history["text"] == page["text"]
