"""SQLite-backed local data layer: ingest, read access and QID write-back.

Replaces the process-lifetime in-memory XLSX cache that previously lived in
api/frontend.py (`_LOCAL_DATA_SOURCES_CACHE` / `_LOCAL_DATA_CACHE`). Local
data (XLSX dumps registered in the YAML config) is ingested into a SQLite
database at startup; all reads (search, /api/config source list) come from the
DB, and FactGrid QIDs created from a local record are written back into the
DB (`POST /api/local-data/link`) so the link survives restarts.

Startup sync (YAML <-> DB), called from the app lifespan in main.py:

- new source in YAML      -> full ingest, file hash stored
- file hash unchanged     -> nothing to do
- file hash changed       -> re-ingest; existing QID links are saved beforehand
                             and restored via the stable `row_key` (rows whose
                             `row_key` no longer exists lose their link, logged)
- source removed from YAML-> deactivated (`active=0`), links are kept in case
                             the source reappears; searches filter `active=1`

Search semantics deliberately stay a Python `casefold` filter over the raw
row values (parity with the old in-memory search): SQLite `LIKE` is only
ASCII-case-insensitive and would break umlaut search. The query is split on
whitespace and every token must match as a substring in at least one column
(AND, tokens may match in different columns) — see
`api/frontend.py::_local_data_row_matches`. FTS5 is a possible later addition
with different (token-based) semantics.

The database file is the only persistence of the QID links — back it up.
Single-writer assumption: WAL + busy_timeout mitigate concurrent access, but
the deployment stays single-worker.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import openpyxl
import yaml
from pydantic import BaseModel, Field, ValidationError

from wbforms.settings import get_settings

logger = logging.getLogger(__name__)


class LocalDataColumns(BaseModel):
    """Column mapping for one local data source.

    The defaults match the bundled Besucherbuch dump; a source only overrides
    the keys that differ in its `columns:` block of the YAML config.
    """

    label: str = "Label"
    id: str = "Dump_ID"
    qid: str = "FactGrid_QID"
    gnd: str = "GND"
    wikidata: str = "Wikidata_QID"
    name_parts: list[str] = ["Vorname", "Nachname_straight"]
    description: list[str] = ["Lebensdaten", "Beruf", "Wirkungsort", "Datum"]
    format_dates: bool = True


class LocalDataSource(BaseModel):
    """One configured local XLSX data source (one tab in the search card)."""

    id: str
    label: str | dict[str, str]
    path: Path
    columns: LocalDataColumns = Field(default_factory=LocalDataColumns)

    def labels(self) -> dict[str, str]:
        """Normalized label map; a plain string applies to de and en alike."""
        if isinstance(self.label, dict):
            return {str(k): str(v) for k, v in self.label.items()}
        return {"de": self.label, "en": self.label}


_SCHEMA = """
CREATE TABLE IF NOT EXISTS t_dataset (
  id          TEXT PRIMARY KEY,   -- = YAML-source-id (z. B. 'besucherbuch')
  label       JSON,               -- wie aus der YAML (str oder de/en-Map)
  path        TEXT,
  columns     JSON,               -- LocalDataColumns-Mapping der Quelle
  file_hash   TEXT,               -- sha256 der Quelldatei (Re-Ingest-Erkennung)
  active      INTEGER DEFAULT 1,  -- 0 = in YAML nicht mehr vorhanden (deaktiviert)
  ingested_at TEXT
);

