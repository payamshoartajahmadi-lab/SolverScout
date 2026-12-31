"""Versioned, descriptive claims. Nothing from a document is imported or executed."""
from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
import re

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from p_mc_optimizer.catalog import adapter
from p_mc_optimizer.catalog.configuration import digest

SCHEMA = "method_evidence.v1"
EXTRACTOR = "class_section.v1"
_HEADING = re.compile(r"^## (?P<name>[A-Za-z_][A-Za-z0-9_.:]{0,255})[ \t]*$", re.M)
_FIELD = re.compile(r"^(Library|Version|Aliases|Application|Variables|Constraints):[ \t]*([^\r\n]{1,256})$", re.M | re.I)
_PATH = re.compile(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*){2,}", re.ASCII)


def installed_classes():
    """Only use local adapter identities. A source may never specify an import target."""
    return {f"{r.module}.{r.class_name}": (r.implementation_id, r.library_version)
            for r in adapter.discover()}


def match_class(path, library, version, inventory):
    hit = inventory.get(path)
    installed = hit[1] if hit else None
    if not _PATH.fullmatch(path):
        reason = "CLASS_PATH_REQUIRED"
    elif not library or library != path.split(".", 1)[0] or library != "mealpy":
        reason = "LIBRARY_MISMATCH"
    elif not hit:
        reason = "CLASS_NOT_INSTALLED"
    elif version is None or version == "":
        reason = "VERSION_UNKNOWN"
    elif not isinstance(version, str):
        reason = "VERSION_INVALID"
    else:
        try:
            spec = version if version.startswith((">", "<", "=", "!", "~")) else "==" + str(Version(version))
            reason = None if Version(installed) in SpecifierSet(spec) else "VERSION_MISMATCH"
        except (InvalidVersion, InvalidSpecifier):
            reason = "VERSION_INVALID"
    return {"installed_version": installed, "implementation_id": hit[0] if not reason else None,
            "matched": reason is None, "reason": reason or "EXACT_CLASS_AND_VERSION"}


def sections(text):
    headings = list(_HEADING.finditer(text))
    for i, heading in enumerate(headings):
        end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
        yield heading.start(), end, heading["name"]


def extract(document, text, permissions, inventory, *, span=None):
    """Offsets are Python character offsets in the canonical stored text, never raw HTML."""
    if not permissions.get("store"):
        raise ValueError("SOURCE_PERMISSION_REVOKED")
    if sha256(text.encode()).hexdigest() != document["text_sha256"]:
        raise ValueError("SOURCE_SNAPSHOT_CHANGED")
    if not all(document.get(k) for k in ("source_id", "document_id", "observation_id", "version_id")):
        return []
    result = []
    for start, end, heading in sections(text):
        # A partial model read may identify a section but may not claim unseen fields.
        if span is not None:
            if not span[0] <= start < span[1]:
                continue
            end = min(end, span[1])
            if end < start + len(heading) + 3:
                continue
        chunk = text[start:end]
        # Never turn a truncated version string into a shorter compatible one.
        whole_lines = chunk
        if end < len(text) and text[end] != "\n" and not chunk.endswith("\n"):
            whole_lines = chunk.rpartition("\n")[0]
        fields = defaultdict(set)
        for key, value in _FIELD.findall(whole_lines):
            if value.strip():
                fields[key.lower()].add(value.strip())

        def one(key, default=None):
            options = fields[key]
            if not options:
                return default
            return next(iter(options)) if len(options) == 1 else None

        path = heading.replace(":", ".")
        library = one("library", path.partition(".")[0] if "." in path else None)
        version = one("version", document.get("document_version"))
        claim = {"class_path": path, "name": path.rsplit(".", 1)[-1],
                 "aliases": sorted({x.strip() for value in fields["aliases"] for x in value.split(",") if x.strip()}),
                 "library": library, "version_range": version, "application": one("application"),
                 "variables": one("variables"), "constraints": one("constraints")}
        unknown = {k: "NOT_DECLARED" for k, v in claim.items() if not v}
        conflicts = {k: sorted(v) for k, v in fields.items() if len(v) > 1 and k != "aliases"}
        if conflicts:
            unknown.update({("version_range" if k == "version" else k): "CONFLICTING_VALUES" for k in conflicts})
        location = {"source_id": document["source_id"], "document_id": document["document_id"],
                    "version_id": document["version_id"], "section": heading, "start": start, "end": end,
                    "document_sha256": document["text_sha256"], "passage_sha256": sha256(chunk.encode()).hexdigest()}
        provenance = {k: document.get(k) for k in (
            "observation_id", "final_url", "fetched_at", "validated_at", "parser_version", "source_revision")}
        unknown.update({k: "MISSING_METADATA" for k, v in provenance.items() if v is None})
        # Multiple reads can end at different offsets in the same section.
        # The version, section anchor and parsed assertion identify the claim.
        anchor = {k: v for k, v in location.items() if k not in ("end", "passage_sha256")}
        result.append({
            "schema_version": SCHEMA, "extractor": EXTRACTOR,
            "evidence_id": digest([SCHEMA, EXTRACTOR, anchor, claim, conflicts]), **location, **provenance,
            "document_truncated": bool(document.get("truncated")), "permissions": dict(permissions),
            "stale": bool(document.get("stale")),
            "claim": claim, "unknown": unknown, "conflicting_values": conflicts,
            "match": match_class(path, library, version, inventory),
        })
    return result


def consolidate(rows):
    """Deduplicate by location, keeping both sides of disagreements without scoring them."""
    unique = {}
    groups = defaultdict(list)
    for row in rows:
        key = row["evidence_id"]
        if key not in unique:
            unique[key] = dict(row, conflicts=[])
            groups[row["claim"]["class_path"]].append(unique[key])
    for group in groups.values():
        for row in group:
            row["conflicts"] = sorted(other["evidence_id"] for other in group if other is not row and any(
                row["claim"].get(k) and other["claim"].get(k) and row["claim"][k] != other["claim"][k]
                for k in ("variables", "constraints")))
    return list(unique.values())


def public_claim(row):
    """Return only structured attribution if quotation rights are unavailable."""
    if row["permissions"].get("redistribute"):
        return row
    claim = {k: row["claim"].get(k) for k in ("class_path", "name")}
    if row["match"]["matched"]:
        claim.update(library="mealpy", version_range=row["claim"].get("version_range"))
    return {**row, "claim": claim, "conflicting_values": sorted(row["conflicting_values"]),
            "content_withheld": "REDISTRIBUTION_NOT_ALLOWED"}
