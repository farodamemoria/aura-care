"""KAN-259: comprobacion del llavero bajo demanda desde el portal."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.main as main  # noqa: E402

TOKEN = "integration-tracker-scan-token-8a1f3c2e9b7d6054a3c8e1f0b2d9a6c"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("AURA_LOCAL_TOKEN", TOKEN)
    return TestClient(main.app)


def test_tracker_scan_flow(client: TestClient) -> None:
    created = client.post(
        "/v1/trackers", json={"name": "Llaves pruebas KAN259", "kind": "keys"}, headers=HEADERS
    )
    assert created.status_code == 201, created.text
    tracker = created.json()

    started = client.post(f"/v1/trackers/{tracker['id']}/scan", headers=HEADERS)
    assert started.status_code == 202, started.text
    scan = started.json()
    assert scan["status"] == "pending"
    assert scan["tracker_id"] == tracker["id"]

    pending = client.get("/v1/trackers/scans/pending", headers=HEADERS)
    assert pending.status_code == 200, pending.text
    assert any(item["id"] == scan["id"] for item in pending.json())

    finished = client.post(
        f"/v1/trackers/scans/{scan['id']}/result",
        json={"found": True, "rssi": -52, "device_name": "Micflip P27"},
        headers=HEADERS,
    )
    assert finished.status_code == 200, finished.text
    assert finished.json()["status"] == "found"
    assert finished.json()["rssi"] == -52

    checked = client.get(f"/v1/trackers/scans/{scan['id']}", headers=HEADERS)
    assert checked.status_code == 200
    assert checked.json()["status"] == "found"

    pending_after = client.get("/v1/trackers/scans/pending", headers=HEADERS)
    assert all(item["id"] != scan["id"] for item in pending_after.json())


def test_tracker_scan_not_found_result(client: TestClient) -> None:
    created = client.post(
        "/v1/trackers", json={"name": "Cartera pruebas KAN259", "kind": "wallet"}, headers=HEADERS
    )
    tracker = created.json()
    scan = client.post(f"/v1/trackers/{tracker['id']}/scan", headers=HEADERS).json()
    finished = client.post(
        f"/v1/trackers/scans/{scan['id']}/result", json={"found": False}, headers=HEADERS
    )
    assert finished.status_code == 200
    assert finished.json()["status"] == "not_found"


def test_tracker_scan_unknown_tracker(client: TestClient) -> None:
    missing = client.post(f"/v1/trackers/{uuid.uuid4()}/scan", headers=HEADERS)
    assert missing.status_code == 404
