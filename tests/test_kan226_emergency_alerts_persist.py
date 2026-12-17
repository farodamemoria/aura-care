"""KAN-226: las alertas de emergencia deben sobrevivir a un reinicio del backend."""

from __future__ import annotations

import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.main as main  # noqa: E402


def test_alert_persists_en_sqlite_y_se_recarga() -> None:
    alert = main.EmergencyAlert(
        id=uuid.uuid4(),
        created_at=datetime.now(timezone.utc),
        delivery_status="sent",
        kind="hazard",
        spoken_message="Prueba KAN-226: alerta persistida",
        explicit_help_request=True,
    )

    main.repository.save_emergency_alert(alert)
    row = main.repository.event_db.execute(
        "SELECT payload_json FROM emergency_alerts WHERE id = ?", (str(alert.id),)
    ).fetchone()
    assert row is not None, "la alerta no se guardo en SQLite"

    # Simula el reinicio: se vacia la memoria y se vuelve a cargar desde la base.
    main.repository.emergency_alerts.pop(alert.id, None)
    main.repository._load_emergency_alerts()

    reloaded = main.repository.emergency_alerts.get(alert.id)
    assert reloaded is not None, "la alerta no se recupero tras el reinicio"
    assert reloaded.spoken_message == "Prueba KAN-226: alerta persistida"

    main.repository.event_db.execute("DELETE FROM emergency_alerts WHERE id = ?", (str(alert.id),))
    main.repository.event_db.commit()
    main.repository.emergency_alerts.pop(alert.id, None)
