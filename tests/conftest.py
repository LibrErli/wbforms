"""Pin the test suite to the bundled ceur_graph.yaml schema and local data config.

Codegen (wbforms.codegen) builds all Pydantic models at import time from
get_settings().schema_path. A developer's local .env may repoint that at an
alternative schema (e.g. factgrid_besucherbuch.yaml), which would strip the
wbforms classes the tests rely on. We force the canonical schema here,
before any test module imports codegen. The same applies to the local data
search: tests expect the bundled resources/data/local_data.yaml.
"""

import os
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SCHEMA = _ROOT / "src" / "wbforms" / "schema" / "ceur_graph.yaml"
os.environ["WBFORMS_SCHEMA_PATH"] = str(_SCHEMA)
_LOCAL_DATA = _ROOT / "src" / "wbforms" / "resources" / "data" / "local_data.yaml"
os.environ["WBFORMS_LOCAL_DATA_CONFIG"] = str(_LOCAL_DATA)
# Keep the SQLite local data DB out of the package resources: tests that
# touch the local data layer must never create local_data.db next to the
# bundled dumps.
os.environ["WBFORMS_LOCAL_DATA_DB"] = str(Path(tempfile.mkdtemp(prefix="wbforms-test-localdata-")) / "local_data.db")

# Defensive: drop any settings cached before this override took effect.
from wbforms.settings import get_settings  # noqa: E402

get_settings.cache_clear()
