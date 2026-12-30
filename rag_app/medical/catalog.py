"""A small read-only selection of locally authored summaries, separate from uploads."""
from dataclasses import dataclass
from datetime import date
from functools import cached_property
from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from ..documents.processing import tokenize_document
from ..documents.readers.plain import parse
from ..documents.records import Store
from ..errors import ServiceError
from ..retrieval.index import metadata, rebuild
from .policy import unsafe
from .semantic import PassageSearch

MANIFEST = Path(__file__).with_name("readings.json")
# The plain-text reader joins adjacent nonempty lines up to this page length.
PAGE_LIMIT = 640


class Excerpt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True, str_min_length=1)
    document_title: str = Field(max_length=100)
    publisher: str
    published_at: date
    source_url: str
    section: str
    text: str = Field(max_length=PAGE_LIMIT)
    # Narrow examples may be read for context, but publishing them requires
    # the user to have explicitly mentioned one of their source terms.
    requires_mention: tuple[str, ...] = ()

    @model_validator(mode="after")
    def source_terms(self):
        terms = self.requires_mention
        if len(set(terms)) != len(terms) or any(
            len(term) < 2 or not any(term in field for field in (self.document_title, self.section, self.text))
            for term in terms
        ):
            raise ValueError("限定词必须互不重复、至少两个字符，并摘自该来源的标题、小节或摘编。")
        return self

    @cached_property
    def search_terms(self) -> frozenset[str]:
        """Only cache tokens from the immutable local collection."""
        return self.heading_terms.union(tokenize_document(self.text))

    @cached_property
    def heading_terms(self) -> frozenset[str]:
        return frozenset(tokenize_document(self.section))

    @field_validator("source_url")
    @classmethod
    def public_link(cls, value):
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("资料需提供公开的 HTTPS 来源")
        return value

    @field_validator("text", "document_title", "section", "publisher")
    @classmethod
    def display_safe(cls, value):
        if unsafe(value):
            raise ValueError("摘编中疑似包含用药操作或诊疗结论，请人工核对")
        return value


class Reading(Excerpt):
    related: tuple[Excerpt, ...] = Field(default=(), max_length=31)

    @property
    def passages(self):
        return (self, *self.related)

    @property
    def raw(self):
        return "\n".join(part.text for part in self.passages).encode()

    def pages(self):
        # Use the indexer's own line boundaries. A source never spans pages.
        for block in parse(self.raw, markdown=False).blocks:
            first, last = block.locator["start_line"], block.locator["end_line"]
            yield self.passages[first - 1:last]

    @model_validator(mode="after")
    def one_line_per_source(self):
        if any("\n" in p.text or "\r" in p.text for p in self.passages):
            raise ValueError("每个来源的摘编请写在一行内")
        return self

    @property
    def version(self):
        digest = sha256(self.model_dump_json(exclude_defaults=True).encode()).hexdigest()
        return f"{self.published_at}-{digest[:12]}"


@dataclass(frozen=True)
class Catalog:
    store: Store
    readings: dict[str, Reading]
    pages: dict[tuple[str, int], tuple[Excerpt, ...]]
    semantic: PassageSearch | None = None

    @cached_property
    def mention_limits(self):
        """Bind publication rules to verified spans, independent of retrieval order."""
        limits = {}
        for (doc, page), parts in self.pages.items():
            offset = 0
            for part in parts:
                if part.requires_mention:
                    limits[doc, page, offset] = part.requires_mention
                offset += len(part.text) + 1
        return limits

    def eligible_pages(self, excluded):
        """Filter search candidates without changing the physical page or its offsets."""
        if not excluded:
            return self.pages
        visible = dict(self.pages)
        for page in {(doc, n) for doc, n, _ in excluded}:
            keep = []
            offset = 0
            for part in self.pages[page]:
                if (*page, offset) not in excluded:
                    keep.append(part)
                offset += len(part.text) + 1
            if keep:
                visible[page] = tuple(keep)
            else:
                del visible[page]
        return visible

    @cached_property
    def heading_terms(self) -> frozenset[str]:
        return frozenset().union(*(p.heading_terms for parts in self.pages.values() for p in parts))

    @cached_property
    def search_terms(self) -> frozenset[str]:
        return frozenset().union(*(p.search_terms for parts in self.pages.values() for p in parts))

    def supplement(self, pages: list[tuple[str, int]], index_id: str) -> list[dict]:
        """Read only approved pages from the same index as the first search."""
        result = []
        for ident, number in pages:
            parts = self.pages.get((ident, number))
            if not parts:
                raise ServiceError(409, "INVALID_SOURCE", "本轮资料目录中没有这份摘编。")
            hit = self.store.citation_for_match(ident, number, 0, "\n".join(p.text for p in parts))
            result.extend(self.citations(hit))
        with self.store.connection() as db:
            if metadata(db)["index_id"] != index_id:
                raise ServiceError(409, "SOURCE_IDENTITY_INVALID", "资料库已变更，请重新提问。")
        return result

    def citations(self, hit: dict) -> list[dict]:
        # Verify what was actually retrieved, before sending or exposing any text.
        ident, number = hit["document_id"], hit["page_number"]
        reading = self.readings.get(ident)
        parts = self.pages.get((ident, number), ())
        page = "\n".join(p.text for p in parts)
        start, end = hit.get("start_offset"), hit.get("end_offset")
        if (not reading or not parts or type(number) is not int or hit["document_version"] != reading.version
                or hit["source_url"] != reading.source_url or type(start) is not int or type(end) is not int
                or start != 0 or end != len(page) or hit["quote"] != page):
            raise ServiceError(503, "INVALID_SOURCE", "本地资料与索引不一致，请重新核对资料。")
        result = []
        for part in parts:
            end = start + len(part.text)
            reference = part.model_dump(mode="json", exclude={"text", "related", "requires_mention"})
            result.append({**hit, **reference, "quote": part.text, "start_offset": start, "end_offset": end})
            start = end + 1
        return result


def prepare(root: Path, manifest: Path = MANIFEST, *, embedding_model_dir: Path | None = None) -> Catalog:
    """Reuse the exact same index on restart. A changed collection gets a new snapshot."""
    readings = TypeAdapter(list[Reading]).validate_json(manifest.read_bytes())
    versions = sorted(r.version for r in readings)
    if len(set(versions)) != len(versions):
        raise ValueError("资料清单中有重复的摘编")
    digest = sha256(json.dumps(versions).encode()).hexdigest()
    store = Store(root / "library" / digest)
    store.initialize()
    entries = store.list(limit=max(20, len(readings)))["items"]
    existing = {entry["provenance"]["document_version"]: entry for entry in entries}
    approved = {}
    pages = {}
    needs_index = False
    for reading in readings:
        entry = existing.get(reading.version)
        if entry is None:
            entry = store.ingest(reading.raw, reading.document_title + ".txt",
                                 source_url=reading.source_url, version=reading.version)
        ident = entry["document_id"]
        if (entry["provenance"]["source_url"] != reading.source_url
                or entry["provenance"]["document_version"] != reading.version):
            raise ValueError("本地资料不一致，请检查医疗版数据目录及资料清单")
        approved[ident] = reading
        for n, parts in enumerate(reading.pages(), 1):
            if store.page(ident, n)["text"] != "\n".join(p.text for p in parts):
                raise ValueError("本地摘编和清单内容不一致")
            pages[ident, n] = parts
        needs_index |= not entry["queryable"]
    if needs_index:
        rebuild(store, list(approved))
    semantic = PassageSearch(pages, embedding_model_dir) if embedding_model_dir is not None else None
    return Catalog(store, approved, pages, semantic)
