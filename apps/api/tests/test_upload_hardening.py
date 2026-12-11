"""Upload hardening: duplicate detection, signatures, encoding, confirm race, preview hygiene."""

from __future__ import annotations

import csv
import io
import json
import os
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from mfd_dashboard.core.paths import PREVIEWS_DIR, UPLOADS_DIR

from .fixtures import (
    CLIENT_HEADERS,
    four_files,
)

FILE_FIELDS = {
    "clients": "clients_file",
    "folios": "folios_file",
    "portfolio": "portfolio_file",
    "transactions": "transactions_file",
}


def upload_preview(client, files: dict[str, tuple[str, bytes]]):
    return client.post(
        "/api/v1/imports/preview",
        files={
            FILE_FIELDS[kind]: (name, data, "application/octet-stream")
            for kind, (name, data) in files.items()
        },
    )


def _csv_bytes(headers, rows, encoding: str = "utf-8") -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(headers)
    writer.writerows(rows)
    return buffer.getvalue().encode(encoding)


def test_empty_filename_reports_missing_name():
    from mfd_dashboard.api.routes import _validate_filename

    class _EmptyUpload:
        filename = ""

    with pytest.raises(HTTPException) as excinfo:
        _validate_filename(_EmptyUpload(), "Client Details file")

    assert excinfo.value.status_code == 400
    assert "has no file name" in excinfo.value.detail


def test_duplicate_file_across_slots_is_rejected(client):
    files = four_files()
    files["folios"] = ("Folios.xlsx", files["clients"][1])

    response = upload_preview(client, files)

    assert response.status_code == 400
    assert "identical" in response.json()["detail"].lower()
    # Temporary upload folder is cleaned up even when rejected.
    assert list(UPLOADS_DIR.glob("mfd-upload-*")) == []


def test_csv_masquerading_as_xlsx_is_rejected(client):
    files = four_files()
    files["clients"] = (
        "Client Details-27-10-2026.xlsx",
        _csv_bytes(
            CLIENT_HEADERS,
            [("C001", "", "", "Alice Example", "01-01-2020", "15000", "", "", "")],
        ),
    )

    response = upload_preview(client, files)

    assert response.status_code == 400
    assert "could not be read as an XLSX" in response.json()["detail"]


def test_legacy_xls_named_xlsx_is_rejected(client):
    ole_magic = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
    files = four_files()
    files["clients"] = ("Client Details-27-10-2026.xlsx", ole_magic + b"\x00" * 64)

    response = upload_preview(client, files)

    assert response.status_code == 400
    detail = response.json()["detail"].lower()
    assert "legacy" in detail and ".xls" in detail


def test_utf16_csv_is_read(client):
    data = _csv_bytes(
        CLIENT_HEADERS,
        [
            ("C001", "", "", "Alice Example", "01-01-2020", "15000", "", "", ""),
            ("C002", "", "", "Bob Example", "02-02-2021", "7000", "", "", ""),
        ],
        encoding="utf-16",
    )
    files = four_files()
    files["clients"] = ("Client Details-27-10-2026.csv", data)

    response = upload_preview(client, files)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["can_confirm"] is True
    assert payload["counts"]["clients_imported"] == 2


def test_cp1252_csv_is_read(client):
    data = _csv_bytes(
        CLIENT_HEADERS,
        [
            ("C001", "", "", "Alizé Example", "01-01-2020", "15000", "", "", ""),
            ("C002", "", "", "Bob Example", "02-02-2021", "7000", "", "", ""),
        ],
        encoding="cp1252",
    )
    files = four_files()
    files["clients"] = ("Client Details-27-10-2026.csv", data)

    response = upload_preview(client, files)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["can_confirm"] is True
    assert payload["counts"]["clients_imported"] == 2


def test_zero_byte_file_is_rejected(client):
    files = four_files()
    files["clients"] = ("Client Details-27-10-2026.xlsx", b"")

    response = upload_preview(client, files)

    assert response.status_code == 400
    assert "empty" in response.json()["detail"].lower()


def test_upload_size_boundary_accepts_exact_limit(client, monkeypatch):
    from mfd_dashboard.api import routes

    files = four_files()
    largest = max(len(data) for _, data in files.values())

    monkeypatch.setattr(routes, "MAX_FILE_SIZE", largest)
    at_limit = upload_preview(client, files)
    assert at_limit.status_code == 200, at_limit.text

    monkeypatch.setattr(routes, "MAX_FILE_SIZE", largest - 1)
    over_limit = upload_preview(client, files)
    assert over_limit.status_code == 413


def test_prune_stale_previews_removes_only_old_files():
    from mfd_dashboard.ingest.service import prune_stale_previews

    old = PREVIEWS_DIR / "old.json"
    fresh = PREVIEWS_DIR / "fresh.json"
    old.write_text("{}", encoding="utf-8")
    fresh.write_text("{}", encoding="utf-8")
    two_hours_ago = time.time() - 7200
    os.utime(old, (two_hours_ago, two_hours_ago))

    removed = prune_stale_previews(max_age_seconds=3600)

    assert removed == 1
    assert not old.exists()
    assert fresh.exists()


def test_corrupted_preview_json_returns_conflict(client):
    import_id = "deadbeef" * 4
    (PREVIEWS_DIR / f"{import_id}.json").write_text("not json", encoding="utf-8")

    response = client.post(f"/api/v1/imports/{import_id}/confirm")

    assert response.status_code == 409


def test_structurally_invalid_preview_returns_conflict(client):
    import_id = "feedface" * 4
    (PREVIEWS_DIR / f"{import_id}.json").write_text(
        json.dumps({"can_confirm": True}),
        encoding="utf-8",
    )

    response = client.post(f"/api/v1/imports/{import_id}/confirm")

    assert response.status_code == 409


def test_preview_already_confirming_is_rejected(client):
    preview = upload_preview(client, four_files()).json()
    path = PREVIEWS_DIR / f"{preview['import_id']}.json"
    plan = json.loads(path.read_text(encoding="utf-8"))
    plan["status"] = "confirming"
    path.write_text(json.dumps(plan), encoding="utf-8")

    response = client.post(f"/api/v1/imports/{preview['import_id']}/confirm")

    assert response.status_code == 409
    assert "confirm" in response.json()["detail"].lower()


def test_file_info_prefers_supplied_metadata():
    from mfd_dashboard.ingest.service import _file_info

    meta = {"name": "x.xlsx", "size": 123, "sha256": "abc"}

    result = _file_info("x.xlsx", Path("does-not-exist.xlsx"), meta=meta)

    assert result == meta


def test_accept_high_confidence_endpoint_is_wired(client):
    client.post("/api/v1/demo/load?replace=true")

    response = client.post("/api/v1/benchmark-mappings/accept-high-confidence")

    assert response.status_code == 200, response.text
