"""Durable job, message, dispatch and resource records for agent_v1."""
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.persistence.repository import utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_jobs (
 id TEXT PRIMARY KEY, status TEXT NOT NULL, document TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_messages (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL REFERENCES agent_jobs(id),
 id TEXT NOT NULL, payload TEXT NOT NULL, created TEXT NOT NULL, UNIQUE(job,id)
);
CREATE TABLE IF NOT EXISTS agent_model_calls (
 id TEXT PRIMARY KEY, job TEXT REFERENCES agent_jobs(id), purpose TEXT NOT NULL,
 status TEXT NOT NULL, request TEXT NOT NULL, response TEXT, metadata TEXT NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_invocations (
 id TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES agent_jobs(id),
 message_id TEXT NOT NULL, call_id TEXT NOT NULL, tool TEXT NOT NULL, arguments TEXT NOT NULL,
 status TEXT NOT NULL, reserved REAL NOT NULL, ordinal INTEGER, result TEXT, created TEXT NOT NULL,
 UNIQUE(job,message_id,call_id)
);
CREATE TABLE IF NOT EXISTS agent_unadmitted (
 job TEXT NOT NULL REFERENCES agent_jobs(id), message_id TEXT NOT NULL, call_id TEXT NOT NULL,
 result TEXT NOT NULL, PRIMARY KEY(job,message_id,call_id)
);
CREATE TABLE IF NOT EXISTS agent_refs (
 ref TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES agent_jobs(id), kind TEXT NOT NULL,
 digest TEXT NOT NULL, payload TEXT NOT NULL, created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_refs_job ON agent_refs(job,kind);
CREATE TABLE IF NOT EXISTS agent_uploads (
 ref TEXT PRIMARY KEY, job TEXT REFERENCES agent_jobs(id), owner TEXT NOT NULL, name TEXT NOT NULL,
 storage_name TEXT NOT NULL, media_type TEXT NOT NULL,
 digest TEXT NOT NULL, size INTEGER NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_events (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL REFERENCES agent_jobs(id),
 payload TEXT NOT NULL, created TEXT NOT NULL
);
"""


def new_id():
    return str(uuid4())


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()


def submitted_job(conn, key, request_hash):
    """Look up an exact retry using the existing database's submission registry."""
    row = conn.execute(
        "SELECT request_hash,resource_id FROM idempotency_records "
        "WHERE operation_scope='create_agent_job' AND idempotency_key=?", (key,),
    ).fetchone()
    if row is None:
        return None
    if row["request_hash"] != request_hash:
        raise ApiError(409, "IDEMPOTENCY_CONFLICT", "این شناسهٔ ارسال قبلاً با درخواست دیگری ثبت شده است.")
    return row["resource_id"]


def record_submission(conn, key, request_hash, identity):
    conn.execute(
        "INSERT INTO idempotency_records (operation_scope,idempotency_key,request_hash,resource_id,created_at) "
        "VALUES ('create_agent_job',?,?,?,?)", (key, request_hash, identity, utc_now()),
    )


def invalid_state(message="این کار در وضعیت مناسب نیست."):
    return ApiError(409, "AGENT_STATE_CONFLICT", message)


def get_job(conn, job):
    row = conn.execute("SELECT document FROM agent_jobs WHERE id=?", (job,)).fetchone()
    if row is None:
        raise ApiError(404, "AGENT_JOB_NOT_FOUND", "کار عامل پیدا نشد.")
    return json.loads(row[0])


def update_job(conn, job):
    conn.execute("UPDATE agent_jobs SET status=?,document=? WHERE id=?",
                 (job["status"], dump(job), job["job_id"]))


def event(conn, job, kind, **detail):
    conn.execute("INSERT INTO agent_events(job,payload,created) VALUES(?,?,?)",
                 (job, dump({"type": kind, **detail}), utc_now()))


def message(conn, job, identity, payload):
    conn.execute("INSERT INTO agent_messages(job,id,payload,created) VALUES(?,?,?,?)",
                 (job, identity, dump(payload), utc_now()))


def messages(conn, job):
    return [{"id": row["id"], "created_at": row["created"], **json.loads(row["payload"])}
            for row in conn.execute("SELECT * FROM agent_messages WHERE job=? ORDER BY seq", (job,))]


def refs(conn, job, kind=None):
    sql = "SELECT * FROM agent_refs WHERE job=?"
    params = (job,)
    if kind is not None:
        sql += " AND kind=?"
        params += (kind,)
    return [{"ref": row["ref"], "kind": row["kind"], "sha256": row["digest"], **json.loads(row["payload"])}
            for row in conn.execute(sql + " ORDER BY rowid", params)]


def get_ref(conn, job, identity, kinds):
    row = conn.execute("SELECT * FROM agent_refs WHERE ref=?", (identity,)).fetchone()
    if row is None or row["job"] != job or row["kind"] not in kinds:
        raise RefError("INVALID_REFERENCE", "ارجاع برای این کار و نوع داده معتبر نیست.")
    return {"ref": row["ref"], "kind": row["kind"], "sha256": row["digest"], **json.loads(row["payload"])}


def file_refs(conn, job, *, records=None):
    artifacts = refs(conn, job, "artifact") if records is None else (r for r in records if r["kind"] == "artifact")
    # Older jobs have no stored alias. Their artifact records are append-only and ordered by insertion.
    return [dict(artifact, alias=artifact.get("alias", f"input_{index}"))
            for index, artifact in enumerate(artifacts, 1)]


def file_metadata(artifact):
    return {"alias": artifact["alias"], "filename": artifact["name"], "artifact_ref": artifact["ref"],
            "snapshot_sha256": artifact["sha256"], "size_bytes": artifact["size"]}


def resolve_file(conn, job, token, field_path):
    artifacts = file_refs(conn, job)
    for artifact in artifacts:
        if token in (artifact["alias"], artifact["ref"]):
            return artifact
    raise RefError("INVALID_REFERENCE", "این alias یا شناسهٔ فایل به این کار تعلق ندارد.",
                   {"field_path": field_path, "received": token, "expected": "an alias or artifact_ref for this job",
                    "allowed_aliases": [artifact["alias"] for artifact in artifacts]})


class RefError(ValueError):
    def __init__(self, code, message_fa, details=None):
        super().__init__(message_fa)
        self.code = code
        self.message_fa = message_fa
        self.details = details or {}


def add_ref(conn, job, kind, payload, *, content_digest=None, identity=None):
    identity = identity or new_id()
    if kind == "artifact":
        count, = conn.execute("SELECT COUNT(*) FROM agent_refs WHERE job=? AND kind='artifact'", (job,)).fetchone()
        payload = dict(payload, alias=f"input_{count + 1}")
    conn.execute("INSERT INTO agent_refs VALUES(?,?,?,?,?,?)",
                 (identity, job, kind, content_digest or digest(payload), dump(payload), utc_now()))
    return identity


def save_bytes(repo, body, suffix):
    directory = repo.data_dir / "artifacts" / "agent-v1"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = new_id() + suffix
    with (directory / identity).open("xb") as stream:
        stream.write(body)
    return identity, hashlib.sha256(body).hexdigest()


def file_path(repo, name):
    if Path(name).name != name:
        raise RefError("INVALID_ARTIFACT", "نام فایل ذخیره‌شده معتبر نیست.")
    path = repo.data_dir / "artifacts" / "agent-v1" / name
    if path.is_symlink() or not path.is_file():
        raise RefError("INVALID_ARTIFACT", "فایل ذخیره‌شده در دسترس نیست.")
    return path
