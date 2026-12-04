"""Offline upload and indexing acceptance for the pinned public BEA table and scan."""
import argparse
from hashlib import sha256
import json
import socket
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from evaluation.guard import install_offline_guard
from rag_app.api import create_app


BEA_SHA256 = "6845d2f54688c089161e0bb7be1bd430877c21157c89023421946f2ec8023823"
PIXELS_SHA256 = "032bede559ee4f097e312caa2c746836f4c429920bc9124b11d2e97962f8331f"
# The printed original uses "79" without a leading plus. Keep its exact tokens.
EXPECTED_ROWS = {
    6: ("38 Private remittances and other transfers", ["-20,555", "-20,476", "79"]),
    7: ("39 Capital account transactions, net", ["-2", "-8", "-6"]),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verified_bytes(path, expected):
    data = path.read_bytes()
    require(sha256(data).hexdigest() == expected, f"{path.name}: SHA-256 mismatch")
    return data


def response_json(response, expected=200):
    require(response.status_code == expected,
            f"{response.request.method} {response.request.url.path}: expected HTTP {expected}, got {response.status_code}")
    return response.json()


def upload(client, name, data):
    doc = response_json(client.post("/documents", files={"file": (name, data, "application/pdf")}), 201)
    require(doc["summary"]["page_count"] == 7, f"{name}: expected seven physical pages")
    path = "/documents/" + doc["document_id"]
    original = client.get(path + "/file")
    require(original.status_code == 200 and original.content == data, f"{name}: original-file mismatch")
    return doc, path


def check_digital(client, store, raw):
    doc, path = upload(client, "bea.pdf", raw)
    require(doc["status"] == "parsed", "BEA digital edition should retain searchable prose")
    verified = []
    for page, (prefix, expected) in EXPECTED_ROWS.items():
        result = response_json(client.get(f"{path}/pages/{page}"))
        unit = result["source_unit"]
        require(unit["locator"]["page"] == page and unit["quality"] == "review" and
                unit.get("reason") == "unbound_table_columns" and result["text"] == "",
                f"page {page}: expected review-only physical table page")
        matching = [line for line in unit["preview_text"].splitlines() if line.startswith(prefix)]
        require(len(matching) == 1 and matching[0].split()[-3:] == expected,
                f"page {page}: the original row or its final three signed values changed")
        verified.append({"page": page, "row": int(prefix.split()[0]), "quality": unit["quality"],
                         "reason": unit["reason"], "last_three": matching[0].split()[-3:]})
    indexed = response_json(client.post(path + "/index", json={}))
    require(indexed["queryable"], "BEA prose index did not become queryable")
    with store.connection() as db:
        pages = [row[0] for row in db.execute(
            "SELECT DISTINCT page_number FROM chunks WHERE document_id=? ORDER BY page_number",
            (doc["document_id"],))]
    require(pages == [1, 2, 3, 4, 5], f"unexpected digital edition pages in index: {pages}")
    hits = response_json(client.post("/search", json={
        "question": "Revisions international transactions", "document_ids": [doc["document_id"]],
    }))["citations"]
    require(bool(hits), "expected a citation from the prose pages")
    for hit in hits:
        n = hit["page_number"]
        require(hit["document_id"] == doc["document_id"] and n in pages and hit["quote"],
                "citation is outside indexed prose")
        require(hit["quote"] in response_json(client.get(f"{path}/pages/{n}"))["text"],
                "citation does not resolve to the indexed physical page")
    return {"sha256": BEA_SHA256, "status": doc["status"], "indexed_pages": pages,
            "verified_citations": len(hits), "table_pages": verified}


def check_scan(client, store, raw):
    before = response_json(client.get("/retrieval/status"))["index_id"]
    require(bool(before), "expected an existing active index")
    doc, path = upload(client, "bea-pixels.pdf", raw)
    require(doc["status"] == "needs_review" and not doc["queryable"], "scan should be review-only")
    qualities = []
    for n in range(1, 8):
        page = response_json(client.get(f"{path}/pages/{n}"))
        unit = page["source_unit"]
        require(unit["locator"]["page"] == n and unit["quality"] == "needs_ocr" and page["text"] == "",
                f"scan page {n}: unexpected location or retrieval text")
        qualities.append(unit["quality"])
    denial = response_json(client.post(path + "/index", json={}), 409)
    require(denial["error"]["code"] == "DOCUMENT_NOT_PARSED", "unexpected scan index refusal")
    after = response_json(client.get("/retrieval/status"))["index_id"]
    require(after == before, "review-only upload changed the active index")
    with store.connection() as db:
        chunks = db.execute("SELECT count(*) FROM chunks WHERE document_id=?", (doc["document_id"],)).fetchone()[0]
    require(chunks == 0, "scan unexpectedly produced chunks")
    return {"sha256": PIXELS_SHA256, "status": doc["status"], "page_quality": qualities,
            "index_error": denial["error"]["code"], "chunks": chunks, "active_index_preserved": after == before}


def main():
    parser = argparse.ArgumentParser(description=__doc__ + " Uses a temporary database. No download or model call.")
    parser.add_argument("--bea", type=Path, required=True, help="Original seven-page BEA PDF (pinned SHA-256).")
    parser.add_argument("--pixels", type=Path, required=True, help="Seven-page pixel-only derivative (pinned SHA-256).")
    args = parser.parse_args()
    network = install_offline_guard()
    try:
        digital = verified_bytes(args.bea, BEA_SHA256)
        scan = verified_bytes(args.pixels, PIXELS_SHA256)
        # urllib3 probes ::1 at import; the in-process HTTP client needs no sockets.
        with TemporaryDirectory(prefix="zhiyuan-pdf-probe-") as root, patch.object(socket, "has_ipv6", False):
            app = create_app(Path(root), generation_enabled=False)
            with TestClient(app) as client:
                report = {"digital": check_digital(client, app.state.store, digital),
                          "scan": check_scan(client, app.state.store, scan)}
        require(not network, "network access attempted")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"BEA acceptance failed: {exc}\n")
    print(json.dumps({**report, "network_attempts": len(network)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
