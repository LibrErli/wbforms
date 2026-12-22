"""Tests for the SQLite-backed local data layer (wbforms.localdata).

Covers the search endpoint (/api/local-data-search in api/frontend.py), the
startup sync (YAML <-> DB incl. re-ingest with link preservation) and the QID
write-back (POST /api/local-data/link).

The search tests run against a real temporary SQLite DB: each test writes XLSX
dumps + a YAML config into a temp dir, points WBFORMS_LOCAL_DATA_CONFIG /
WBFORMS_LOCAL_DATA_DB at them, runs the startup sync and then calls the
endpoint. This replaces the old in-memory loader patches and doubles as the
parity net for the DB read path (same result shape and search semantics as
the previous in-memory XLSX cache).
"""

import os
import tempfile
import unittest
from pathlib import Path

import openpyxl
import yaml
from fastapi.testclient import TestClient

from wbforms import localdata
from wbforms.api import frontend
from wbforms.settings import get_settings


def _write_xlsx(path, header, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(header)
    for row in rows:
        ws.append(row)
    wb.save(path)


def _rec(**kw):
    """One Besucherbuch-layout record (defaults match the bundled dump)."""
    rec = {
        "Dump_ID": "Tab001",
        "FactGrid_QID": "",
        "Nachname_straight": "da Silva",
        "Vorname": "",
        "Label": "da Silva",
        "Lebensdaten": "",
        "Beruf": "Gesandter",
        "Wirkungsort": "Neapel",
        "Datum": "1753.07.01",
        "GND": "",
        "Wikidata_QID": "",
    }
    rec.update(kw)
    return rec


class LocalDataDBTestBase(unittest.TestCase):
    """Real temp DB: XLSX dumps + YAML config + startup sync per test."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.db_path = tmp / "local_data.db"
        self.config_path = tmp / "local_data.yaml"
        self._entries = []
        # Redirect settings at the temp config/DB; restore the session values
        # (conftest pins the bundled config) afterwards.
        self._old_env = {k: os.environ.get(k) for k in ("WBFORMS_LOCAL_DATA_CONFIG", "WBFORMS_LOCAL_DATA_DB")}
        os.environ["WBFORMS_LOCAL_DATA_CONFIG"] = str(self.config_path)
        os.environ["WBFORMS_LOCAL_DATA_DB"] = str(self.db_path)
        get_settings.cache_clear()
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        get_settings.cache_clear()

    def _add_source(self, source_id, label, records, columns=None):
        """Write an XLSX dump for `records` (list of dicts) and register it."""
        path = Path(self._tmp.name) / f"{source_id}.xlsx"
        header = list(dict.fromkeys(k for rec in records for k in rec))
        _write_xlsx(path, header, [[rec.get(h, "") for h in header] for rec in records])
        entry = {"id": source_id, "label": label, "path": path.name}
        if columns:
            entry["columns"] = columns
        self._entries = [e for e in self._entries if e["id"] != source_id] + [entry]
        self._write_config()
        return path

    def _remove_source(self, source_id):
        self._entries = [e for e in self._entries if e["id"] != source_id]
        self._write_config()

    def _write_config(self):
        self.config_path.write_text(
            yaml.safe_dump({"sources": self._entries}, allow_unicode=True),
            encoding="utf-8",
        )

    def _sync(self):
        return localdata.sync_local_data()

    def _search(self, **kwargs):
        return frontend.local_data_search(**kwargs)

    @staticmethod
    def _group(result, source_id):
        return next(s for s in result["sources"] if s["id"] == source_id)


class TestLocalDataSearch(LocalDataDBTestBase):
    """Single-source behaviour (defaults = Besucherbuch column layout)."""

    def _setup_source(self, records):
        self._add_source("besucherbuch", "Besucherbuch", records)
        self._sync()

    def test_substring_match_across_all_columns_case_insensitive(self):
        self._setup_source(
            [
                _rec(Dump_ID="Tab001", Label="da Silva", Beruf="Gesandter"),
                _rec(Dump_ID="Tab002", Label="August Fryderyk Moszynski", FactGrid_QID="Q101028", Beruf="Architekt"),
                _rec(Dump_ID="Tab003", Label="Thomas Gundakar von Sternberg", Wirkungsort="Wien", Beruf="Reichshofrat"),
            ]
        )
        # matches the Beruf column of Tab001
        result = self._search(q="gesandter", limit=50)
        group = self._group(result, "besucherbuch")
        self.assertEqual(group["totalhits"], 1)
        self.assertEqual(group["results"][0]["id"], "Tab001")
        self.assertEqual(result["totalhits"], 1)
        # matches the Label column of Tab002, any casing
        result = self._search(q="MOSZYNSKI", limit=50)
        self.assertEqual([r["id"] for r in self._group(result, "besucherbuch")["results"]], ["Tab002"])
        # matches the Wirkungsort column of Tab003
        result = self._search(q="wien", limit=50)
        self.assertEqual([r["id"] for r in self._group(result, "besucherbuch")["results"]], ["Tab003"])
        # umlaut search keeps working (casefold parity, not ASCII-only LIKE)
        result = self._search(q="ÜBER", limit=50)
        self.assertEqual(self._group(result, "besucherbuch")["totalhits"], 0)
        self._add_source("besucherbuch", "Besucherbuch", [_rec(Dump_ID="Tab004", Label="Überlinger")])
        self._sync()
        result = self._search(q="über", limit=50)
        self.assertEqual([r["id"] for r in self._group(result, "besucherbuch")["results"]], ["Tab004"])
        # no match anywhere: the source group stays present but empty
        result = self._search(q="xyz", limit=50)
        group = self._group(result, "besucherbuch")
        self.assertEqual(group["results"], [])
        self.assertEqual(group["totalhits"], 0)
        self.assertEqual(result["totalhits"], 0)

    def test_result_shape_label_qid_description(self):
        self._setup_source(
            [
                _rec(
                    Dump_ID="Tab002",
                    Label="August Fryderyk Moszynski",
                    FactGrid_QID="Q101028",
                    Lebensdaten="1731 Dresden - 1786 Padua",
                    Beruf="Architekt, Truchsess",
                    Wirkungsort="Dresden u.a.",
                    Datum="1753.07.01",
                    GND="122932870",
                ),
                _rec(Dump_ID="Tab001", Label="da Silva", FactGrid_QID=""),
            ]
        )
        result = self._search(q="a", limit=50)
        by_id = {r["id"]: r for r in self._group(result, "besucherbuch")["results"]}

        r = by_id["Tab002"]
        self.assertEqual(r["label"], "August Fryderyk Moszynski")
        self.assertEqual(r["qid"], "Q101028")
        self.assertEqual(r["source"], "besucherbuch")
        # link context for the write-back travels with each record
        self.assertEqual(r["dataset_id"], "besucherbuch")
        self.assertEqual(r["row_key"], "Tab002")
        self.assertEqual(
            r["description"],
            "1731 Dresden - 1786 Padua · Architekt, Truchsess · Dresden u.a. · 01.07.1753",
        )
        self.assertEqual(r["gnd"], "122932870")

        # empty FactGrid_QID becomes None so the frontend offers a Search button
        r = by_id["Tab001"]
        self.assertIsNone(r["qid"])
        self.assertEqual(r["description"], "Gesandter · Neapel · 01.07.1753")
        self.assertIsNone(r["gnd"])

    def test_fields_carry_the_full_row_for_the_info_modal(self):
        self._setup_source(
            [
                _rec(
                    Dump_ID="Tab002",
                    Label="August Fryderyk Moszynski",
                    FactGrid_QID="Q101028",
                    Lebensdaten="1731 Dresden - 1786 Padua",
                    GND="122932870",
                    Anmerkung="Herausgeber von Wochenschriften",
                )
            ]
        )
        result = self._search(q="Moszynski", limit=50)
        fields = self._group(result, "besucherbuch")["results"][0]["fields"]
        # all non-empty columns are present, empty ones are omitted
        self.assertEqual(fields["Label"], "August Fryderyk Moszynski")
        self.assertEqual(fields["FactGrid_QID"], "Q101028")
        self.assertEqual(fields["Anmerkung"], "Herausgeber von Wochenschriften")
        self.assertEqual(fields["GND"], "122932870")
        self.assertNotIn("Wikidata_QID", fields)  # empty in _rec default
        self.assertNotIn("Vorname", fields)

    def test_dates_are_displayed_as_dd_mm_yyyy(self):
        self._setup_source(
            [
                _rec(
                    Dump_ID="Tab001",
                    Label="da Silva",
                    Datum="1753.07.23-1753.07.30",
                    Lebensdaten="1731.05.02 Dresden - 1786 Padua",
                    Anmerkung="Kein Datum",
                )
            ]
        )
        result = self._search(q="da Silva", limit=50)
        r = self._group(result, "besucherbuch")["results"][0]
        # date ranges and single dates are converted, zero-padded
        self.assertEqual(r["fields"]["Datum"], "23.07.1753-30.07.1753")
        self.assertEqual(r["fields"]["Lebensdaten"], "02.05.1731 Dresden - 1786 Padua")
        self.assertIn("23.07.1753-30.07.1753", r["description"])
        # values without a yyyy.mm.dd fragment stay untouched
        self.assertEqual(r["fields"]["Anmerkung"], "Kein Datum")
        self.assertEqual(r["fields"]["Label"], "da Silva")
        # searching still matches the raw dump format (yyyy.mm.dd)
        result = self._search(q="1753.07.23", limit=50)
        self.assertEqual(self._group(result, "besucherbuch")["totalhits"], 1)

    def test_label_fallback_to_vorname_nachname(self):
        self._setup_source([_rec(Dump_ID="Tab009", Label="", Vorname="Francisco", Nachname_straight="d'Estacheria")])
        result = self._search(q="Francisco", limit=50)
        self.assertEqual(
            self._group(result, "besucherbuch")["results"][0]["label"],
            "Francisco d'Estacheria",
        )

    def test_row_key_fallback_to_row_number_without_id_column(self):
        # source whose records lack the mapped id column entirely
        self._add_source(
            "noid",
            "No ID",
            [{"Label": "Alice"}, {"Label": "Bob"}],
            columns={"id": "Nr"},
        )
        self._sync()
        result = self._search(q="", limit=50)
        group = self._group(result, "noid")
        self.assertEqual([r["id"] for r in group["results"]], ["#1", "#2"])
        self.assertEqual([r["row_key"] for r in group["results"]], ["#1", "#2"])

    def test_multi_token_query_and_semantics(self):
        """Whitespace-split tokens must ALL match (substring, any column)."""
        self._setup_source(
            [
                _rec(
                    Dump_ID="Tab065",
                    Label="Just. A. Wustemann",
                    Vorname="Just. A.?",
                    Nachname_straight="Wustemann",
                ),
                _rec(Dump_ID="Tab001", Label="da Silva"),
                _rec(Dump_ID="Tab002", Label="August Fryderyk Moszynski"),
            ]
        )
        # "just wustemann" is no substring of "just. a. wustemann", but both
        # tokens match individually -> hit (the reported search problem)
        result = self._search(q="Just Wustemann", limit=50)
        group = self._group(result, "besucherbuch")
        self.assertEqual([r["id"] for r in group["results"]], ["Tab065"])
        # case-insensitive per token
        result = self._search(q="JUST WUSTEMANN", limit=50)
        self.assertEqual([r["id"] for r in self._group(result, "besucherbuch")["results"]], ["Tab065"])
        # AND, not OR: no row contains both tokens
        result = self._search(q="Just Moszynski", limit=50)
        self.assertEqual(self._group(result, "besucherbuch")["totalhits"], 0)
        # single-token substring behaviour is unchanged
        result = self._search(q="Wusteman", limit=50)
        self.assertEqual([r["id"] for r in self._group(result, "besucherbuch")["results"]], ["Tab065"])

    def test_multi_token_query_tokens_may_match_in_different_columns(self):
        self._setup_source(
            [_rec(Dump_ID="Tab009", Label="", Vorname="Francisco", Nachname_straight="d'Estacheria")]
        )
        # no single column contains both tokens; Vorname + Nachname_straight do
        result = self._search(q="Francisco Estacheria", limit=50)
        group = self._group(result, "besucherbuch")
        self.assertEqual([r["id"] for r in group["results"]], ["Tab009"])

    def test_limit_caps_results_but_totalhits_reports_all(self):
        self._setup_source([_rec(Dump_ID=f"Tab{i:03d}", Label=f"Person {i}") for i in range(1, 6)])
        result = self._search(q="Person", limit=2)
        group = self._group(result, "besucherbuch")
        self.assertEqual(len(group["results"]), 2)
        self.assertEqual(group["totalhits"], 5)

    def test_empty_query_lists_all_records(self):
        self._setup_source(
            [
                _rec(Dump_ID="Tab001", Label="da Silva"),
                _rec(Dump_ID="Tab002", Label="August Fryderyk Moszynski"),
            ]
        )
        # empty query means "no filter": every record of the dump is listed
        result = self._search(q="", limit=50)
        group = self._group(result, "besucherbuch")
        self.assertEqual(group["totalhits"], 2)
        self.assertEqual([r["id"] for r in group["results"]], ["Tab001", "Tab002"])
        # the limit still caps the returned results
        result = self._search(q="", limit=1)
        self.assertEqual(len(self._group(result, "besucherbuch")["results"]), 1)
        self.assertEqual(self._group(result, "besucherbuch")["totalhits"], 2)


class TestMultiSource(LocalDataDBTestBase):
    """One search runs across all sources; results are grouped per source."""

    def _setup_sources(self):
        self._add_source(
            "besucherbuch",
            {"de": "Besucherbuch", "en": "Visitor books"},
            [
                _rec(Dump_ID="Tab001", Label="da Silva", Beruf="Gesandter"),
                _rec(Dump_ID="Tab002", Label="August Fryderyk Moszynski", Nachname_straight="Moszynski"),
            ],
        )
        self._add_source(
            "gaestebuch",
            "Gästebuch",
            [
                _rec(Dump_ID="G001", Label="da Silva", Beruf="Kaufmann"),
                _rec(Dump_ID="G002", Label="Johann Sebastian Bach", Nachname_straight="Bach"),
            ],
        )
        self._sync()

    def test_results_grouped_per_source(self):
        self._setup_sources()
        result = self._search(q="da Silva", limit=50)
        self.assertEqual([s["id"] for s in result["sources"]], ["besucherbuch", "gaestebuch"])
        bb = self._group(result, "besucherbuch")
        gb = self._group(result, "gaestebuch")
        self.assertEqual(bb["totalhits"], 1)
        self.assertEqual(gb["totalhits"], 1)
        self.assertEqual(bb["results"][0]["source"], "besucherbuch")
        self.assertEqual(gb["results"][0]["source"], "gaestebuch")
        self.assertEqual(bb["results"][0]["description"], "Gesandter · Neapel · 01.07.1753")
        self.assertEqual(gb["results"][0]["description"], "Kaufmann · Neapel · 01.07.1753")
        self.assertEqual(result["totalhits"], 2)

    def test_source_without_matches_stays_present_and_empty(self):
        self._setup_sources()
        result = self._search(q="Bach", limit=50)
        bb = self._group(result, "besucherbuch")
        gb = self._group(result, "gaestebuch")
        self.assertEqual(bb["results"], [])
        self.assertEqual(bb["totalhits"], 0)
        self.assertEqual(gb["totalhits"], 1)
        self.assertEqual(result["totalhits"], 1)

    def test_limit_applies_per_source(self):
        self._setup_sources()
        # both sources have exactly one match each; raise the record count
        self._add_source(
            "besucherbuch",
            {"de": "Besucherbuch", "en": "Visitor books"},
            [
                _rec(Dump_ID="Tab001", Label="da Silva", Beruf="Gesandter"),
                _rec(Dump_ID="Tab002", Label="August Fryderyk Moszynski", Nachname_straight="Moszynski"),
                _rec(Dump_ID="Tab003", Label="da Silva Jr.", Nachname_straight=""),
            ],
        )
        self._sync()
        result = self._search(q="da Silva", limit=1)
        self.assertEqual(len(self._group(result, "besucherbuch")["results"]), 1)
        self.assertEqual(self._group(result, "besucherbuch")["totalhits"], 2)
        self.assertEqual(len(self._group(result, "gaestebuch")["results"]), 1)
        self.assertEqual(result["totalhits"], 3)

    def test_labels_are_returned_per_source(self):
        self._setup_sources()
        result = self._search(q="Bach", limit=50)
        bb = self._group(result, "besucherbuch")
        gb = self._group(result, "gaestebuch")
        self.assertEqual(bb["labels"], {"de": "Besucherbuch", "en": "Visitor books"})
        # a plain string label applies to de and en alike
        self.assertEqual(gb["labels"], {"de": "Gästebuch", "en": "Gästebuch"})

    def test_no_sources_configured(self):
        self._write_config()
        self._sync()
        result = self._search(q="da Silva", limit=50)
        self.assertEqual(result, {"sources": [], "totalhits": 0})


class TestColumnMapping(LocalDataDBTestBase):
    """Sources with deviating column layouts override the defaults."""

    def test_full_column_override(self):
        self._add_source(
            "custom",
            "Custom",
            [
                {
                    "Nr": "1",
                    "Name": "Alice Example",
                    "QID": "Q5",
                    "GND_Nr": "123",
                    "WD": "Q42",
                    "Ort": "1753.07.01 Dresden",
                    "Extra": "roh",
                }
            ],
            columns={
                "label": "Name",
                "id": "Nr",
                "qid": "QID",
                "gnd": "GND_Nr",
                "wikidata": "WD",
                "name_parts": [],
                "description": ["Ort"],
                "format_dates": False,
            },
        )
        self._sync()
        result = self._search(q="Alice", limit=50)
        r = self._group(result, "custom")["results"][0]
        self.assertEqual(r["id"], "1")
        self.assertEqual(r["label"], "Alice Example")
        self.assertEqual(r["qid"], "Q5")
        self.assertEqual(r["gnd"], "123")
        self.assertEqual(r["wikidata"], "Q42")
        # format_dates=False: raw values stay untouched
        self.assertEqual(r["description"], "1753.07.01 Dresden")
        self.assertEqual(r["fields"]["Ort"], "1753.07.01 Dresden")
        self.assertEqual(r["fields"]["Extra"], "roh")

    def test_partial_override_merges_with_defaults(self):
        self._add_source(
            "custom",
            "Custom",
            [
                {
                    "Dump_ID": "Tab001",
                    "Name": "Alice Example",
                    "FactGrid_QID": "Q5",
                    "Beruf": "Gesandter",
                }
            ],
            columns={"label": "Name"},
        )
        self._sync()
        result = self._search(q="Alice", limit=50)
        r = self._group(result, "custom")["results"][0]
        # overridden label column, default qid/id/description columns
        self.assertEqual(r["label"], "Alice Example")
        self.assertEqual(r["qid"], "Q5")
        self.assertEqual(r["id"], "Tab001")
        self.assertEqual(r["description"], "Gesandter")

    def test_default_columns_match_bundled_dump_layout(self):
        cols = localdata.LocalDataColumns()
        self.assertEqual(cols.label, "Label")
        self.assertEqual(cols.id, "Dump_ID")
        self.assertEqual(cols.qid, "FactGrid_QID")
        self.assertEqual(cols.gnd, "GND")
        self.assertEqual(cols.wikidata, "Wikidata_QID")
        self.assertEqual(cols.name_parts, ["Vorname", "Nachname_straight"])
        self.assertEqual(cols.description, ["Lebensdaten", "Beruf", "Wirkungsort", "Datum"])
        self.assertTrue(cols.format_dates)


class TestConfigLoading(unittest.TestCase):
    """YAML config parsing: relative paths, missing files, invalid entries."""

    def test_default_config_registers_bundled_dumps(self):
        sources = localdata.load_local_data_sources()
        self.assertEqual([s.id for s in sources], ["besucherbuch", "foobar"])
        by_id = {s.id: s for s in sources}
        src = by_id["besucherbuch"]
        self.assertEqual(src.path.name, "Besucherbuch.xlsx")
        self.assertTrue(src.path.is_file(), f"bundled dump not found at {src.path}")
        self.assertEqual(src.labels(), {"de": "Besucherbuch", "en": "Visitor books"})
        # second bundled source: the FooBar dummy copy (same column layout)
        fb = by_id["foobar"]
        self.assertEqual(fb.path.name, "FooBar.xlsx")
        self.assertTrue(fb.path.is_file(), f"bundled dummy dump not found at {fb.path}")
        self.assertEqual(fb.labels(), {"de": "FooBar (Dummy)", "en": "FooBar (dummy)"})
        self.assertEqual(fb.columns, localdata.LocalDataColumns())  # defaults apply

    def test_relative_paths_resolve_against_config_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _write_xlsx(tmp / "data.xlsx", ["Name", "Ort"], [["Alice", "Dresden"]])
            cfg = tmp / "local_data.yaml"
            cfg.write_text(
                "sources:\n"
                "  - id: custom\n"
                "    label: Custom\n"
                "    path: data.xlsx\n"
                "    columns:\n"
                "      label: Name\n"
                "      description: [Ort]\n",
                encoding="utf-8",
            )
            sources = localdata.load_local_data_sources(cfg)
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0].path, (tmp / "data.xlsx").resolve())
            self.assertEqual(sources[0].columns.label, "Name")
            self.assertEqual(sources[0].columns.description, ["Ort"])
            # untouched keys keep their defaults
            self.assertEqual(sources[0].columns.qid, "FactGrid_QID")

    def test_missing_xlsx_and_invalid_entries_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _write_xlsx(tmp / "ok.xlsx", ["Label"], [["Alice"]])
            cfg = tmp / "local_data.yaml"
            cfg.write_text(
                "sources:\n"
                "  - id: missing\n"
                "    label: Missing\n"
                "    path: nope.xlsx\n"
                "  - label: No id given\n"
                "    path: ok.xlsx\n"
                "  - id: ok\n"
                "    label: Ok\n"
                "    path: ok.xlsx\n",
                encoding="utf-8",
            )
            sources = localdata.load_local_data_sources(cfg)
            self.assertEqual([s.id for s in sources], ["ok"])

    def test_empty_sources_disables_local_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "local_data.yaml"
            cfg.write_text("sources: []\n", encoding="utf-8")
            self.assertEqual(localdata.load_local_data_sources(cfg), [])

    def test_missing_config_file_yields_no_sources(self):
        self.assertEqual(localdata.load_local_data_sources(Path("/nonexistent/local_data.yaml")), [])


class TestStartupSync(LocalDataDBTestBase):
    """Startup-Abgleich YAML <-> DB: ingest, re-ingest with link preservation,
    deactivation of removed sources."""

    def test_initial_ingest_then_unchanged(self):
        self._add_source("besucherbuch", "Besucherbuch", [_rec(Dump_ID="Tab001")])
        summary = self._sync()
        self.assertEqual(summary["ingested"], ["besucherbuch"])
        self.assertEqual(summary["reingested"], [])
        rows = localdata.fetch_rows("besucherbuch")
        self.assertEqual([r["row_key"] for r in rows], ["Tab001"])
        # second sync with unchanged file: nothing to do
        summary = self._sync()
        self.assertEqual(summary["unchanged"], ["besucherbuch"])
        self.assertEqual(summary["ingested"], [])
        self.assertEqual(summary["reingested"], [])

    def test_reingest_preserves_qid_links_via_row_key(self):
        path = self._add_source(
            "besucherbuch",
            "Besucherbuch",
            [_rec(Dump_ID="Tab001", Label="da Silva"), _rec(Dump_ID="Tab002", Label="Moszynski")],
        )
        self._sync()
        localdata.update_link("besucherbuch", "Tab001", "Q999")

        # file changes: same row keys, new content, one extra row
        _write_xlsx(
            path,
            ["Dump_ID", "Label"],
            [["Tab001", "da Silva (neu)"], ["Tab002", "Moszynski"], ["Tab003", "Neu"]],
        )
        summary = self._sync()
        self.assertEqual(summary["reingested"], ["besucherbuch"])
        self.assertEqual(summary["lost_links"], {})

        rows = {r["row_key"]: r for r in localdata.fetch_rows("besucherbuch")}
        # the written-back link survives the re-ingest ...
        self.assertEqual(rows["Tab001"]["qid"], "Q999")
        # ... and is mirrored into the row JSON (FactGrid column of the view)
        self.assertEqual(rows["Tab001"]["data"]["FactGrid_QID"], "Q999")
        self.assertEqual(rows["Tab001"]["data"]["Label"], "da Silva (neu)")
        # untouched rows keep their dump state
        self.assertIsNone(rows["Tab002"]["qid"])
        self.assertIsNone(rows["Tab003"]["qid"])

        # and the search shows the link
        result = self._search(q="da Silva", limit=50)
        r = self._group(result, "besucherbuch")["results"][0]
        self.assertEqual(r["qid"], "Q999")
        self.assertEqual(r["fields"]["FactGrid_QID"], "Q999")

    def test_reingest_lost_link_is_reported(self):
        path = self._add_source("besucherbuch", "Besucherbuch", [_rec(Dump_ID="Tab001"), _rec(Dump_ID="Tab002")])
        self._sync()
        localdata.update_link("besucherbuch", "Tab002", "Q777")

        # Tab002 disappears from the file
        _write_xlsx(path, ["Dump_ID", "Label"], [["Tab001", "da Silva"]])
        with self.assertLogs("wbforms.localdata", level="WARNING") as logs:
            summary = self._sync()
        self.assertEqual(summary["lost_links"], {"besucherbuch": ["Tab002"]})
        self.assertTrue(any("Tab002" in line for line in logs.output))
        rows = {r["row_key"]: r for r in localdata.fetch_rows("besucherbuch")}
        self.assertNotIn("Tab002", rows)

    def test_removed_source_is_deactivated_and_reactivated_with_links(self):
        self._add_source("besucherbuch", "Besucherbuch", [_rec(Dump_ID="Tab001")])
        self._add_source("gaestebuch", "Gästebuch", [_rec(Dump_ID="G001")])
        self._sync()
        localdata.update_link("gaestebuch", "G001", "Q555")

        # source removed from the YAML: deactivated, not deleted
        self._remove_source("gaestebuch")
        summary = self._sync()
        self.assertEqual(summary["deactivated"], ["gaestebuch"])
        result = self._search(q="", limit=50)
        self.assertEqual([s["id"] for s in result["sources"]], ["besucherbuch"])
        # links are kept in the DB
        rows = localdata.fetch_rows("gaestebuch")
        self.assertEqual(rows[0]["qid"], "Q555")

        # source reappears with the same file: reactivated, link intact
        self._add_source("gaestebuch", "Gästebuch", [_rec(Dump_ID="G001")])
        summary = self._sync()
        self.assertEqual(summary["reactivated"], ["gaestebuch"])
        result = self._search(q="", limit=50)
        self.assertEqual([s["id"] for s in result["sources"]], ["besucherbuch", "gaestebuch"])
        gb = self._group(result, "gaestebuch")
        self.assertEqual(gb["results"][0]["qid"], "Q555")

    def test_removed_source_with_changed_file_reingests_on_return(self):
        path = self._add_source("gaestebuch", "Gästebuch", [_rec(Dump_ID="G001")])
        self._sync()
        localdata.update_link("gaestebuch", "G001", "Q555")
        self._remove_source("gaestebuch")
        self._sync()
        # file changes while the source is absent from the YAML
        _write_xlsx(path, ["Dump_ID", "Label"], [["G001", "Neu"], ["G002", "Zweit"]])
        self._add_source("gaestebuch", "Gästebuch", [_rec(Dump_ID="G001"), _rec(Dump_ID="G002")])
        summary = self._sync()
        self.assertEqual(summary["reingested"], ["gaestebuch"])
        rows = {r["row_key"]: r for r in localdata.fetch_rows("gaestebuch")}
        self.assertEqual(rows["G001"]["qid"], "Q555")
        self.assertIsNone(rows["G002"]["qid"])


class TestLinkWriteBack(LocalDataDBTestBase):
    """update_link(): QID write-back into t_data (column + row JSON)."""

    def _setup_source(self):
        self._add_source("besucherbuch", "Besucherbuch", [_rec(Dump_ID="Tab001")])
        self._sync()

    def test_update_link_sets_qid_column_and_row_json(self):
        self._setup_source()
        updated = localdata.update_link("besucherbuch", "Tab001", "Q123")
        self.assertEqual(updated["qid"], "Q123")
        self.assertEqual(updated["row_key"], "Tab001")
        self.assertEqual(updated["data"]["FactGrid_QID"], "Q123")
        row = localdata.fetch_rows("besucherbuch")[0]
        self.assertEqual(row["qid"], "Q123")
        self.assertEqual(row["data"]["FactGrid_QID"], "Q123")

    def test_update_link_unknown_dataset_or_row_returns_none(self):
        self._setup_source()
        self.assertIsNone(localdata.update_link("nope", "Tab001", "Q123"))
        self.assertIsNone(localdata.update_link("besucherbuch", "Tab999", "Q123"))

    def test_relink_overwrites_qid(self):
        self._setup_source()
        localdata.update_link("besucherbuch", "Tab001", "Q123")
        localdata.update_link("besucherbuch", "Tab001", "Q456")
        row = localdata.fetch_rows("besucherbuch")[0]
        self.assertEqual(row["qid"], "Q456")
        self.assertEqual(row["data"]["FactGrid_QID"], "Q456")

    def test_update_link_uses_the_sources_qid_column(self):
        self._add_source(
            "custom",
            "Custom",
            [{"Nr": "1", "Name": "Alice", "QID": ""}],
            columns={"label": "Name", "id": "Nr", "qid": "QID"},
        )
        self._sync()
        localdata.update_link("custom", "1", "Q5")
        row = localdata.fetch_rows("custom")[0]
        self.assertEqual(row["qid"], "Q5")
        self.assertEqual(row["data"]["QID"], "Q5")


class TestLocalDataLinkEndpoint(LocalDataDBTestBase):
    """POST /api/local-data/link: auth, 404s, updated record in result shape."""

    @classmethod
    def setUpClass(cls):
        from wbforms.main import app

        cls.client = TestClient(app)

    def setUp(self):
        super().setUp()
        from wbforms.api import auth as api_auth

        self._token = "local-data-test-token"
        api_auth.users_db[self._token] = object()
        self.addCleanup(api_auth.users_db.pop, self._token, None)
        self._add_source("besucherbuch", "Besucherbuch", [_rec(Dump_ID="Tab001")])
        self._sync()

    def _post(self, payload, with_auth=True):
        headers = {"Authorization": f"Bearer {self._token}"} if with_auth else {}
        return self.client.post("/api/local-data/link", json=payload, headers=headers)

    def test_requires_authentication(self):
        resp = self._post(
            {"dataset_id": "besucherbuch", "row_key": "Tab001", "qid": "Q123"},
            with_auth=False,
        )
        self.assertEqual(resp.status_code, 401)

    def test_link_returns_updated_record_in_search_result_shape(self):
        resp = self._post({"dataset_id": "besucherbuch", "row_key": "Tab001", "qid": "Q123"})
        self.assertEqual(resp.status_code, 200)
        r = resp.json()
        self.assertEqual(r["id"], "Tab001")
        self.assertEqual(r["row_key"], "Tab001")
        self.assertEqual(r["dataset_id"], "besucherbuch")
        self.assertEqual(r["source"], "besucherbuch")
        self.assertEqual(r["qid"], "Q123")
        self.assertEqual(r["fields"]["FactGrid_QID"], "Q123")
        # and the next search shows the link (restart-fest via the DB)
        result = self._search(q="", limit=50)
        self.assertEqual(self._group(result, "besucherbuch")["results"][0]["qid"], "Q123")

    def test_link_unknown_row_returns_404(self):
        resp = self._post({"dataset_id": "besucherbuch", "row_key": "Tab999", "qid": "Q123"})
        self.assertEqual(resp.status_code, 404)

    def test_link_unknown_dataset_returns_404(self):
        resp = self._post({"dataset_id": "nope", "row_key": "Tab001", "qid": "Q123"})
        self.assertEqual(resp.status_code, 404)


class TestRowEdit(LocalDataDBTestBase):
    """get_row()/update_row(): direct edit of single local data rows."""

    def _setup_source(self):
        self._add_source(
            "besucherbuch",
            "Besucherbuch",
            [_rec(Dump_ID="Tab001", Label="da Silva", FactGrid_QID="")],
        )
        self._sync()

    def test_get_row_returns_raw_values_incl_empty_columns(self):
        self._setup_source()
        row = localdata.get_row("besucherbuch", "Tab001")
        self.assertEqual(row["row_key"], "Tab001")
        self.assertIsNone(row["qid"])
        # raw dump format, not display-formatted; empty columns are present
        self.assertEqual(row["data"]["Datum"], "1753.07.01")
        self.assertEqual(row["data"]["FactGrid_QID"], "")
        self.assertIn("Vorname", row["data"])
        self.assertIsNone(localdata.get_row("besucherbuch", "Tab999"))
        self.assertIsNone(localdata.get_row("nope", "Tab001"))

    def test_update_row_patches_and_strips_values(self):
        self._setup_source()
        updated = localdata.update_row(
            "besucherbuch", "Tab001", {"Label": "  da Silva Jr.  ", "Beruf": "Kaufmann"}
        )
        self.assertEqual(updated["data"]["Label"], "da Silva Jr.")
        self.assertEqual(updated["data"]["Beruf"], "Kaufmann")
        # untouched columns keep their values
        self.assertEqual(updated["data"]["Wirkungsort"], "Neapel")
        row = localdata.get_row("besucherbuch", "Tab001")
        self.assertEqual(row["data"]["Label"], "da Silva Jr.")

    def test_update_row_rejects_unknown_columns(self):
        self._setup_source()
        with self.assertRaises(ValueError):
            localdata.update_row("besucherbuch", "Tab001", {"NoSuchColumn": "x"})

    def test_update_row_unknown_dataset_or_row_returns_none(self):
        self._setup_source()
        self.assertIsNone(localdata.update_row("nope", "Tab001", {"Label": "x"}))
        self.assertIsNone(localdata.update_row("besucherbuch", "Tab999", {"Label": "x"}))

    def test_update_row_qid_column_sets_changes_and_clears_the_link(self):
        self._setup_source()
        # set the link by editing the qid column
        updated = localdata.update_row("besucherbuch", "Tab001", {"FactGrid_QID": "Q123"})
        self.assertEqual(updated["qid"], "Q123")
        self.assertEqual(localdata.get_row("besucherbuch", "Tab001")["qid"], "Q123")
        # change it
        updated = localdata.update_row("besucherbuch", "Tab001", {"FactGrid_QID": "Q456"})
        self.assertEqual(updated["qid"], "Q456")
        # clear it (empty value removes the link)
        updated = localdata.update_row("besucherbuch", "Tab001", {"FactGrid_QID": ""})
        self.assertIsNone(updated["qid"])
        self.assertIsNone(localdata.get_row("besucherbuch", "Tab001")["qid"])

    def test_update_row_keeps_link_when_editing_other_columns(self):
        self._setup_source()
        localdata.update_link("besucherbuch", "Tab001", "Q123")
        updated = localdata.update_row("besucherbuch", "Tab001", {"Beruf": "Neu"})
        self.assertEqual(updated["qid"], "Q123")
        self.assertEqual(updated["data"]["FactGrid_QID"], "Q123")


class TestLocalDataRowEndpoint(LocalDataDBTestBase):
    """GET/PATCH /api/local-data/row: raw read, authenticated direct edit."""

    @classmethod
    def setUpClass(cls):
        from wbforms.main import app

        cls.client = TestClient(app)

    def setUp(self):
        super().setUp()
        from wbforms.api import auth as api_auth

        self._token = "local-data-row-test-token"
        api_auth.users_db[self._token] = object()
        self.addCleanup(api_auth.users_db.pop, self._token, None)
        self._add_source(
            "besucherbuch",
            "Besucherbuch",
            [_rec(Dump_ID="Tab001", Label="da Silva", FactGrid_QID="")],
        )
        self._sync()

    def _patch(self, payload, with_auth=True):
        headers = {"Authorization": f"Bearer {self._token}"} if with_auth else {}
        return self.client.patch("/api/local-data/row", json=payload, headers=headers)

    def test_get_row_returns_raw_fields(self):
        resp = self.client.get(
            "/api/local-data/row", params={"dataset_id": "besucherbuch", "row_key": "Tab001"}
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["dataset_id"], "besucherbuch")
        self.assertEqual(body["row_key"], "Tab001")
        self.assertIsNone(body["qid"])
        self.assertEqual(body["fields"]["Datum"], "1753.07.01")  # raw, not formatted
        self.assertEqual(body["fields"]["FactGrid_QID"], "")  # empty columns included

    def test_get_row_unknown_returns_404(self):
        resp = self.client.get(
            "/api/local-data/row", params={"dataset_id": "besucherbuch", "row_key": "Tab999"}
        )
        self.assertEqual(resp.status_code, 404)

    def test_patch_requires_authentication(self):
        resp = self._patch(
            {"dataset_id": "besucherbuch", "row_key": "Tab001", "fields": {"Label": "x"}},
            with_auth=False,
        )
        self.assertEqual(resp.status_code, 401)

    def test_patch_updates_row_and_search_reflects_it(self):
        resp = self._patch(
            {
                "dataset_id": "besucherbuch",
                "row_key": "Tab001",
                "fields": {"Label": "da Silva Jr.", "FactGrid_QID": "Q123"},
            }
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["qid"], "Q123")
        self.assertEqual(body["fields"]["Label"], "da Silva Jr.")
        # the search now shows the edited values and the link
        result = self._search(q="", limit=50)
        r = self._group(result, "besucherbuch")["results"][0]
        self.assertEqual(r["label"], "da Silva Jr.")
        self.assertEqual(r["qid"], "Q123")

    def test_patch_unknown_column_returns_400(self):
        resp = self._patch(
            {
                "dataset_id": "besucherbuch",
                "row_key": "Tab001",
                "fields": {"NoSuchColumn": "x"},
            }
        )
        self.assertEqual(resp.status_code, 400)

    def test_patch_unknown_row_returns_404(self):
        resp = self._patch(
            {"dataset_id": "besucherbuch", "row_key": "Tab999", "fields": {"Label": "x"}}
        )
        self.assertEqual(resp.status_code, 404)


class TestLocalDataSearchRealDump(unittest.TestCase):
    """Integration test against the bundled local_data.yaml + Besucherbuch.xlsx
    + FooBar.xlsx (dummy second source), ingested into a temp DB."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._old_db = os.environ.get("WBFORMS_LOCAL_DATA_DB")
        os.environ["WBFORMS_LOCAL_DATA_DB"] = str(Path(self._tmp.name) / "local_data.db")
        get_settings.cache_clear()
        self.addCleanup(self._restore_db_env)
        # bundled config comes from the conftest-pinned WBFORMS_LOCAL_DATA_CONFIG
        self.summary = localdata.sync_local_data()

    def _restore_db_env(self):
        if self._old_db is None:
            os.environ.pop("WBFORMS_LOCAL_DATA_DB", None)
        else:
            os.environ["WBFORMS_LOCAL_DATA_DB"] = self._old_db
        get_settings.cache_clear()

    def test_real_dump_search(self):
        self.assertEqual(sorted(self.summary["ingested"]), ["besucherbuch", "foobar"])
        result = frontend.local_data_search(q="Moszynski", limit=50)
        self.assertEqual([s["id"] for s in result["sources"]], ["besucherbuch", "foobar"])
        groups = {s["id"]: s for s in result["sources"]}
        group = groups["besucherbuch"]
        self.assertEqual(group["totalhits"], 1)
        # the FooBar dummies do not match, but their group stays present
        self.assertEqual(groups["foobar"]["totalhits"], 0)
        self.assertEqual(groups["foobar"]["results"], [])
        self.assertEqual(result["totalhits"], 1)
        r = group["results"][0]
        self.assertEqual(r["id"], "Tab002")
        self.assertEqual(r["label"], "August Fryderyk Moszynski")
        self.assertEqual(r["qid"], "Q101028")
        self.assertEqual(r["source"], "besucherbuch")
        self.assertEqual(r["dataset_id"], "besucherbuch")
        self.assertEqual(r["row_key"], "Tab002")
        # the full row travels with the result for the info modal
        self.assertEqual(r["fields"]["Label"], "August Fryderyk Moszynski")
        self.assertIn("Transkription_Vorlage", r["fields"])

        # a record without FactGrid_QID yields qid=None
        result = frontend.local_data_search(q="da Silva", limit=50)
        groups = {s["id"]: s for s in result["sources"]}
        self.assertEqual(groups["besucherbuch"]["totalhits"], 1)
        self.assertIsNone(groups["besucherbuch"]["results"][0]["qid"])
        self.assertEqual(groups["foobar"]["totalhits"], 0)

    def test_foobar_dummy_source_is_searchable(self):
        result = frontend.local_data_search(q="FooBar", limit=50)
        groups = {s["id"]: s for s in result["sources"]}
        self.assertEqual(groups["besucherbuch"]["totalhits"], 0)
        fb = groups["foobar"]
        self.assertEqual(fb["totalhits"], 3)
        self.assertEqual(fb["labels"], {"de": "FooBar (Dummy)", "en": "FooBar (dummy)"})
        by_id = {r["id"]: r for r in fb["results"]}
        r = by_id["Foo001"]
        self.assertEqual(r["label"], "FooBar Alpha")
        self.assertIsNone(r["qid"])  # the dummies carry no FactGrid_QID
        self.assertEqual(r["source"], "foobar")
        # default column mapping incl. date formatting: 2024.01.15 -> 15.01.2024
        self.assertIn("15.01.2024", r["description"])
        self.assertEqual(r["fields"]["Datum"], "15.01.2024")

        # empty query lists all records of both sources
        result = frontend.local_data_search(q="", limit=500)
        groups = {s["id"]: s for s in result["sources"]}
        self.assertEqual(groups["besucherbuch"]["totalhits"], 106)
        self.assertEqual(groups["foobar"]["totalhits"], 3)
        self.assertEqual(result["totalhits"], 109)

    def test_public_config_lists_local_data_sources(self):
        cfg = frontend.get_public_config()
        self.assertEqual(
            cfg["local_data_sources"],
            [
                {"id": "besucherbuch", "labels": {"de": "Besucherbuch", "en": "Visitor books"}},
                {"id": "foobar", "labels": {"de": "FooBar (Dummy)", "en": "FooBar (dummy)"}},
            ],
        )


if __name__ == "__main__":
    unittest.main()
