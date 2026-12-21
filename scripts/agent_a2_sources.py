"""Load the two previously captured official MEALPY documents for A2.

The caller supplies the campaign's independent datastore. No network or model
call occurs, and the original fetch and validation dates remain unchanged.
"""

from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import urlsplit

from p_mc_optimizer.research.contracts import SourceDocument, SourceRule
from p_mc_optimizer.research.library_retrieval import target_sections
from p_mc_optimizer.research.library_store import LibraryEntry
from p_mc_optimizer.research.settings import SourcesUpdate

PUBLIC_DOCS = (Path(__file__).resolve().parents[1] / "artifacts" / "university-delivery"
               / "20261114T120916Z-university" / "public-documents")
TARGETS = (
    ("a2_mealpy_de", "mealpy.evolutionary_based.txt", "mealpy.evolutionary_based.DE.OriginalDE"),
    ("a2_mealpy_pso", "mealpy.swarm_based.txt", "mealpy.swarm_based.PSO.OriginalPSO"),
)


def prepare_a2_sources(library, settings, documents_dir=None):
    directory = Path(documents_dir) if documents_dir is not None else PUBLIC_DOCS
    manifest_bytes = (directory / "snapshot_manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    records = {row["text_file"]: row for row in manifest["documents"]}
    source_rules, entries, proofs = [], [], []
    for source_id, filename, section in TARGETS:
        raw = (directory / filename).read_bytes()
        record = records[filename]
        if sha256(raw).hexdigest() != record["text_sha256"]:
            raise ValueError(f"Public snapshot hash mismatch: {filename}")
        text = raw.decode("utf-8")
        witness = next(iter(target_sections(text, section)), None)
        if not witness or not text[witness["start"]:witness["end"]].partition("\n\n")[2].strip():
            raise ValueError(f"Official class section missing: {section}")
        url = urlsplit(record["canonical_url"])
        source_rules.append(SourceRule(
            source_id=source_id, label=section.rsplit(".", 1)[-1] + " — official MEALPY docs",
            hostname=url.hostname, path_prefixes=(url.path,), source_kind="official_docs", enabled=True,
        ))
        document = SourceDocument.model_validate({
            **{field: record[field] for field in SourceDocument.model_fields if field in record},
            "source_id": source_id,
        })
        proof = {
            "source_id": source_id, "url": record["final_url"], "title": record["title"],
            "class_section": section, "fetched_at": record["fetched_at"], "validated_at": record["validated_at"],
            "document_version": record.get("observed_title_documentation_version"),
            "text_sha256": sha256(raw).hexdigest(), "original_observation_id": record["observation_id"],
            "original_bytes_sha256": record["bytes_sha256"],
            "original_manifest_sha256": sha256(manifest_bytes).hexdigest(),
            "text_file": filename, "raw_bytes_in_fixture": False,
            "section_start": witness["start"], "section_end": witness["end"],
            "section_sha256": sha256(text[witness["start"]:witness["end"]].encode()).hexdigest(),
        }
        entries.append(LibraryEntry(document, text, title=record["title"], language=record["language"],
                                    discovery={"kind": "frozen_public_snapshot", **proof},
                                    observed_at=record["validated_at"]))
        proofs.append(proof)
    snapshot = settings.get_sources()
    existing = {rule.source_id: rule for rule in snapshot.sources}
    for rule in source_rules:
        if rule.source_id in existing and existing[rule.source_id] != rule:
            raise ValueError("A2 source ID already assigned to a different source")
    additions = [rule for rule in source_rules if rule.source_id not in existing]
    if additions:
        snapshot = settings.update_sources(SourcesUpdate(
            expected_revision=snapshot.revision, sources=(*snapshot.sources, *additions),
        ))
    published = library.publish_documents(entries, snapshot, origin="agent_a2_fixture")
    return {
        "source_ids": [rule.source_id for rule in source_rules], "source_policy_id": str(snapshot.revision),
        "snapshots": [proof | {"agent_observation_id": row["observation_id"], "version_id": row["version_id"]}
                      for proof, row in zip(proofs, published)],
        "network_requests": 0, "llm_calls": 0, "explicit_stale_policy_required": True,
    }
