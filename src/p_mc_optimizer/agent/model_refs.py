"""Short job-local names on the model wire. Stored records and public refs stay canonical."""
from collections import Counter
import json

from p_mc_optimizer.domain.models import strict_json_loads

from . import storage as db

_PREFIX = {"problem": "problem", "run": "run", "candidate": "candidate",
           "verification": "verification", "configuration_profile": "profile"}
_FIELDS = {
    "register_problem": ("supersedes_ref",),
    "list_capabilities": ("problem_ref",),
    "profile_problem": ("problem_ref",),
    "run_solver": ("problem_ref", "profile_ref"),
    "run_python": ("problem_ref",),
    "verify_solution": ("problem_ref", "target_ref"),
}


def aliases(records):
    """Use the same append-only, job-scoped ordering as file_refs, independently per kind."""
    counts = Counter()
    names = {}
    for record in records:
        prefix = _PREFIX.get(record["kind"])
        if prefix:
            counts[prefix] += 1
            names[f"{prefix}_{counts[prefix]}"] = record["ref"]
    return names


def for_job(conn, identity):
    return aliases(conn.execute("SELECT kind,ref FROM agent_refs WHERE job=? ORDER BY rowid", (identity,)))


def _fields(tool, args):
    for key in _FIELDS.get(tool, ()):
        if isinstance(args.get(key), str):
            yield args, key
    stage = args.get("adaptive_stage")
    if tool == "run_solver" and isinstance(stage, dict) and isinstance(stage.get("source_candidate_ref"), str):
        yield stage, "source_candidate_ref"


def _load(raw):
    try:
        args = strict_json_loads(raw, limit=2 * 1024 * 1024)
    except ValueError:
        return {}  # Leave malformed arguments untouched for normal tool rejection.
    return args if isinstance(args, dict) else {}


def bind_calls(calls, names):
    """Freeze only aliases available before this batch, including across review/resume."""
    bindings = {}
    for call in calls:
        fn = call["function"]
        if fn["name"] in _FIELDS:
            for obj, key in _fields(fn["name"], _load(fn["arguments"])):
                name = obj[key]
                if name in names:
                    bindings[name] = names[name]
    return bindings


def expand_arguments(tool, raw, bindings):
    """Never search/replace prose, expressions, code, file aliases, card IDs or hashes."""
    if not bindings or tool not in _FIELDS:
        return raw
    args = _load(raw)
    changed = False
    for obj, key in _fields(tool, args):
        if obj[key] in bindings:
            obj[key] = bindings[obj[key]]
            changed = True
    return db.dump(args) if changed else raw


def expand_final(final, names):
    # Keep all ownership, type, revision and verification checks in check_final.
    changes = {}
    if final.problem_ref in names:
        changes["problem_ref"] = names[final.problem_ref]
    for field in ("result_refs", "verification_refs"):
        values = getattr(final, field)
        if any(ref in names for ref in values):
            changes[field] = [names.get(ref, ref) for ref in values]
    return final.model_copy(update=changes) if changes else final


def _annotate(data, by_ref):
    for field in ("problem", "run", "verification", "profile", "target", "candidate"):
        ref = data.get(field + "_ref")
        if isinstance(ref, str) and ref in by_ref:
            data[field + "_alias"] = by_ref[ref]
    candidates = data.get("candidate_refs")
    if candidates and all(ref in by_ref for ref in candidates):
        data["candidate_aliases"] = [by_ref[ref] for ref in candidates]


def project(history, state, names, tool_limit):
    """Annotate just the outgoing copies. Do not change persisted results or approval snapshots."""
    if not names:
        return
    by_ref = {ref: name for name, ref in names.items()}
    for row in state["refs"]:
        if row["ref"] in by_ref:
            row["alias"] = by_ref[row["ref"]]
    latest = state["latest_problem"]
    if latest and latest["ref"] in by_ref:
        latest["alias"] = by_ref[latest["ref"]]
    active = state.get("active_problem_ref")
    if active in by_ref:
        state["active_problem_alias"] = by_ref[active]
    if state.get("configuration_profile"):
        _annotate(state["configuration_profile"], by_ref)
    card = state.get("reviewed_method_card")
    if card:
        _annotate(card, by_ref)
    for msg in history:
        if msg["role"] != "tool":
            continue
        result = json.loads(msg["content"])
        data = result.get("data")
        # A paired reply is one exact, replayable envelope. Its run names are in state.refs.
        if result.get("tool") not in _FIELDS or (data and data.get("schema_version") == "agent.comparison/1"):
            continue
        if data:
            _annotate(data, by_ref)
            if result["tool"] == "register_problem" and data.get("reviewed_method_card"):
                _annotate(data["reviewed_method_card"], by_ref)
        error = result.get("error")
        if error and error["code"] in {"INVALID_REFERENCE", "INVALID_CARD_REFERENCE", "MODEL_REVISION_CONFLICT"}:
            details = error.setdefault("details", {})
            if active in by_ref:
                details["active_problem_alias"] = by_ref[active]
            if error["code"] == "INVALID_CARD_REFERENCE" and card:
                details.update(reviewed_method_card=card, repair_hint=(
                    "اگر همین روش را می‌خواهی، card_ref تازه را از reviewed_method_card بردار "
                    "و با active_problem_alias در run_solver بفرست."))
            if result["tool"] == "list_capabilities" and error["code"] == "INVALID_REFERENCE":
                details.update(field_path="problem_ref", repair_hint=(
                    "نام کوتاه نسخهٔ فعال را از active_problem_alias کپی کن." if active in by_ref else
                    "هنوز نسخهٔ فعالی ثبت نشده است. ابتدا مسئله را ثبت کن."))
        rendered = db.dump(result)
        if len(rendered) <= tool_limit:
            msg["content"] = rendered


def compact_state(state):
    """For a tight context keep every record and link, omitting duplicated UUIDs."""
    records = state.get("refs", [])
    by_ref = {r["ref"]: r["alias"] for r in records if "alias" in r and "ref" in r}
    if not by_ref:
        return state
    compact = []
    for record in records:
        row = record.copy()
        if row.get("ref") in by_ref:
            del row["ref"]
        if row.get("problem_ref") in by_ref:
            row["problem_ref"] = by_ref[row["problem_ref"]]
        if row.get("candidate_refs"):
            row["candidate_refs"] = [by_ref.get(ref, ref) for ref in row["candidate_refs"]]
        compact.append(row)
    return {**state, "refs": compact}
