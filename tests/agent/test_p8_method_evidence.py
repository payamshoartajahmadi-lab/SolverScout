"""P8 authorized source -> method evidence -> exact synthetic dispatch -> immutable report."""
from hashlib import sha256
from pathlib import Path

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.research.method_evidence import consolidate, extract, match_class

from test_engine import checked, reply, result_of, setup, start, tool
from test_p1_config_identity import DE, _catalog, _capture_numeric, _solve_args

PATH = "mealpy.evolutionary_based.DE.OriginalDE"
LOCAL = {PATH: (DE, "3.0.3")}


def fixture_module(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    import test_p8_library
    return test_p8_library


@pytest.mark.parametrize("path,library,spec,expected", [
    ("OriginalDE", "mealpy", "3.0.3", "CLASS_PATH_REQUIRED"),
    (PATH, "scipy", "3.0.3", "LIBRARY_MISMATCH"),
    (PATH, "mealpy", None, "VERSION_UNKNOWN"),
    (PATH, "mealpy", "4.0", "VERSION_MISMATCH"),
    (PATH, "mealpy", "latest", "VERSION_INVALID"),
    ("mealpy.future.OriginalDE", "mealpy", "3.0.3", "CLASS_NOT_INSTALLED"),
    (PATH, "mealpy", ">=3.0.2,<4", "EXACT_CLASS_AND_VERSION"),
])
def test_p8_07_never_infer_by_short_name_or_unknown_version(path, library, spec, expected):
    inv = LOCAL | {"mealpy.second.OriginalDE": ("mealpy:second:OriginalDE", "3.0.3")}
    row = match_class(path, library, spec, inv)
    assert row["reason"] == expected
    assert row["implementation_id"] == (DE if expected == "EXACT_CLASS_AND_VERSION" else None)


def test_p8_04_10_repeated_and_conflicting_evidence(monkeypatch):
    source = fixture_module(monkeypatch)

    def rows(text):
        text = "سلام 🧪\n" + text
        h = sha256(text.encode()).hexdigest()
        doc = {"text_sha256": h, "version_id": h, "document_id": "doc", "observation_id": "obs", "source_id": "docs"}
        return extract(doc, text, source.GRANTS, LOCAL)

    first, = rows(source.TEXT)
    other, = rows(source.TEXT.replace("continuous", "integer"))
    assert first["start"] == len("سلام 🧪\n")
    assert first["passage_sha256"] == sha256(source.TEXT.encode()).hexdigest()
    assert first["evidence_id"] != other["evidence_id"]
    result = consolidate([first, other, dict(first, observation_id="new")])
    assert len(result) == 2 and result[0]["conflicts"] == [other["evidence_id"]]
    assert result[1]["conflicts"] == [first["evidence_id"]]
    assert all("score" not in row and "winner" not in row for row in result)
    inconsistent, = rows(source.TEXT + "\nVersion: 4.0")
    assert not inconsistent["match"]["matched"] and inconsistent["conflicting_values"]["version"]


def simulate(tmp_path, monkeypatch, *, publish=True):
    """Use only the in-memory provider, transport and numerical doubles, never the numerical campaign."""
    src = fixture_module(monkeypatch)
    calls, payload = [], {}
    captured = _capture_numeric(monkeypatch)

    def model(body):
        calls.append(True)
        if len(calls) == 1:
            return reply(calls=[tool("docs", "search_sources", {"query": "OriginalDE", "mode": "local"})])
        if len(calls) == 2:
            passage = result_of(body, "docs")["data"]["passages"][0]
            assert src.TEXT in passage["text"]
            payload["source"] = passage["source_ref"]
            return reply(calls=[tool("calc", "run_solver", _solve_args(config_id=payload["config"]))])
        run = result_of(body, "calc")["data"]
        if len(calls) == 3:
            return reply(calls=[tool("verify", "verify_solution", {"target_ref": run["run_ref"],
                                                                     "problem_ref": run["problem_ref"]})])
        verification = result_of(body, "verify")["data"]
        return reply(content={"kind": "final", "answer_type": "computed_result",
                              "answer_markdown": "نمایش آزمایشی با مدل و محاسبهٔ شبیه‌سازی‌شده. "
                                                 "این نمونه شاهد صلاحیت عددی نیست." if publish else src.TEXT,
                              "problem_ref": run["problem_ref"], "result_refs": [run["run_ref"]],
                              "verification_refs": [verification["verification_ref"]], "source_refs": [payload["source"]]})

    engine, client = setup(tmp_path, model)
    store = engine.library
    grants = src.GRANTS | {"redistribute": publish}
    src._revision(store, src._rule(permissions=grants))
    store.configure("docs", src.LibrarySourceUpdate(expected_revision=0, seed_urls=[src.DOC]))
    transport = src.Transport({src.DOC: src._response()})
    assert src._sync(store, transport)["status"] == "completed"
    _, _, payload["config"] = _catalog(engine)
    listing = checked(client.get("/agent/method-evidence"))
    assert len(listing["items"]) == 1
    assert len([r for r in listing["items"][0]["configurations"] if r["eligible"]]) == 2
    job = start(client, "شاهد روش را بخوان و تنظیم منتخب را روی نمونهٔ مصنوعی بررسی کن.",
                source_ids=["docs"], web_allowed=False)
    assert engine.run_one()
    url = f"/agent/jobs/{job}/report"
    report = checked(client.get(url))
    assert len(captured) == 1 and len(calls) == 4, report["termination_reason"]
    assert report["usage"]["live_api_attempts"] == report["usage"]["fresh_documents"] == 0
    return engine, client, url, report, transport, calls


def test_p8_bound_report_and_exact_historical_replay(tmp_path, monkeypatch):
    src = fixture_module(monkeypatch)
    engine, client, url, report, transport, calls = simulate(tmp_path, monkeypatch)
    trace = report["facts"]["method_evidence"]
    claim, = trace["claims"]
    assert claim["match"]["implementation_id"] == DE
    assert claim["passage_sha256"] == sha256(src.TEXT.encode()).hexdigest()
    run, = [r for r in report["facts"]["records"] if r["kind"] == "run"]
    decision, = [d for d in trace["decisions"] if d["run_ref"]]
    assert decision["run_ref"] == run["ref"] and decision["config_id"] == run["config_id"]
    assert decision["catalog_hash"] == run["catalog_hash"] and decision["qualification_sha256"]
    assert decision["evidence_ids"] == [claim["evidence_id"]]
    html = client.get(url + "?format=html").text
    assert "شواهد روش‌ها" in html and run["ref"] in html and claim["version_id"] in html
    transport.pages[src.DOC] = src._response(src.TEXT + "\nChanged")
    assert src._sync(engine.library, transport)["status"] == "completed"
    assert checked(client.get(url)) == report
    path = engine.library._artifact(claim["document_sha256"], ".txt")
    old = path.read_bytes()
    path.write_bytes(b"damaged")
    assert "SOURCE_SNAPSHOT_CHANGED" in checked(client.get(url), 409)["error_code"]
    path.write_bytes(old)
    src._revision(engine.library, src._rule(permissions=src.GRANTS | {"store": False}))
    assert "SOURCE_PERMISSION_REVOKED" in checked(client.get(url), 409)["error_code"]
    assert len(calls) == 4


def test_p8_03_export_never_republishes_unlicensed_content(tmp_path, monkeypatch):
    engine, client, url, report, _, calls = simulate(tmp_path, monkeypatch, publish=False)
    assert report["facts"]["method_evidence"]["claims"][0]["content_withheld"]
    with engine.repo.connect() as conn:
        original = db.get_job(conn, report["job_id"])["report"]
        assert "continuous optimization" in original["answer_markdown"]
    for fmt in ("json", "markdown", "html"):
        result = client.get(url + "?format=" + fmt)
        assert result.status_code == 200 and "continuous optimization" not in result.text
    assert len(calls) == 4
def test_public_rights_revoked_after_completion_and_assistant_barrier(tmp_path, monkeypatch):
    src = fixture_module(monkeypatch)
    engine, client, url, original, _, calls = simulate(tmp_path, monkeypatch)
    src._revision(engine.library, src._rule(permissions=src.GRANTS | {"redistribute": False, "send_to_model": False}))
    report = checked(client.get(url))
    assert "continuous optimization" not in db.dump(report)
    private = checked(client.get(url.replace("/report", "/local-explanation")))
    assert private["answer_markdown"] == original["answer_markdown"]
    response = client.post("/agent/assistant", json={"job_id": original["job_id"], "request_id": db.new_id(),
                                                     "message": "شاهد این تصمیم چیست؟"})
    assert checked(response, 409)["error_code"] == "SOURCE_PERMISSION_REVOKED"
    assert len(calls) == 4 and engine.get(original["job_id"])["report"]["answer_markdown"] == original["answer_markdown"]


def test_p8_09_explicit_pending_formulation_preview_does_not_dispatch(tmp_path):
    calls = []

    def fixture(_):
        calls.append(True)
        return reply(calls=[tool("compute", "run_solver", _solve_args())])

    engine, client = setup(tmp_path, fixture)
    store, first, second = _catalog(engine)
    job = start(client, "مدل را برای تأیید نشان بده.", review_formulation=True)
    assert engine.run_one()
    original = checked(client.get(f"/agent/jobs/{job}"))
    pending = original["review"]["pending"]
    url = f"/agent/jobs/{job}/method-options/{pending['review_id']}"
    options = checked(client.post(url))
    assert {r["config_id"] for r in options["eligible"] if r["solver_id"] == DE} == {first, second}
    store.set_configuration_availability(second, expected_disabled=False, disabled=True)
    new = checked(client.post(url))
    assert {r["config_id"] for r in new["eligible"] if r["solver_id"] == DE} == {first}
    assert checked(client.get(f"/agent/jobs/{job}"))["usage"]["tool_invocations"] == 0
    assert len(calls) == 1 and client.post(url + "bad").status_code == 409


def test_incomplete_class_version_cannot_qualify():
    text = "## " + PATH + "\n\nVersion: 3.0.30\n"
    doc = dict(text_sha256=sha256(text.encode()).hexdigest(), version_id="v", observation_id="o",
               source_id="docs", document_id="doc")
    row, = extract(doc, text, {"store": True}, LOCAL, span=(0, len(text)-2))
    assert not row["match"]["matched"] and row["match"]["reason"] == "VERSION_UNKNOWN"


def test_public_projection_of_v21_downloads_preserves_history(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from p_mc_optimizer.research.publication import public_download

    src = fixture_module(monkeypatch)
    store, original = src._setup(tmp_path)
    restricted = src._revision(store, src._rule(permissions=src.GRANTS | {"redistribute": False}))
    report = {"schema_version": "2.1", "objective_raw": 42, "research_snapshot": {
        "source_snapshot": original.model_dump(mode="json")}, "research": {
            "evidence": [{"source_id": "docs", "text": "PRIVATE_CLAIM", "version_id": "keep-this-id"}]},
            "explanation": {"summary_fa": "PRIVATE_CLAIM"}, "future_notes": "PRIVATE_CLAIM"}
    signature = db.digest(report)
    repo = SimpleNamespace(get_report=lambda job: {"report": report})
    for kind in ("research_json", "report_html", "report_json"):
        metadata = {"kind": kind, "job_id": "local"}
        assert public_download(repo, metadata, original) is None
        result = public_download(repo, metadata, restricted)
        assert b"PRIVATE_CLAIM" not in result and b"keep-this-id" in result
        if kind != "research_json":
            assert b"42" in result
    assert db.digest(report) == signature


def test_p8_04_overlapping_reads_of_same_assertion_do_not_create_independent_sources(monkeypatch):
    src = fixture_module(monkeypatch)
    text = src.TEXT + "\nAdditional context\n"
    doc = dict(text_sha256=sha256(text.encode()).hexdigest(), version_id="v", observation_id="o",
               source_id="docs", document_id="doc")
    rows = [extract(doc, text, src.GRANTS, LOCAL, span=(0, end))[0] for end in (len(src.TEXT), len(text))]
    assert rows[0]["passage_sha256"] != rows[1]["passage_sha256"]
    assert len(consolidate(rows)) == 1
    assert match_class(PATH, "mealpy", 3, LOCAL)["reason"] == "VERSION_INVALID"


@pytest.mark.parametrize("damage", ["claims", "passage", "missing", "observation"])
def test_p8_11_edited_history_or_missing_source_does_not_authorize_export(tmp_path, monkeypatch, damage):
    engine, client, url, report, _, calls = simulate(tmp_path, monkeypatch)
    identity = report["job_id"]
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        facts = job["report"]["facts"]
        if damage == "claims":
            facts["method_evidence"]["claims"][0]["passage_sha256"] = "0" * 64
        elif damage == "passage":
            next(r for r in facts["records"] if r["kind"] == "source")["text"] = "changed"
        elif damage == "missing":
            conn.execute("DELETE FROM agent_refs WHERE job=? AND kind='source'", (identity,))
        else:
            conn.execute("UPDATE agent_refs SET payload=json_remove(payload,'$.observation_id') "
                         "WHERE job=? AND kind='source'", (identity,))
        db.update_job(conn, job)
    error = "SOURCE_SNAPSHOT_MISSING" if damage == "missing" else "SOURCE_SNAPSHOT_CHANGED"
    assert checked(client.get(url), 409)["error_code"] == error
    assert len(calls) == 4
