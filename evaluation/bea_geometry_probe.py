"""Verify geometry previews against uploaded BEA originals in an isolated service."""
import argparse
import json
import socket
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from evaluation.guard import install_offline_guard
from evaluation.pdf_table_geometry import preview_table_row
from evaluation.pdf_table_probe import (
    BEA_SHA256, PIXELS_SHA256, require, response_json, upload, verified_bytes,
)
from rag_app.api import create_app


# Human selections in display points measured from the top of each physical page.
# Column boundaries and headings are inferred by the previewer, never passed in.
ROWS = (
    (6, "38 Private remittances and other transfers", (510, 518),
     "-74,431 -18,927 -17,101 -18,338 -20,065 -20,008 -20,555 -20,476 79"),
    (7, "39 Capital account transactions, net", (114, 122),
     "-140 -20 -29 -36 -56 -3 -2 -8 -6"),
    (7, "46 U.S. government assets, other than official reserve assets", (211.5, 219),
     "541,342 244,102 193,750 57,736 45,754 9,433 -2,441 571 3,012"),
)
HEADINGS = [
    ["2009"], ["2009", "I"], ["2009", "II"], ["2009", "III"], ["2009", "IV"],
    ["2010", "I"], ["2010", "IIr"], ["2010", "IIIp"], ["Change:", "2010II-III"],
]


def preview(original, page, band):
    return preview_table_row(original, page_number=page, row_band=band,
                             header_bands=[(69.4, 77.65 if page == 6 else 77.2), (78, 94.15)],
                             unit_band=(55, 65))


def saved_original(client, url, destination, digest):
    response = client.get(url + "/file")
    require(response.status_code == 200 and sha256(response.content).hexdigest() == digest,
            "downloaded original checksum mismatch")
    destination.write_bytes(response.content)
    return destination


def read_state(client, store, digital, scan):
    pages = [(digital, 6, "review"), (digital, 7, "review"), (scan, 7, "needs_ocr")]
    states = []
    for url, page, quality in pages:
        result = response_json(client.get(f"{url}/pages/{page}"))
        require(result["text"] == "" and result["source_unit"]["locator"]["page"] == page,
                f"unexpected projection on page {page}")
        require(result["source_unit"]["quality"] == quality, f"unexpected source quality on page {page}")
        states.append(result)
    with store.connection() as db:
        chunks = [tuple(row) for row in db.execute(
            "SELECT document_id,page_number,chunk_id,text FROM chunks ORDER BY chunk_id")]
    require(chunks and all(row[0] == states[0]["document_id"] and 1 <= row[1] <= 5 for row in chunks),
            "unexpected indexed page")
    return response_json(client.get("/retrieval/status"))["index_id"], states, chunks


def check(client, store, root, digital_bytes, pixel_bytes):
    _, digital_url = upload(client, "bea.pdf", digital_bytes)
    _, scan_url = upload(client, "bea-pixels.pdf", pixel_bytes)
    response_json(client.post(digital_url + "/index", json={}))
    before = read_state(client, store, digital_url, scan_url)
    digital = saved_original(client, digital_url, root / "digital.pdf", BEA_SHA256)
    scan = saved_original(client, scan_url, root / "scan.pdf", PIXELS_SHA256)
    require(bool(before[0]), "expected an active prose index")
    denial = response_json(client.post(scan_url + "/index", json={}), 409)
    require(denial["error"]["code"] == "DOCUMENT_NOT_PARSED", "the scan should be blocked from indexing")
    verified = []
    for page, label, band, gold in ROWS:
        row = label.split()[0]
        result = preview(digital, page, band)
        require(result["status"] == "preview_only" and result["page_number"] == page,
                f"row {row}: {result.get('reason', 'missing preview')}")
        require(result["source_sha256"] == BEA_SHA256 and result["display_bands"]["row"] == list(band),
                f"row {row}: original or physical band cannot be traced")
        require(result["row_label"].startswith(label), f"row {row}: wrong row label")
        cols = result["columns"]
        require([c["value"] for c in cols] == gold.split(), f"row {row}: printed value mismatch")
        headers = [["".join(level.split()) for level in c["headers"]] for c in cols]
        require(headers == HEADINGS, f"row {row}: header mismatch: {headers}")
        require("millions of dollars" in result["unit_text"].lower(), f"row {row}: unit mismatch")
        verified.append({"page": page, "row": row, "columns": len(cols), "last_three": gold.split()[-3:]})
    negative = {}
    controls = [
        ("scan", scan, 7, (114, 122)),
        ("prose", digital, 5, (114, 122)),
        ("leader_crosses_border", digital, 7, (181, 189)),
        ("missing_values", digital, 7, (443, 450)),
    ]
    for name, file, page, band in controls:
        result = preview(file, page, band)
        require(result["status"] == "unavailable" and not result["columns"], f"{name}: unsafe preview")
        negative[name] = result["reason"]
    require(before == read_state(client, store, digital_url, scan_url), "source or index changed")
    return {"source_sha256": BEA_SHA256, "verified": verified, "declined": negative,
            "active_index_preserved": True, "review_projections_empty": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bea", type=Path, required=True)
    parser.add_argument("--pixels", type=Path, required=True)
    args = parser.parse_args()
    attempts = install_offline_guard()
    try:
        digital = verified_bytes(args.bea, BEA_SHA256)
        scan = verified_bytes(args.pixels, PIXELS_SHA256)
        with TemporaryDirectory(prefix="zhiyuan-table-geometry-") as tmp, patch.object(socket, "has_ipv6", False):
            root = Path(tmp)
            app = create_app(root / "store", generation_enabled=False)
            with TestClient(app) as client:
                report = check(client, app.state.store, root, digital, scan)
        require(not attempts, "network access attempted")
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Geometry acceptance failed: {exc}\n")
    print(json.dumps({**report, "network_attempts": len(attempts)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
