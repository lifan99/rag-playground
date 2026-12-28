"""Deterministic evidence IDs; validate persisted profiles at the candidate boundary."""
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
import json
import re

from ..config import COORDINATES, ChunkingSpec


@dataclass
class ParsedDocument:
    """Ordered retrieval projections and their matching source-native units."""
    pages: list[tuple[int, str]]
    text: str
    title: str | None
    author: str | None
    parser_spec: dict
    units: list[dict]


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(domain, value):
    return sha256(canonical_json([domain, value]).encode("utf-8")).hexdigest()


def text_sha256(text):
    return sha256(text.encode("utf-8")).hexdigest()


def make_parser_spec():
    return {"library": "pypdf", "version": version("pypdf"), "extract_text": "default_plain",
            "projection": "pdf-page/2", "page_text": "stripped_plain_or_empty_for_review_only", "document_text": "'\\n\\n'.join(pages).strip()"}


def parser_spec_id(spec):
    return "parser1:" + digest("parser/1", spec)


def make_revision(source_id, source_sha256, parser_spec, page_manifest):
    return "rev1:" + digest("revision/1", [source_id, source_sha256, parser_spec_id(parser_spec), page_manifest])


def make_span_id(revision_id, page_number, page_sha256, start, end):
    return "span1:" + digest("span/1", [revision_id, page_number, page_sha256, start, end, COORDINATES])


def make_chunking_id(spec):
    return "split1:" + digest("chunking/1", spec)


def make_chunk_uid(revision_id, chunking_id, span_id):
    return "chunk1:" + digest("chunk/1", [revision_id, chunking_id, span_id])


@dataclass(frozen=True)
class EvidenceProfile:
    status: str
    reason: str | None = None
    source_sha256: str | None = None
    parser_id: str | None = None
    revision_id: str | None = None
    page_hashes: tuple[str, ...] = ()
    chunking_id: str | None = None


def decode_profile(row) -> EvidenceProfile:
    """Decode once per document per query, from the candidate SELECT snapshot.

    Absence is legacy; malformed stored metadata is explicitly invalid. SQL
    exceptions belong to Store and are never converted into a missing profile.
    """
    if row["evidence_document_id"] is None:
        return EvidenceProfile("legacy_unrecorded")
    if row["identity_version"] != 1:
        return EvidenceProfile("invalid", "unsupported_identity_version")
    try:
        parser = json.loads(row["parser_spec_json"])
        manifest = json.loads(row["page_manifest_json"])
        chunking = json.loads(row["chunking_spec_json"]) if row["chunking_spec_json"] is not None else None
    except (ValueError, TypeError):
        return EvidenceProfile("invalid", "invalid_profile_json")
    valid_hash = lambda value: isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    # 先确认容器结构再读取页号和摘要；损坏清单明确标 invalid，不能降为 legacy。
    if not valid_hash(row["source_sha256"]):
        return EvidenceProfile("invalid", "invalid_profile_fields")
    if not isinstance(parser, dict):
        return EvidenceProfile("invalid", "invalid_profile_fields")
    valid_manifest = isinstance(manifest, list) and bool(manifest)
    if not valid_manifest:
        return EvidenceProfile("invalid", "invalid_profile_fields")
    for expected_page_number, item in enumerate(manifest, 1):
        valid_entry_shape = isinstance(item, list) and len(item) == 2
        if not valid_entry_shape:
            return EvidenceProfile("invalid", "invalid_profile_fields")
        valid_page_number = type(item[0]) is int and item[0] == expected_page_number
        if not valid_page_number or not valid_hash(item[1]):
            return EvidenceProfile("invalid", "invalid_profile_fields")
    try:
        revision = make_revision(row["document_id"], row["source_sha256"], parser, manifest)
    except (ValueError, TypeError):
        return EvidenceProfile("invalid", "invalid_profile_fields")
    if revision != row["revision_id"]:
        return EvidenceProfile("invalid", "revision_mismatch")
    if chunking is not None:
        try:
            if not isinstance(chunking, dict):
                raise ValueError("Invalid chunking object")
            if chunking.get('algorithm') in ('recursive-page-token/1', 'recursive-page-token/2'):
                from ..retrieval.splitting import candidate_spec
                if type(chunking['size']) is not int or chunking['size'] < 1:
                    raise ValueError('Invalid token size')
                revision_number = 1 if chunking['algorithm'] == 'recursive-page-token/1' else 2
                actual = candidate_spec(chunking['size'], revision=revision_number)
            else:
                actual = ChunkingSpec(chunking["size"], chunking["overlap"]).as_dict()
            if chunking != actual:
                raise ValueError("Unsupported chunking contract")
        except (KeyError, ValueError, TypeError):
            return EvidenceProfile("invalid", "invalid_chunking_spec")
    return EvidenceProfile("recorded", source_sha256=row["source_sha256"], parser_id=parser_spec_id(parser),
                           revision_id=revision, page_hashes=tuple(item[1] for item in manifest),
                           chunking_id=make_chunking_id(chunking) if chunking is not None else None)


