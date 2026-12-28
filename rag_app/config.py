"""Small shared execution settings; no environment/configuration framework."""
from dataclasses import dataclass
import sqlite3
from urllib.parse import urlsplit


def validate_model_proxy(value: str | None) -> str | None:
    """Allow an explicit, credential-free loopback HTTP proxy; None stays direct."""
    if value is None:
        return None
    message = 'Model proxy must be http://127.0.0.1:PORT or http://[::1]:PORT, without credentials or a path.'
    if not isinstance(value, str):
        raise ValueError(message)
    try:
        address = urlsplit(value)
        port = address.port
        valid = (not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
                 and address.scheme == 'http'
                 and address.hostname in ('127.0.0.1', '::1')
                 and port is not None and 1 <= port <= 65535
                 and address.username is None and address.password is None
                 and address.path in ('', '/') and not address.query and not address.fragment)
    except (TypeError, ValueError):
        raise ValueError(message) from None
    if not valid:
        raise ValueError(message)
    host = '[::1]' if address.hostname == '::1' else '127.0.0.1'
    return f'http://{host}:{port}'

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_QUERY_TERMS = 64
MAX_SEARCH_CANDIDATES = 30
MAX_CITATIONS = 5
CHUNK_SIZE = 900
CHUNK_OVERLAP = 120

STOP = set("a an the is are of to in on for and or with how what why please this that error issue help fix".split())
STOP.update(["如何", "什么", "怎么", "怎样", "请问", "问题", "解决", "应该", "可以", "我的", "需要", "文档", "一下", "这个", "为什么", "处理"])


COORDINATES = "python_unicode_codepoints_on_stored_page_text_half_open"


@dataclass(frozen=True)
class ChunkingSpec:
    size: int = CHUNK_SIZE
    overlap: int = CHUNK_OVERLAP

    def __post_init__(self):
        if type(self.size) is not int or type(self.overlap) is not int or not self.size > self.overlap >= 0:
            raise ValueError("chunk size must be an integer greater than overlap >= 0")

    def as_dict(self):
        return {"algorithm": "fixed-page-char/1", "size": self.size, "overlap": self.overlap,
                "skip_blank_windows": True, "stop_after_window_reaches_page_end": True,
                "coordinates": COORDINATES}


RRF_CONSTANT = 60
EVIDENCE_TOKEN_BUDGET = 1536
LEXICAL_LITERAL_VERSION = 'symbolic-identifier/3'
LEXICAL_LITERAL_MAX_LENGTH = 64
LEXICAL_LITERAL_SUFFIXES = ('*', '**', '++', '#')


def retrieval_spec(chunking: ChunkingSpec, *, mode='lexical', selection='complementary',
                   lexical='tf', active_chunking=None):
    """Describe the actual path; null means a rule is not applied in this mode."""
    uses_lexical = mode != 'dense'
    branches = {}
    if uses_lexical:
        branches['lexical'] = {'algorithm': 'sqlite_fts5_bm25',
                               'ordering': ['bm25_ascending', 'chunk_id_ascending']}
    if mode != 'lexical':
        branches['dense'] = {'algorithm': 'exact_cosine_normalized_vectors',
                             'ordering': ['cosine_descending', 'chunk_id_ascending']}
    return {
        'spec_version': 'retrieval-description/2', 'retrieval_contract_version': 9,
        'mode': mode, 'lexical_mode': lexical if uses_lexical else None,
        'active_build_chunking': active_chunking if active_chunking is not None else chunking.as_dict(),
        'stop_words': sorted(STOP) if uses_lexical else None,
        'max_query_terms': MAX_QUERY_TERMS if uses_lexical else None,
        'max_candidates': MAX_SEARCH_CANDIDATES, 'candidate_limit_scope': 'per_branch',
        'max_citations': MAX_CITATIONS, 'branches': branches,
        'table_row_evidence': 'complete_verified_source_unit',
        'ordering': ['bm25_ascending', 'chunk_id_ascending'] if mode == 'lexical' else ['rrf_descending', 'chunk_id_ascending'],
        'rrf': None if mode == 'lexical' else {'constant': RRF_CONSTANT, 'weights': 'equal', 'rank_base': 1},
        'overlap_rule': 'min_2_or_digit_excluding_unmatched_identifier_fragments' if mode == 'lexical' else None,
        'literal_policy': {
            'version': LEXICAL_LITERAL_VERSION, 'max_literal_length': LEXICAL_LITERAL_MAX_LENGTH,
            'suffixes': list(LEXICAL_LITERAL_SUFFIXES),
            'activation': 'single_indexed_or_single_letter_symbol_without_bare_base',
            'match': 'case_sensitive_ascii_identifier_boundaries',
            'candidate_scope': 'fts_hits_with_scoped_unindexed_single_letter_symbols',
            'compound_identifier': 'single_ascii_alphanumeric_with_separators_case_insensitive',
            'versions': 'prefer_explicit_then_first_per_document_for_competing_editions',
            'legacy_completion_order': ['exact_fts_by_bm25', 'unindexed_exact_by_chunk_id', 'other_fts_by_bm25'],
        } if mode == 'lexical' else None,
        'deduplication': selection if mode == 'lexical' else 'ranked_unique_spans_v1',
        'evidence_token_budget': None if mode == 'lexical' else EVIDENCE_TOKEN_BUDGET,
        'sqlite_version': sqlite3.sqlite_version,
    }
