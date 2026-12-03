"""KAN-185: hacer sonar el llavero bajo demanda desde el portal o la voz."""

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

TOKEN = "integration-tracker-ring-token-5d2b9e7a1c4f8063b2e9d7c5a1f3048"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("AURA_LOCAL_TOKEN", TOKEN)
    return TestClient(main.app)


def _create_tracker(client: TestClient, name: str) -> dict:
    created = client.post("/v1/trackers", json={"name": name, "kind": "keys"}, headers=HEADERS)
    assert created.status_code == 201, created.text
    return created.json()


def test_ring_flow_played(client: TestClient) -> None:
    tracker = _create_tracker(client, "Llaves sonido KAN185")

    started = client.post(f"/v1/trackers/{tracker['id']}/ring", headers=HEADERS)
    assert started.status_code == 202, started.text
    ring = started.json()
    assert ring["status"] == "pending"
    assert ring["tracker_id"] == tracker["id"]

    pending = client.get("/v1/trackers/rings/pending", headers=HEADERS)
    assert pending.status_code == 200, pending.text
    assert any(item["id"] == ring["id"] for item in pending.json())

    finished = client.post(
        f"/v1/trackers/rings/{ring['id']}/result",
        json={"played": True, "detail": "alerta enviada al llavero"},
        headers=HEADERS,
    )
    assert finished.status_code == 200, finished.text
    assert finished.json()["status"] == "played"
    assert finished.json()["detail"] == "alerta enviada al llavero"

    checked = client.get(f"/v1/trackers/rings/{ring['id']}", headers=HEADERS)
    assert checked.status_code == 200
    assert checked.json()["status"] == "played"

    pending_after = client.get("/v1/trackers/rings/pending", headers=HEADERS)
    assert all(item["id"] != ring["id"] for item in pending_after.json())


def test_ring_flow_unsupported(client: TestClient) -> None:
    tracker = _create_tracker(client, "Cartera sonido KAN185")
    ring = client.post(f"/v1/trackers/{tracker['id']}/ring", headers=HEADERS).json()
    finished = client.post(
        f"/v1/trackers/rings/{ring['id']}/result",
        json={"played": False, "detail": "el llavero no expone el comando de sonido"},
        headers=HEADERS,
    )
    assert finished.status_code == 200
    body = finished.json()
    assert body["status"] == "unsupported"
    assert "comando de sonido" in (body["detail"] or "")


def test_ring_unknown_tracker(client: TestClient) -> None:
    missing = client.post(f"/v1/trackers/{uuid.uuid4()}/ring", headers=HEADERS)
    assert missing.status_code == 404
