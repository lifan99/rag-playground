# rag-demo

[简体中文](README.md) · **English**

I built rag-demo to find the right passage in a technical manual from an error code or a description of a problem. It runs locally for one user. You can search selected documents without a model key or connect a model to ask follow-up questions with citations. Each citation takes you back to the page, paragraph, or table row that supports the answer.

## Try a search

Use Python 3.12 on Linux or WSL. From the project root, run the following commands.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-mvp.txt
.venv/bin/python run_local.py
```

Open [the local app](http://127.0.0.1:8765/). The interface is in Chinese.

1. Open **本地工作台** (Workbench), go to **管理** (Manage), and choose **上传资料** (Upload). Start with a manual that contains selectable text.
2. Wait for indexing to finish. Return to **资料问答** (Q&A) and use **选择资料** (Select documents) to limit the search to that manual.
3. Enter an error code from the manual and choose **查原文** (Search source text). Open a result to check the surrounding passage.

## Supported files

| What happens on upload | Formats |
| --- | --- |
| The app indexes the text for search. | PDFs with a text layer, DOCX, PPTX, XLSX, CSV, TSV, EPUB, TXT, Markdown |
| The app keeps the original and flags it for review. OCR is unavailable. | Image-only PDFs, PNG, JPG, JPEG |

The default upload limit is 10 MiB per file. Upload one file at a time.

## How retrieval works

The parser splits each document into chunks and records where each chunk came from. The search pipeline supports three retrieval modes.

| Mode | How it ranks results |
| --- | --- |
| Keyword search (default) | SQLite FTS5 ranks matching passages with BM25. |
| Dense retrieval | Once you build a vector index, exact search compares the query embedding against stored BGE embeddings. |
| Hybrid retrieval | Reciprocal rank fusion (RRF) combines the keyword and dense rankings. |

When you enable answer generation, the model receives the selected passages as evidence. The server resolves citations against the original document locations.

[Supported formats](rag_app/documents/formats.py) · [Search implementation](rag_app/retrieval/search.py) · [Rank fusion](rag_app/retrieval/fusion.py)

## Retrieval evaluation

I compared the three methods on 279 questions from the CRUD-RAG news subset. All three used the same experimental split of **400 characters per chunk with a 60-character overlap**.

A question counts as a hit if at least one of the first five retrieved passages comes from the correct source document.

| Method | Questions with a hit | Top-5 source hit rate |
| --- | ---: | ---: |
| BM25 | 268 / 279 | 96.06% |
| Exact BGE search | 268 / 279 | 96.06% |
| Hybrid search (RRF) | 270 / 279 | 96.77% |

Hybrid search found the correct source for two more questions than either method alone. These figures apply to the experimental chunking settings. The repository uses different defaults. Answer accuracy and citation correctness require separate evaluation.

## License

rag-demo uses the [MIT License](LICENSE). Third-party components retain their own licenses.
