"""KAN-199: los tests nunca deben usar la base de datos real de produccion.

Cada ejecucion de pytest trabaja sobre una base SQLite temporal y un state.json temporal.
Sin esto, los fixtures que vacian contactos/personas borraban la red de cuidados real.
"""

import os
import tempfile
from pathlib import Path

_root = Path(tempfile.mkdtemp(prefix="faro-tests-"))
os.environ["AURA_EVENT_DB"] = str(_root / "events.db")
os.environ["AURA_DATA_FILE"] = str(_root / "state.json")
os.environ.setdefault("AURA_LOCAL_TOKEN", "test-token")


import pytest


@pytest.fixture(autouse=True)
def _base_limpia_por_test(tmp_path, monkeypatch):
    """Cada test arranca con su propia base temporal y sin estado de camara."""
    monkeypatch.setenv("AURA_EVENT_DB", str(tmp_path / "events.db"))
    monkeypatch.setenv("AURA_DATA_FILE", str(tmp_path / "state.json"))
    try:
        import app.main as main
    except Exception:
        yield
        return
    main.repository = main.InMemoryRepository()
    main._CAMERA_LAST_SIGNATURE.update({"signature": None, "at": None})
    main._CAMERA_HAZARD_HISTORY.clear()
    main._camera_hazard_last.clear()
    yield