CREATE TABLE IF NOT EXISTS t_data (
  id          INTEGER PRIMARY KEY,        -- nur intern, NIEMALS anzeigen/verlinken
  dataset_id  TEXT REFERENCES t_dataset(id),
  row_key     TEXT NOT NULL,              -- stabil: gemappte id-Spalte (Dump_ID),
                                          -- Fallback: Zeilennummer '#<n>'
  data        JSON NOT NULL,              -- komplette Zeile (Spalten je Quelle
                                          -- unterschiedlich → JSON begründet)
  qid         TEXT NULL                   -- zurückgeschriebene FactGrid-QID
);
CREATE INDEX IF NOT EXISTS idx_data_dataset_key ON t_data(dataset_id, row_key);
CREATE INDEX IF NOT EXISTS idx_data_qid ON t_data(qid) WHERE qid IS NOT NULL;
"""


def _db_path(db_path: Path | None) -> Path:
    path = Path(db_path) if db_path is not None else get_settings().local_data_db
    # Allow ~ in the configured path (e.g. ~/wbforms-data/local_data.db).
    return Path(os.path.expanduser(str(path)))


@contextmanager
def connect(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open a connection to the local data DB (schema ensured, WAL, busy_timeout).

    A fresh connection per call keeps the synchronous sqlite3 usage safe inside
    FastAPI's threadpool; WAL persists in the DB file itself.
    """
    path = _db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        conn.executescript(_SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def load_local_data_sources(config_path: Path | None = None) -> list[LocalDataSource]:
    """Parse the configured local data sources from the YAML file.

    Relative `path` values resolve against the config file's directory.
    Sources whose XLSX file is missing are skipped with a warning, so one
    bad entry cannot take down the whole local search.
    """
    config_path = config_path or get_settings().local_data_config
    sources: list[LocalDataSource] = []
    if config_path and config_path.is_file():
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        for entry in raw.get("sources") or []:
            try:
                source = LocalDataSource(**entry)
            except ValidationError as e:
                logger.warning("Ignoring invalid local data source %r: %s", entry, e)
                continue
            if not source.path.is_absolute():
                source.path = (config_path.parent / source.path).resolve()
            if not source.path.is_file():
                logger.warning(
                    "Local data source %r skipped, file not found: %s",
                    source.id,
                    source.path,
                )
                continue
            sources.append(source)
    else:
        logger.warning("Local data config not found: %s — no local data sources", config_path)
    return sources


def read_xlsx_records(path: Path) -> list[dict]:
    """Read one source's XLSX dump as a list of dicts.

    Each record maps the (stripped) column header to the cell value as a
    stripped string; empty cells become "". Fully empty rows are skipped.
    """
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        header = [str(h).strip() if h is not None else "" for h in next(rows)]
        records = []
        for row in rows:
            rec = {
                header[i]: ("" if v is None else str(v).strip())
                for i, v in enumerate(row)
                if i < len(header) and header[i]
            }
            if any(rec.values()):
                records.append(rec)
    finally:
        wb.close()
    return records


def file_hash(path: Path) -> str:
    """sha256 of the source file, used for change detection on startup sync."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def row_key_for(source: LocalDataSource, rec: dict, position: int) -> str:
    """Stable link key of a record: the mapped id column, else '#<position>'.

    Caveat: sources without an id column fall back to row numbers, which can
    shift when the file changes — links may then attach to the wrong row.
    """
    key = (rec.get(source.columns.id) or "").strip()
    return key if key else f"#{position}"


def _ingest_source(
    conn: sqlite3.Connection,
    source: LocalDataSource,
    digest: str,
    restore_qids: dict[str, str] | None = None,
) -> list[str]:
    """Ingest all rows of one source into t_data and upsert its t_dataset row.

    `restore_qids` maps row_key -> qid from a previous ingest; those links win
    over any QID still present in the dump (the DB link is the newer write).
    Returns the row_keys whose saved link could not be restored.
    """
    records = read_xlsx_records(source.path)
    qid_col = source.columns.qid
    seen_keys: set[str] = set()
    for position, rec in enumerate(records, start=1):
        key = row_key_for(source, rec, position)
        seen_keys.add(key)
        qid = (rec.get(qid_col) or "").strip() or None
        if restore_qids and key in restore_qids:
            qid = restore_qids[key]
        data = dict(rec)
        if qid:
            # Mirror the QID into the row JSON so it shows in the FactGrid
            # column of the record view (info modal, detail expander).
            data[qid_col] = qid
        conn.execute(
            "INSERT INTO t_data (dataset_id, row_key, data, qid) VALUES (?, ?, ?, ?)",
            (source.id, key, json.dumps(data, ensure_ascii=False), qid),
        )
    lost = [k for k in (restore_qids or {}) if k not in seen_keys]
    conn.execute(
        """
        INSERT INTO t_dataset (id, label, path, columns, file_hash, active, ingested_at)
        VALUES (?, ?, ?, ?, ?, 1, ?)
        ON CONFLICT(id) DO UPDATE SET
          label=excluded.label, path=excluded.path, columns=excluded.columns,
          file_hash=excluded.file_hash, active=1, ingested_at=excluded.ingested_at
        """,
        (
            source.id,
            json.dumps(source.label, ensure_ascii=False),
            str(source.path),
            source.columns.model_dump_json(),
            digest,
            datetime.now(UTC).isoformat(),
        ),
    )
    return lost


def sync_local_data(
    sources: list[LocalDataSource] | None = None,
    db_path: Path | None = None,
) -> dict:
    """Startup-Abgleich YAML <-> DB (see module docstring for the rules).

    Returns a summary dict with the keys `ingested`, `reingested`, `unchanged`,
    `reactivated`, `deactivated` (lists of source ids) and `lost_links`
    (source id -> list of row_keys that lost their QID link on re-ingest).
    """
    if sources is None:
        sources = load_local_data_sources()
    summary: dict = {
        "ingested": [],
        "reingested": [],
        "unchanged": [],
        "reactivated": [],
        "deactivated": [],
        "lost_links": {},
    }
    with connect(db_path) as conn:
        for source in sources:
            digest = file_hash(source.path)
            row = conn.execute("SELECT file_hash, active FROM t_dataset WHERE id = ?", (source.id,)).fetchone()
            if row is None:
                _ingest_source(conn, source, digest)
                summary["ingested"].append(source.id)
            elif row["file_hash"] == digest:
                if row["active"]:
                    summary["unchanged"].append(source.id)
                else:
                    # Source reappeared in the YAML with an unchanged file:
                    # reactivate, links stored in t_data are still valid.
                    conn.execute(
                        "UPDATE t_dataset SET active = 1, label = ?, path = ?, columns = ? WHERE id = ?",
                        (
                            json.dumps(source.label, ensure_ascii=False),
                            str(source.path),
                            source.columns.model_dump_json(),
                            source.id,
                        ),
                    )
                    summary["reactivated"].append(source.id)
            else:
                # File changed: re-ingest, preserving QID links via row_key.
                saved = {
                    r["row_key"]: r["qid"]
                    for r in conn.execute(
                        "SELECT row_key, qid FROM t_data WHERE dataset_id = ? AND qid IS NOT NULL",
                        (source.id,),
                    )
                }
                conn.execute("DELETE FROM t_data WHERE dataset_id = ?", (source.id,))
                lost = _ingest_source(conn, source, digest, restore_qids=saved)
                if lost:
                    summary["lost_links"][source.id] = lost
                    for key in lost:
                        logger.warning(
                            "Local data source %r: QID link of row %r lost on re-ingest"
                            " (row_key no longer present in the file)",
                            source.id,
                            key,
                        )
                summary["reingested"].append(source.id)

        # Sources no longer present in the YAML: deactivate, keep the links.
        ids = [s.id for s in sources]
        if ids:
            placeholders = ",".join("?" * len(ids))
            deactivated = conn.execute(
                f"SELECT id FROM t_dataset WHERE active = 1 AND id NOT IN ({placeholders})",
                ids,
            ).fetchall()
            conn.execute(
                f"UPDATE t_dataset SET active = 0 WHERE active = 1 AND id NOT IN ({placeholders})",
                ids,
            )
        else:
            deactivated = conn.execute("SELECT id FROM t_dataset WHERE active = 1").fetchall()
            conn.execute("UPDATE t_dataset SET active = 0 WHERE active = 1")
        summary["deactivated"] = [r["id"] for r in deactivated]
    return summary


def _source_from_row(row: sqlite3.Row) -> LocalDataSource:
    return LocalDataSource(
        id=row["id"],
        label=json.loads(row["label"]),
        path=Path(row["path"]),
        columns=LocalDataColumns(**json.loads(row["columns"])),
    )


def list_active_datasets(db_path: Path | None = None) -> list[LocalDataSource]:
    """All active datasets (active=1) as LocalDataSource objects, in ingest order."""
    with connect(db_path) as conn:
        rows = conn.execute("SELECT id, label, path, columns FROM t_dataset WHERE active = 1 ORDER BY rowid").fetchall()
    return [_source_from_row(r) for r in rows]


def get_dataset(dataset_id: str, db_path: Path | None = None) -> LocalDataSource | None:
    """One dataset (active or not) as a LocalDataSource, or None if unknown."""
    with connect(db_path) as conn:
        row = conn.execute("SELECT id, label, path, columns FROM t_dataset WHERE id = ?", (dataset_id,)).fetchone()
    return _source_from_row(row) if row else None


def fetch_rows(dataset_id: str, db_path: Path | None = None) -> list[dict]:
    """All rows of one dataset as dicts {row_key, data, qid}, in ingest order."""
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT row_key, data, qid FROM t_data WHERE dataset_id = ? ORDER BY id",
            (dataset_id,),
        ).fetchall()
    return [{"row_key": r["row_key"], "data": json.loads(r["data"]), "qid": r["qid"]} for r in rows]


def get_row(dataset_id: str, row_key: str, db_path: Path | None = None) -> dict | None:
    """One row as {row_key, data, qid} (raw values, all columns incl. empty
    ones) — the basis for the edit modal. None if dataset or row is unknown."""
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT row_key, data, qid FROM t_data WHERE dataset_id = ? AND row_key = ?",
            (dataset_id, row_key),
        ).fetchone()
    if row is None:
        return None
    return {"row_key": row["row_key"], "data": json.loads(row["data"]), "qid": row["qid"]}


def update_row(
    dataset_id: str,
    row_key: str,
    fields: dict[str, str],
    db_path: Path | None = None,
) -> dict | None:
    """Patch single columns of one row (direct edit in the local data DB).

    `fields` maps column name -> new value; only columns already present in
    the row are accepted (ValueError lists unknown ones). Values are stored as
    stripped strings, like at ingest. The source's qid column stays
    authoritative for t_data.qid: editing it sets, changes or clears the
    FactGrid link. Returns the updated row as {row_key, data, qid}, or None if
    dataset or row does not exist.
    """
    with connect(db_path) as conn:
        ds = conn.execute(
            "SELECT columns FROM t_dataset WHERE id = ?", (dataset_id,)
        ).fetchone()
        if ds is None:
            return None
        qid_col = LocalDataColumns(**json.loads(ds["columns"])).qid
        row = conn.execute(
            "SELECT data, qid FROM t_data WHERE dataset_id = ? AND row_key = ?",
            (dataset_id, row_key),
        ).fetchone()
        if row is None:
            return None
        data = json.loads(row["data"])
        unknown = [k for k in fields if k not in data]
        if unknown:
            raise ValueError(
                f"Unknown column(s) for dataset {dataset_id!r}: {', '.join(sorted(unknown))}"
            )
        for key, value in fields.items():
            data[key] = "" if value is None else str(value).strip()
        # The qid column mirrors t_data.qid; only touch the link when the
        # column exists in the row (it always does once a link was written).
        qid = (data.get(qid_col) or None) if qid_col in data else row["qid"]
        conn.execute(
            "UPDATE t_data SET data = ?, qid = ? WHERE dataset_id = ? AND row_key = ?",
            (json.dumps(data, ensure_ascii=False), qid, dataset_id, row_key),
        )
    return {"row_key": row_key, "data": data, "qid": qid}


def update_link(
    dataset_id: str,
    row_key: str,
    qid: str,
    db_path: Path | None = None,
) -> dict | None:
    """Write a FactGrid QID back to one local data row (the core write-back).

    Sets t_data.qid and mirrors the QID into the row JSON at the source's
    qid column (so it appears in the FactGrid column of the record view).
    Returns the updated row as {row_key, data, qid}, or None if the dataset
    or row does not exist. Linking the same row again overwrites the qid
    (last write wins).
    """
    with connect(db_path) as conn:
        ds = conn.execute("SELECT columns FROM t_dataset WHERE id = ?", (dataset_id,)).fetchone()
        if ds is None:
            return None
        qid_col = LocalDataColumns(**json.loads(ds["columns"])).qid
        # Quoted JSON path key tolerates special characters in column names.
        json_path = "$." + json.dumps(qid_col)
        cur = conn.execute(
            "UPDATE t_data SET qid = ?, data = json_set(data, ?, ?) WHERE dataset_id = ? AND row_key = ?",
            (qid, json_path, qid, dataset_id, row_key),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute(
            "SELECT row_key, data, qid FROM t_data WHERE dataset_id = ? AND row_key = ?",
            (dataset_id, row_key),
        ).fetchone()
    return {"row_key": row["row_key"], "data": json.loads(row["data"]), "qid": row["qid"]}