def candidate_identity(profile, source_id, page_number, page_sha256, start, end, verified):
    result = {"identity_version": 1, "identity_status": profile.status, "reason": profile.reason,
              "source_id": source_id, "source_sha256": None, "parser_spec_id": None,
              "revision_id": None, "chunking_id": None, "span_id": None, "chunk_uid": None}
    if profile.status == "invalid":
        return result
    if not verified or type(page_number) is not int or page_number < 1:
        result.update(identity_status="invalid", reason="unverified_stored_span")
        return result
    if profile.status == "legacy_unrecorded":
        result["span_id"] = "lspan1:" + digest("legacy-span/1", [source_id, page_number, page_sha256, start, end, COORDINATES])
        return result
    if not 1 <= page_number <= len(profile.page_hashes) or profile.page_hashes[page_number-1] != page_sha256:
        result.update(identity_status="invalid", reason="page_hash_mismatch")
        return result
    if profile.chunking_id is None:
        result.update(identity_status="invalid", reason="chunking_unrecorded")
        return result
    span = make_span_id(profile.revision_id, page_number, page_sha256, start, end)
    result.update(source_sha256=profile.source_sha256, parser_spec_id=profile.parser_id,
                  revision_id=profile.revision_id, chunking_id=profile.chunking_id, span_id=span,
                  chunk_uid=make_chunk_uid(profile.revision_id, profile.chunking_id, span))
    return result


def fingerprint(value):
    return sha256(canonical_json(value).encode()).hexdigest()


def candidate_record(row, rank: int, profile: EvidenceProfile | None = None) -> dict:
    """Use stored coordinates, including repeated text; never guess first match."""
    page = row["page_text"]
    start, end, text = row["start_offset"], row["end_offset"], row["text"]
    verified = (isinstance(page, str) and type(start) is int and type(end) is int
                and 0 <= start < end <= len(page) and page[start:end] == text)
    page_hash = text_sha256(page) if isinstance(page, str) else None
    return {
        "candidate_rank": rank, "bm25_score": row["rank"],
        "document_id": row["document_id"], "page_number": row["page_number"],
        "chunk_id": row["chunk_id"], "chunk_text": text,
        "start_offset": start, "end_offset": end,
        "span_status": "verified_stored_offsets" if verified else "stored_offsets_unverified",
        "coordinate_system": "python_unicode_codepoints_on_stored_page_text_half_open",
        "page_sha256": page_hash,
        "page_length": len(page) if isinstance(page, str) else None,
        "chunk_sha256": text_sha256(text),
        "decision": "not_evaluated_after_limit", "citation_id": None,
        "overlap_terms": None,
        "identity": candidate_identity(profile or EvidenceProfile("legacy_unrecorded"),
                                       row["document_id"], row["page_number"],
                                       page_hash,
                                       start, end, verified),
    }

