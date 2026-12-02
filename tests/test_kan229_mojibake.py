"""KAN-229: el backend no debe guardar texto doblemente codificado de los moviles antiguos."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.main as main  # noqa: E402

TOKEN = "integration-mojibake-token-3f7c1a9e5b2d8064c1e9a7f3b5d2c8e"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
BROKEN = "sin se\u00c3\u00b1al del llavero"
FIXED = "sin se\u00f1al del llavero"


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("AURA_LOCAL_TOKEN", TOKEN)
    return TestClient(main.app)


def test_repair_mojibake_helper() -> None:
    assert main.repair_mojibake(BROKEN) == FIXED
    assert main.repair_mojibake(FIXED) == FIXED
    assert main.repair_mojibake("") == ""


def test_tracker_status_sanea_texto_roto(client: TestClient) -> None:
    created = client.post(
        "/v1/trackers", json={"name": "Llaves mojibake KAN229", "kind": "keys"}, headers=HEADERS
    )
    assert created.status_code == 201, created.text
    tracker = created.json()

    updated = client.post(
        f"/v1/trackers/{tracker['id']}/status",
        json={"status": "far", "place": BROKEN, "source": "ble"},
        headers=HEADERS,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["place"] == FIXED
