# Source baseline publication boundary

This baseline contains application source, tests, dependency manifests and selected reviewed documentation.
All PDFs (including public fixtures), databases, user uploads, traces, raw evaluation records, caches,
virtual environments, experiment outputs, historical evidence copies and personal exercises are excluded.

Tests generate synthetic PDFs in memory using tests/fixtures.py; that source helper is included.
Some corpus/evaluation integration tests require excluded local evaluation/fixtures files and protocol metadata.
A fresh clone is therefore not a self-contained full-evaluation dataset or a claim that all tests pass.
Prepare only authorized local fixtures for those tests; never add PDFs or real data to this repository.
Historical documents linked only from the local project are intentionally not published.

The default fixed RAG is project-orchestrated; LangChain create_agent serves the Tools/Agent branch.
PDF comparison is a question-scoped comparison, not an exhaustive whole-file diff.
Previously recorded synthetic and public benchmark checks do not certify real product-document quality.

Before staging future work, review paths and diff again. .gitignore defaults to excluding new files;
new source files require explicit allowlist changes. Never use git add -f for data or credentials.
No model call, provider credential or user PDF is needed to run source-only synthetic tests.
