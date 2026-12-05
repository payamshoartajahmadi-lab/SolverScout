"""Read-only projections of the durable records belonging to one agent job."""
import json

from p_mc_optimizer.domain.models import strict_json_loads

from . import storage as db


_DETAIL_LIMIT = 12_000


def _arguments(value):
    raw = json.loads(value)["raw"]
    try:
        return strict_json_loads(raw, limit=2 * 1024 * 1024)
    except (ValueError, RecursionError):
        return raw


def _bounded_detail(value):
    if value is None:
        return None
    content = db.dump(value)
    if len(content) <= _DETAIL_LIMIT:
        return value
    return {"truncated": True, "preview": content[:_DETAIL_LIMIT], "full_size_bytes": len(content.encode())}


def _title(text):
    line = next((line.strip() for line in (text or "").splitlines() if line.strip()), "")
    return line if len(line) <= 100 else line[:100].rstrip() + "…"


def job_summaries(conn):
    rows = conn.execute(
        """SELECT j.id, j.status, j.document,
                  (SELECT json_extract(m.payload, '$.content') FROM agent_messages m
                   WHERE m.job=j.id ORDER BY m.seq LIMIT 1) AS submitted
           FROM agent_jobs j ORDER BY j.rowid DESC LIMIT 100"""
    )
    return [{"job_id": row["id"], "status": row["status"],
             "created_at": json.loads(row["document"])["created_at"],
             "title": _title(row["submitted"])} for row in rows]


def _formulation_origin(provenance, invocation):
    explicit = provenance.get("stage")
    if explicit in {"review_proposal", "post_python"}:
        return explicit
    if invocation is None:
        return "unknown"
    if invocation["tool"] == "run_python":
        args = _arguments(invocation["arguments"])
        if not isinstance(args, dict):
            return "unknown"
        # Older revisions did not label the stage. A Python call with no
        # supplied model can only register a revision after receiving its result.
        if not args.get("problem") and not args.get("problem_ref"):
            return "post_python"
    return "tool_input"


def workspace_snapshot(conn, job, *, active_problem_ref=None):
    identity = job["job_id"]
    first = conn.execute("SELECT payload,created FROM agent_messages WHERE job=? ORDER BY seq LIMIT 1",
                         (identity,)).fetchone()
    submitted = json.loads(first["payload"]) if first else {}
    text = submitted.get("content") if submitted.get("role") == "user" else None
    upload_refs = {row["ref"] for row in conn.execute(
        "SELECT ref FROM agent_uploads WHERE job=?", (identity,))}
    inputs = [db.file_metadata(row) for row in db.file_refs(conn, identity) if row["ref"] in upload_refs]
    formulations = []
    rows = conn.execute(
        """SELECT ref, digest, payload, created FROM agent_refs
           WHERE job=? AND kind='problem' ORDER BY rowid""", (identity,),
    ).fetchall()
    for row in rows:
        revision = json.loads(row["payload"])
        provenance = revision.get("provenance") or {}
        invocation = conn.execute("SELECT tool,arguments FROM agent_invocations WHERE job=? AND id=?",
                                  (identity, provenance.get("invocation_id"))).fetchone()
        formulations.append({**revision, "ref": row["ref"], "sha256": row["digest"],
                             "registered_at": row["created"],
                             "origin": _formulation_origin(provenance, invocation)})
    review = job.get("review") or {"pending": None, "approved": None, "history": []}
    pending = review.get("pending") or {}
    if active_problem_ref is None:
        active_problem_ref = pending.get("problem_ref") or (formulations[-1]["ref"] if formulations else None)
    return {"title": _title(text), "model": job["profile"]["model"],
            "submitted": {"text": text, "files": inputs, "time": first["created"] if first else None},
            "formulations": formulations, "active_problem_ref": active_problem_ref,
            "review_formulation": job.get("review_formulation", False), "review": review}


def event_rows(conn, identity, after_seq=0, limit=None, *, include_invocations=True, sanitize=None):
    query = """SELECT e.seq, e.created, e.payload, i.arguments, i.result
               FROM agent_events e
               LEFT JOIN agent_invocations i
                 ON i.id=json_extract(e.payload, '$.invocation_id') AND i.job=e.job
               WHERE e.job=? AND e.seq>? ORDER BY e.seq"""
    params = (identity, after_seq)
    if limit is not None:
        query += " LIMIT ?"
        params += (limit,)
    events = []
    for row in conn.execute(query, params):
        event = {"sequence": row["seq"], "time": row["created"], **json.loads(row["payload"])}
        result = json.loads(row["result"]) if event["type"] == "tool_finished" and row["result"] else None
        if result is not None:
            elapsed = result.get("usage", {}).get("elapsed_seconds")
            if isinstance(elapsed, (int, float)) and elapsed > 0:
                event["duration_seconds"] = elapsed
            if error := result.get("error"):
                event["code"] = error.get("code")
        if include_invocations and row["arguments"] is not None:
            detail = {"arguments": _arguments(row["arguments"]), "result": result}
            if sanitize is not None:
                detail = sanitize(detail)
            event["invocation"] = {key: _bounded_detail(value) for key, value in detail.items()}
        events.append(event)
    return events


def event_page(conn, identity, after_seq, limit, *, sanitize):
    events = event_rows(conn, identity, after_seq, limit + 1, sanitize=sanitize)
    page = events[:limit]
    return {"events": page, "has_more": len(events) > limit,
            "next_after_seq": page[-1]["sequence"] if page else after_seq}
