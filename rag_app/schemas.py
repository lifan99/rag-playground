"""HTTP request and response contracts; storage dictionaries remain independent of Pydantic.

Use a distinct detail model so summary responses omit ``text`` while detail
responses always include it, including JSON null for unparsed documents.
"""
import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from .contracts import Outcome
from .documents.formats import FORMATS


_SOURCE_FORMAT_PATTERN = r'^(?:' + '|'.join(re.escape(suffix[1:]) for suffix in FORMATS) + r')$'
SourceFormat = Annotated[str, Field(pattern=_SOURCE_FORMAT_PATTERN)]


class EmptyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EnqueueIndex(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: StrictStr

    @field_validator('request_id')
    @classmethod
    def check_request_id(cls, value):
        return UUID(value).hex


class DocumentSummary(BaseModel):
    original_filename: str
    byte_size: int
    page_count: int | None
    text_length: int | None


class DocumentMetadata(BaseModel):
    source_format: SourceFormat = "pdf"
    quality_counts: dict[str, int]
    source_path: str
    total_pages: int
    title: str | None
    author: str | None


class DocumentProvenance(BaseModel):
    same_bytes_other_documents: int = 0
    source_sha256: str | None = None
    revision_id: str | None = None
    source_url: str | None
    document_version: str | None


class DocumentError(BaseModel):
    code: str
    message: str


class DocumentResponse(BaseModel):
    document_id: str
    status: Literal["received", "parsed", "needs_review", "failed"]
    summary: DocumentSummary
    metadata: DocumentMetadata | None
    provenance: DocumentProvenance
    error: DocumentError | None
    index_status: Literal["not_indexed", "indexing", "ready", "failed"]
    index_error: str | None
    queryable: bool
    created_at: str
    updated_at: str


class DocumentDetailResponse(DocumentResponse):
    text: str | None


class DocumentListResponse(BaseModel):
    items: list[DocumentResponse]
    total: int
    limit: int
    offset: int


class LibraryDocument(BaseModel):
    source_format: SourceFormat
    document_id: str
    title: str
    original_filename: str
    document_version: str | None
    page_count: int


class LibraryResponse(BaseModel):
    items: list[LibraryDocument]
    total: int
    limit: int
    offset: int


class PageTextMatch(BaseModel):
    source_label: str | None = None
    page_number: int
    start_offset: int
    before: str
    match: str
    after: str


class ManualFindResponse(BaseModel):
    items: list[PageTextMatch]
    next_after_page: int | None


class SourceUnit(BaseModel):
    model_config = ConfigDict(extra="allow")
    kind: str
    label: str
    locator: dict
    quality: Literal["ready", "review", "needs_ocr", "no_text", "unassessed"]


class PageResponse(BaseModel):
    source_unit: SourceUnit
    document_id: str
    page_number: int
    text: str
    document: DocumentResponse


class Citation(BaseModel):
    citation_id: int
    document_id: str
    document_title: str
    page_number: int
    section: str | None
    document_version: str | None
    source_url: str | None
    quote: str
    start_offset: int | None = None
    end_offset: int | None = None


class SearchResponse(BaseModel):
    outcome: Outcome
    answer: str
    follow_up_questions: list[str]
    citations: list[Citation]


class AskResponse(SearchResponse):
    generation: dict


class ComparisonCell(BaseModel):
    text: str
    citation_ids: list[int]


class ComparisonRow(BaseModel):
    topic: str
    a: ComparisonCell
    b: ComparisonCell
    difference: ComparisonCell


class ComparisonCitation(Citation):
    side: Literal['a', 'b']


class CompareResponse(BaseModel):
    outcome: Literal['compared', 'insufficient_evidence']
    document_ids: list[str]
    notice: str
    rows: list[ComparisonRow]
    citations: list[ComparisonCitation]
    generation: dict


class DeletionResponse(BaseModel):
    document_id: str
    status: Literal["deleted"]
    already_deleted: bool


class DeletionStateResponse(BaseModel):
    document_id: str
    state: Literal["pending", "complete"]
    created_at: str
    updated_at: str
