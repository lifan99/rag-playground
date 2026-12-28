"""Small internal retrieval/answer contracts, independent of HTTP/model validation."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, NotRequired, Protocol, TypedDict

if TYPE_CHECKING:
    from numpy import float32
    from numpy.typing import NDArray


Outcome = Literal["evidence_found", "answered", "needs_clarification", "insufficient_evidence"]
RetrievalMode = Literal["lexical", "dense", "hybrid"]


class RetrievalEncoder(Protocol):
    """查询所需的编码接口；生产编码器和测试替身均可实现。"""

    @property
    def fingerprint(self) -> str: ...

    def encode(self, texts: list[str], role: str) -> tuple[NDArray[float32], list[int]]: ...

    def token_count(self, text: str) -> int: ...


class CitationData(TypedDict):
    citation_id: int
    document_id: str
    document_title: str
    page_number: int
    section: str | None
    document_version: str | None
    source_url: str | None
    quote: str
    # Older saved conversations predate page-local half-open coordinates.
    start_offset: NotRequired[int]
    end_offset: NotRequired[int]


class SearchResult(TypedDict):
    outcome: Outcome
    answer: str
    follow_up_questions: list[str]
    citations: list[CitationData]


class AskResult(SearchResult):
    # 未调用时只有 status；完成生成时还包含模型、用量与耗时等元数据。
    generation: dict[str, Any]
