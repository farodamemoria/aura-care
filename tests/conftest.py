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
