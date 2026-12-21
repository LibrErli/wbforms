"""Tests for the local data XLSX search (/api/local-data-search in api/frontend.py).

Most tests patch ``frontend._load_local_data_sources`` / ``_load_local_data_records``
with in-memory data so no file I/O happens; integration tests run against the
bundled resources/data/local_data.yaml + Besucherbuch.xlsx and against
temporary multi-source configs.
"""

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl

from wbforms.api import frontend


def _rec(**kw):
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


def _source(source_id="besucherbuch", label="Besucherbuch", **column_overrides):
    kwargs = {"id": source_id, "label": label, "path": Path("/nonexistent.xlsx")}
    if column_overrides:
        kwargs["columns"] = frontend.LocalDataColumns(**column_overrides)
    return frontend.LocalDataSource(**kwargs)


def _write_xlsx(path, header, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(header)
    for row in rows:
        ws.append(row)
    wb.save(path)


def _reset_caches():
    frontend._LOCAL_DATA_SOURCES_CACHE = None
    frontend._LOCAL_DATA_CACHE = {}


class LocalDataSearchTestBase(unittest.TestCase):
    """Patch the loaders with in-memory sources/records (no file I/O)."""

    def setUp(self):
        self.sources = []
        self.records = {}  # source_id -> records
        for target, replacement in (
            ("_load_local_data_sources", lambda: self.sources),
            ("_load_local_data_records", lambda source: self.records.get(source.id, [])),
        ):
            p = patch.object(frontend, target, new=replacement)
            p.start()
            self.addCleanup(p.stop)

    def _search(self, **kwargs):
        return asyncio.run(frontend.local_data_search(**kwargs))

    @staticmethod
    def _group(result, source_id):
        return next(s for s in result["sources"] if s["id"] == source_id)


class TestLocalDataSearch(LocalDataSearchTestBase):
    """Single-source behaviour (defaults = Besucherbuch column layout)."""

    def setUp(self):
        super().setUp()
        self.sources = [_source()]
        self.records = {"besucherbuch": []}

    def test_substring_match_across_all_columns_case_insensitive(self):
        self.records["besucherbuch"] = [
            _rec(Dump_ID="Tab001", Label="da Silva", Beruf="Gesandter"),
            _rec(Dump_ID="Tab002", Label="August Fryderyk Moszynski", FactGrid_QID="Q101028", Beruf="Architekt"),
            _rec(Dump_ID="Tab003", Label="Thomas Gundakar von Sternberg", Wirkungsort="Wien", Beruf="Reichshofrat"),
        ]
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
        # no match anywhere: the source group stays present but empty
        result = self._search(q="xyz", limit=50)
        group = self._group(result, "besucherbuch")
        self.assertEqual(group["results"], [])
        self.assertEqual(group["totalhits"], 0)
        self.assertEqual(result["totalhits"], 0)

    def test_result_shape_label_qid_description(self):
        self.records["besucherbuch"] = [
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
        result = self._search(q="a", limit=50)
        by_id = {r["id"]: r for r in self._group(result, "besucherbuch")["results"]}

        r = by_id["Tab002"]
        self.assertEqual(r["label"], "August Fryderyk Moszynski")
        self.assertEqual(r["qid"], "Q101028")
        self.assertEqual(r["source"], "besucherbuch")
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
        self.records["besucherbuch"] = [
            _rec(
                Dump_ID="Tab002",
                Label="August Fryderyk Moszynski",
                FactGrid_QID="Q101028",
                Lebensdaten="1731 Dresden - 1786 Padua",
                GND="122932870",
                Anmerkung="Herausgeber von Wochenschriften",
            )
        ]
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
        self.records["besucherbuch"] = [
            _rec(
                Dump_ID="Tab001",
                Label="da Silva",
                Datum="1753.07.23-1753.07.30",
                Lebensdaten="1731.05.02 Dresden - 1786 Padua",
                Anmerkung="Kein Datum",
            )
        ]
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
        self.records["besucherbuch"] = [
            _rec(Dump_ID="Tab009", Label="", Vorname="Francisco", Nachname_straight="d'Estacheria")
        ]
        result = self._search(q="Francisco", limit=50)
        self.assertEqual(
            self._group(result, "besucherbuch")["results"][0]["label"],
            "Francisco d'Estacheria",
        )

    def test_limit_caps_results_but_totalhits_reports_all(self):
        self.records["besucherbuch"] = [_rec(Dump_ID=f"Tab{i:03d}", Label=f"Person {i}") for i in range(1, 6)]
        result = self._search(q="Person", limit=2)
        group = self._group(result, "besucherbuch")
        self.assertEqual(len(group["results"]), 2)
        self.assertEqual(group["totalhits"], 5)

    def test_empty_query_lists_all_records(self):
        self.records["besucherbuch"] = [
            _rec(Dump_ID="Tab001", Label="da Silva"),
            _rec(Dump_ID="Tab002", Label="August Fryderyk Moszynski"),
        ]
        # empty query means "no filter": every record of the dump is listed
        result = self._search(q="", limit=50)
        group = self._group(result, "besucherbuch")
        self.assertEqual(group["totalhits"], 2)
        self.assertEqual([r["id"] for r in group["results"]], ["Tab001", "Tab002"])
        # the limit still caps the returned results
        result = self._search(q="", limit=1)
        self.assertEqual(len(self._group(result, "besucherbuch")["results"]), 1)
        self.assertEqual(self._group(result, "besucherbuch")["totalhits"], 2)


class TestMultiSource(LocalDataSearchTestBase):
    """One search runs across all sources; results are grouped per source."""

    def setUp(self):
        super().setUp()
        self.sources = [
            _source("besucherbuch", label={"de": "Besucherbuch", "en": "Visitor books"}),
            _source("gaestebuch", label="Gästebuch"),
        ]
        self.records = {
            "besucherbuch": [
                _rec(Dump_ID="Tab001", Label="da Silva", Beruf="Gesandter"),
                _rec(Dump_ID="Tab002", Label="August Fryderyk Moszynski", Nachname_straight="Moszynski"),
            ],
            "gaestebuch": [
                _rec(Dump_ID="G001", Label="da Silva", Beruf="Kaufmann"),
                _rec(Dump_ID="G002", Label="Johann Sebastian Bach", Nachname_straight="Bach"),
            ],
        }

    def test_results_grouped_per_source(self):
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
        result = self._search(q="Bach", limit=50)
        bb = self._group(result, "besucherbuch")
        gb = self._group(result, "gaestebuch")
        self.assertEqual(bb["results"], [])
        self.assertEqual(bb["totalhits"], 0)
        self.assertEqual(gb["totalhits"], 1)
        self.assertEqual(result["totalhits"], 1)

    def test_limit_applies_per_source(self):
        # both sources have exactly one match each; raise the record count
        self.records["besucherbuch"].append(_rec(Dump_ID="Tab003", Label="da Silva Jr.", Nachname_straight=""))
        result = self._search(q="da Silva", limit=1)
        self.assertEqual(len(self._group(result, "besucherbuch")["results"]), 1)
        self.assertEqual(self._group(result, "besucherbuch")["totalhits"], 2)
        self.assertEqual(len(self._group(result, "gaestebuch")["results"]), 1)
        self.assertEqual(result["totalhits"], 3)

    def test_labels_are_returned_per_source(self):
        result = self._search(q="Bach", limit=50)
        bb = self._group(result, "besucherbuch")
        gb = self._group(result, "gaestebuch")
        self.assertEqual(bb["labels"], {"de": "Besucherbuch", "en": "Visitor books"})
        # a plain string label applies to de and en alike
        self.assertEqual(gb["labels"], {"de": "Gästebuch", "en": "Gästebuch"})

    def test_no_sources_configured(self):
        self.sources = []
        result = self._search(q="da Silva", limit=50)
        self.assertEqual(result, {"sources": [], "totalhits": 0})


class TestColumnMapping(LocalDataSearchTestBase):
    """Sources with deviating column layouts override the defaults."""

    def test_full_column_override(self):
        self.sources = [
            frontend.LocalDataSource(
                id="custom",
                label="Custom",
                path=Path("/nonexistent.xlsx"),
                columns=frontend.LocalDataColumns(
                    label="Name",
                    id="Nr",
                    qid="QID",
                    gnd="GND_Nr",
                    wikidata="WD",
                    name_parts=[],
                    description=["Ort"],
                    format_dates=False,
                ),
            )
        ]
        self.records = {
            "custom": [
                {
                    "Nr": "1",
                    "Name": "Alice Example",
                    "QID": "Q5",
                    "GND_Nr": "123",
                    "WD": "Q42",
                    "Ort": "1753.07.01 Dresden",
                    "Extra": "roh",
                }
            ]
        }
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
        self.sources = [
            frontend.LocalDataSource(
                id="custom",
                label="Custom",
                path=Path("/nonexistent.xlsx"),
                columns=frontend.LocalDataColumns(label="Name"),
            )
        ]
        self.records = {
            "custom": [
                {
                    "Dump_ID": "Tab001",
                    "Name": "Alice Example",
                    "FactGrid_QID": "Q5",
                    "Beruf": "Gesandter",
                }
            ]
        }
        result = self._search(q="Alice", limit=50)
        r = self._group(result, "custom")["results"][0]
        # overridden label column, default qid/id/description columns
        self.assertEqual(r["label"], "Alice Example")
        self.assertEqual(r["qid"], "Q5")
        self.assertEqual(r["id"], "Tab001")
        self.assertEqual(r["description"], "Gesandter")

    def test_default_columns_match_bundled_dump_layout(self):
        cols = frontend.LocalDataColumns()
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

    def setUp(self):
        _reset_caches()
        self.addCleanup(_reset_caches)

    def _load_with_config(self, config_path):
        with patch.object(
            frontend,
            "get_settings",
            new=lambda: SimpleNamespace(local_data_config=config_path),
        ):
            return frontend._load_local_data_sources()

    def test_default_config_registers_bundled_dumps(self):
        sources = frontend._load_local_data_sources()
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
        self.assertEqual(fb.columns, frontend.LocalDataColumns())  # defaults apply

    def test_relative_paths_resolve_against_config_dir(self):
        import tempfile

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
            sources = self._load_with_config(cfg)
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0].path, (tmp / "data.xlsx").resolve())
            self.assertEqual(sources[0].columns.label, "Name")
            self.assertEqual(sources[0].columns.description, ["Ort"])
            # untouched keys keep their defaults
            self.assertEqual(sources[0].columns.qid, "FactGrid_QID")

    def test_missing_xlsx_and_invalid_entries_are_skipped(self):
        import tempfile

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
            sources = self._load_with_config(cfg)
            self.assertEqual([s.id for s in sources], ["ok"])

    def test_empty_sources_disables_local_data(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "local_data.yaml"
            cfg.write_text("sources: []\n", encoding="utf-8")
            self.assertEqual(self._load_with_config(cfg), [])

    def test_missing_config_file_yields_no_sources(self):
        self.assertEqual(self._load_with_config(Path("/nonexistent/local_data.yaml")), [])


class TestLocalDataSearchRealDump(unittest.TestCase):
    """Integration test against the bundled local_data.yaml + Besucherbuch.xlsx
    + FooBar.xlsx (dummy second source)."""

    def setUp(self):
        _reset_caches()
        self.addCleanup(_reset_caches)

    def test_real_dump_search(self):
        result = asyncio.run(frontend.local_data_search(q="Moszynski", limit=50))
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
        # the full row travels with the result for the info modal
        self.assertEqual(r["fields"]["Label"], "August Fryderyk Moszynski")
        self.assertIn("Transkription_Vorlage", r["fields"])

        # a record without FactGrid_QID yields qid=None
        result = asyncio.run(frontend.local_data_search(q="da Silva", limit=50))
        groups = {s["id"]: s for s in result["sources"]}
        self.assertEqual(groups["besucherbuch"]["totalhits"], 1)
        self.assertIsNone(groups["besucherbuch"]["results"][0]["qid"])
        self.assertEqual(groups["foobar"]["totalhits"], 0)

    def test_foobar_dummy_source_is_searchable(self):
        result = asyncio.run(frontend.local_data_search(q="FooBar", limit=50))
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
        result = asyncio.run(frontend.local_data_search(q="", limit=500))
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
