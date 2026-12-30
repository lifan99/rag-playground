"""Optional in-memory passage search for the small, read-only medical collection."""
import re
from threading import Lock

from ..retrieval.embedding import BGEEmbedder


def blocks(text, limit=168):
    """Short windows for ranking. Never replace the original text with a window."""
    pending = ""
    for sentence in re.split(r"(?<=[。！？])(?=.)", text):
        if pending and len(pending) + len(sentence) > limit:
            yield pending
            pending = ""
        while len(sentence) > limit:
            yield sentence[:limit]
            sentence = sentence[limit:]
        pending += sentence
    if pending:
        yield pending


def query_texts(question, focus, previous=""):
    """Give the current message a full vote even when the user refers back."""
    inputs = [s for s in blocks(question, 320) if s.strip()]
    if focus and focus != question:
        inputs.append(focus)
    if previous:
        # Keep both sides of the turn boundary in a single bounded query.
        inputs.append(previous[-160:] + " " + question[:159])
    return inputs


class PassageSearch:
    """Keep only temporary vectors for approved text. No query cache or extra database."""

    def __init__(self, pages, model_dir):
        self.encoder = BGEEmbedder(model_dir, batch_size=32, threads=4)
        self.lock = Lock()
        self.keys = []
        inputs = []
        for page, excerpts in pages.items():
            offset = 0
            for part in excerpts:
                for window in blocks(part.text):
                    self.keys.append((page, offset))
                    inputs.append(part.section + "。" + window)
                offset += len(part.text) + 1
        self.matrix, _ = self.encoder.encode(inputs, "document")

    def rank(self, question, focus, *, previous=""):
        if not self.keys:
            return []
        inputs = query_texts(question, focus, previous)
        with self.lock:
            queries, _ = self.encoder.encode(inputs, "query")
        scores = (self.matrix @ queries.T).mean(axis=1)
        return list(dict.fromkeys(self.keys[i] for i in (-scores).argsort(kind="stable")))


def merged(dense, lexical, limit):
    """Keep both retrieval methods represented, including their top hits."""
    ranked = []
    for a, b in zip(dense, lexical):
        ranked.extend((a, b))
    return list(dict.fromkeys([*ranked, *dense, *lexical]))[:limit]
