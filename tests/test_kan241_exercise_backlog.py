"""KAN-241: los ejercicios atrasados no se preguntan en cadena al despertar las gafas."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.main as main  # noqa: E402

TOKEN = "kan241-token-7a1c3e5b9d2f4068a3c7e9b1d5f80246"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("AURA_LOCAL_TOKEN", TOKEN)
    monkeypatch.setenv("AURA_EVENT_DB", str(tmp_path / "events.db"))
    monkeypatch.setenv("AURA_DATA_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("AURA_TICK_SCHEDULER", "0")
    main.repository = main.InMemoryRepository()
    monkeypatch.setattr(main, "ensure_daily_generic_exercises", lambda reference=None: 0)
    return TestClient(main.app)


def _schedule(client: TestClient, minutes_ago: int, question: str) -> dict:
    when = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    response = client.post(
        "/v1/cognitive-exercises/scheduled",
        json={"question": question, "expected_answer": "x", "scheduled_at": when},
        headers=HEADERS,
    )
    assert response.status_code == 201
    return response.json()


def test_backlog_se_redistribuye_y_solo_se_pregunta_uno(client: TestClient) -> None:
    for index, minutes in enumerate((180, 120, 60, 10)):
        _schedule(client, minutes, f"Pregunta {index}")
    assert client.post("/v1/cognitive-exercises/tick", headers=HEADERS).json()["asked"] == 1
    reminders = client.get("/v1/voice-reminders", headers=HEADERS).json()
    assert len(reminders) == 1
    pending = [
        exercise
        for exercise in main.repository.cognitive_exercises.values()
        if exercise.status == "pending" and exercise.asked_at is None and not exercise.abandoned
    ]
    now = datetime.now(timezone.utc)
    future = [exercise for exercise in pending if exercise.scheduled_at and exercise.scheduled_at > now]
    assert len(future) == 3


def test_espaciado_entre_ejercicios(client: TestClient) -> None:
    _schedule(client, 5, "Primera")
    _schedule(client, 4, "Segunda")
    assert client.post("/v1/cognitive-exercises/tick", headers=HEADERS).json()["asked"] == 1
    assert client.post("/v1/cognitive-exercises/tick", headers=HEADERS).json()["asked"] == 0


def test_cola_vieja_se_descarta(client: TestClient) -> None:
    exercise = _schedule(client, 300, "Muy antigua")
    main.repository.enqueue_voice_reminder(
        main.UUID(exercise["id"]), "Muy antigua", kind="exercise"
    )
    with main.repository.lock:
        old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        main.repository.event_db.execute("UPDATE voice_reminders SET created_at = ?", (old,))
        main.repository.event_db.commit()
    # Simula que ya fue preguntado antes: la cola vieja no debe reenviarse.
    exercise_model = main.repository.cognitive_exercises[main.UUID(exercise["id"])]
    main.repository.cognitive_exercises[exercise_model.id] = exercise_model.model_copy(
        update={"asked_at": datetime.now(timezone.utc)}
    )
    client.post("/v1/cognitive-exercises/tick", headers=HEADERS)
    reminders = client.get("/v1/voice-reminders", headers=HEADERS).json()
    assert all("Muy antigua" != item["message"] for item in reminders)

def test_ejercicio_muy_antiguo_se_reprograma_no_se_pregunta(client: TestClient) -> None:
    exercise = _schedule(client, 3 * 24 * 60, "De hace tres dias")
    assert client.post("/v1/cognitive-exercises/tick", headers=HEADERS).json()["asked"] == 0
    model = main.repository.cognitive_exercises[main.UUID(exercise["id"])]
    assert model.scheduled_at is not None
    assert model.scheduled_at > datetime.now(timezone.utc)