"""Structured material reader output, including source locations and evidence eligibility."""

from dataclasses import dataclass
from typing import Literal

EvidenceUse = Literal["eligible", "preview_only"]


@dataclass(frozen=True)
class Block:
    text: str
    locator: dict
    kind: str = "text"
    evidence_use: EvidenceUse = "eligible"


@dataclass(frozen=True)
class Gap:
    kind: str
    locator: dict


@dataclass(frozen=True)
class Document:
    units: int
    blocks: list[Block]
    issues: list[Gap]
