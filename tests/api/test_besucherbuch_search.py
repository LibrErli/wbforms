"""Tests for the Besucherbuch XLSX dump search (/api/besucherbuch-search in api/frontend.py).

Most tests patch ``frontend._load_besucherbuch`` with in-memory records so no
file I/O happens; one integration test runs against the bundled
resources/data/Besucherbuch.xlsx.
"""

import asyncio
import unittest
from unittest.mock import patch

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


class TestBesucherbuchSearch(unittest.TestCase):
    def _search(self, records, **kwargs):
        with patch.object(frontend, "_load_besucherbuch", new=lambda: records):
            return asyncio.run(frontend.besucherbuch_search(**kwargs))

    def test_substring_match_across_all_columns_case_insensitive(self):
        records = [
            _rec(Dump_ID="Tab001", Label="da Silva", Beruf="Gesandter"),
            _rec(Dump_ID="Tab002", Label="August Fryderyk Moszynski", FactGrid_QID="Q101028", Beruf="Architekt"),
            _rec(Dump_ID="Tab003", Label="Thomas Gundakar von Sternberg", Wirkungsort="Wien", Beruf="Reichshofrat"),
        ]
        # matches the Beruf column of Tab001
        result = self._search(records, q="gesandter", limit=50)
        self.assertEqual(result["totalhits"], 1)
        self.assertEqual(result["results"][0]["id"], "Tab001")
        # matches the Label column of Tab002, any casing
        result = self._search(records, q="MOSZYNSKI", limit=50)
        self.assertEqual([r["id"] for r in result["results"]], ["Tab002"])
        # matches the Wirkungsort column of Tab003
        result = self._search(records, q="wien", limit=50)
        self.assertEqual([r["id"] for r in result["results"]], ["Tab003"])
        # no match anywhere
        result = self._search(records, q="xyz", limit=50)
        self.assertEqual(result, {"results": [], "continue": None, "totalhits": 0})

    def test_result_shape_label_qid_description(self):
        records = [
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
        result = self._search(records, q="a", limit=50)
        by_id = {r["id"]: r for r in result["results"]}

        r = by_id["Tab002"]
        self.assertEqual(r["label"], "August Fryderyk Moszynski")
        self.assertEqual(r["qid"], "Q101028")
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
        records = [
            _rec(
                Dump_ID="Tab002",
                Label="August Fryderyk Moszynski",
                FactGrid_QID="Q101028",
                Lebensdaten="1731 Dresden - 1786 Padua",
                GND="122932870",
                Anmerkung="Herausgeber von Wochenschriften",
            )
        ]
        result = self._search(records, q="Moszynski", limit=50)
        fields = result["results"][0]["fields"]
        # all non-empty columns are present, empty ones are omitted
        self.assertEqual(fields["Label"], "August Fryderyk Moszynski")
        self.assertEqual(fields["FactGrid_QID"], "Q101028")
        self.assertEqual(fields["Anmerkung"], "Herausgeber von Wochenschriften")
        self.assertEqual(fields["GND"], "122932870")
        self.assertNotIn("Wikidata_QID", fields)  # empty in _rec default
        self.assertNotIn("Vorname", fields)

    def test_dates_are_displayed_as_dd_mm_yyyy(self):
        records = [
            _rec(
                Dump_ID="Tab001",
                Label="da Silva",
                Datum="1753.07.23-1753.07.30",
                Lebensdaten="1731.05.02 Dresden - 1786 Padua",
                Anmerkung="Kein Datum",
            )
        ]
        result = self._search(records, q="da Silva", limit=50)
        r = result["results"][0]
        # date ranges and single dates are converted, zero-padded
        self.assertEqual(r["fields"]["Datum"], "23.07.1753-30.07.1753")
        self.assertEqual(
            r["fields"]["Lebensdaten"], "02.05.1731 Dresden - 1786 Padua"
        )
        self.assertIn("23.07.1753-30.07.1753", r["description"])
        # values without a yyyy.mm.dd fragment stay untouched
        self.assertEqual(r["fields"]["Anmerkung"], "Kein Datum")
        self.assertEqual(r["fields"]["Label"], "da Silva")
        # searching still matches the raw dump format (yyyy.mm.dd)
        result = self._search(records, q="1753.07.23", limit=50)
        self.assertEqual(result["totalhits"], 1)

    def test_label_fallback_to_vorname_nachname(self):
        records = [_rec(Dump_ID="Tab009", Label="", Vorname="Francisco", Nachname_straight="d'Estacheria")]
        result = self._search(records, q="Francisco", limit=50)
        self.assertEqual(result["results"][0]["label"], "Francisco d'Estacheria")

    def test_limit_caps_results_but_totalhits_reports_all(self):
        records = [_rec(Dump_ID=f"Tab{i:03d}", Label=f"Person {i}") for i in range(1, 6)]
        result = self._search(records, q="Person", limit=2)
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(result["totalhits"], 5)
        self.assertIsNone(result["continue"])

    def test_empty_query_lists_all_records(self):
        records = [
            _rec(Dump_ID="Tab001", Label="da Silva"),
            _rec(Dump_ID="Tab002", Label="August Fryderyk Moszynski"),
        ]
        # empty query means "no filter": every record of the dump is listed
        result = self._search(records, q="", limit=50)
        self.assertEqual(result["totalhits"], 2)
        self.assertEqual([r["id"] for r in result["results"]], ["Tab001", "Tab002"])
        # the limit still caps the returned results
        result = self._search(records, q="", limit=1)
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["totalhits"], 2)


class TestBesucherbuchSearchRealDump(unittest.TestCase):
    """Integration test against the bundled resources/data/Besucherbuch.xlsx."""

    def setUp(self):
        frontend._BESUCHERBUCH_CACHE = None

    def tearDown(self):
        frontend._BESUCHERBUCH_CACHE = None

    def test_real_dump_search(self):
        result = asyncio.run(frontend.besucherbuch_search(q="Moszynski", limit=50))
        self.assertEqual(result["totalhits"], 1)
        r = result["results"][0]
        self.assertEqual(r["id"], "Tab002")
        self.assertEqual(r["label"], "August Fryderyk Moszynski")
        self.assertEqual(r["qid"], "Q101028")
        # the full row travels with the result for the info modal
        self.assertEqual(r["fields"]["Label"], "August Fryderyk Moszynski")
        self.assertIn("Transkription_Vorlage", r["fields"])

        # a record without FactGrid_QID yields qid=None
        result = asyncio.run(frontend.besucherbuch_search(q="da Silva", limit=50))
        self.assertEqual(result["totalhits"], 1)
        self.assertIsNone(result["results"][0]["qid"])

    def test_settings_default_path_points_to_bundled_dump(self):
        from wbforms.settings import get_settings

        path = get_settings().besucherbuch_path
        self.assertTrue(path.is_file(), f"bundled Besucherbuch.xlsx not found at {path}")
        self.assertEqual(path.name, "Besucherbuch.xlsx")


if __name__ == "__main__":
    unittest.main()
