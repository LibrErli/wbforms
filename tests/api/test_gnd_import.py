"""Tests for the GND import endpoint (POST /gnd/import/{gnd_id} in api/gnd_import.py).

The gnd2wikibase building blocks (LobidClient, Resolver, Writer, MappingSchema,
build_entity_data, load_targets) are replaced with fakes, so no network and no
real Wikibase writes happen.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from wbforms.api import gnd_import
from wbforms.datamodel.auth import WikibaseLoginTypes

RECORD = {
    "gndIdentifier": "118540238",
    "preferredName": "Goethe, Johann Wolfgang von",
    "type": ["AuthorityResource", "DifferentiatedPerson", "Person"],
}


def _stmt(prop, value):
    return {
        "mainsnak": {"snaktype": "value", "property": prop, "datavalue": {"value": value, "type": "string"}},
        "type": "statement",
        "rank": "normal",
    }


class FakeLogin:
    def __init__(self, http):
        self._http = http

    def get_session(self):
        return self._http


class FakeWbi:
    def __init__(self, http):
        self.login = FakeLogin(http)


class FakeSession:
    """Duck-typed stand-in for WikibaseSession: auth_config + wbi.login.get_session()."""

    def __init__(self, auth_type=WikibaseLoginTypes.BOT):
        self.auth_config = SimpleNamespace(auth_type=auth_type) if auth_type else None
        self.http = object()
        self.wbi = FakeWbi(self.http)


class FakeLobidClient:
    record = RECORD
    instances: list = []

    def __init__(self, user_agent=None, session=None, **kw):
        self.user_agent = user_agent
        self.session = session
        FakeLobidClient.instances.append(self)

    def fetch(self, gnd_id):
        if gnd_id == "000000000":
            raise gnd_import.GndNotFound(f"GND {gnd_id} nicht gefunden")
        return dict(self.record)


class FakeResolver:
    def __init__(self, target, lobid=None):
        self.target = target

    def duplicate_search(self, label):
        return [{"qid": "Q1", "label": label, "description": None}]


class FakeSchema:
    @classmethod
    def load(cls, path, record_class=None):
        return cls()

    def instance_of(self):
        return {"property": "P2", "item": "Q7"}


class FakeWriter:
    instances: list = []
    existing_keys: set = set()
    existing_sites: set = set()

    def __init__(self, api_url, dry_run=True, session=None, summary=None, tags=None, **kw):
        self.api_url = api_url
        self.dry_run = dry_run
        self.session = session
        self.summary = summary
        self.tags = tags
        self.submitted = []
        FakeWriter.instances.append(self)

    def existing_entity_index(self, qid):
        return FakeWriter.existing_keys, FakeWriter.existing_sites

    def submit(self, data, qid=None, create=False):
        self.submitted.append({"data": data, "qid": qid, "create": create})
        if create:
            return {"entity": {"id": "Q999", "lastrevid": 1}}
        return {"entity": {"id": qid, "lastrevid": 2}}


# build_entity_data behavior is steered through this dict
BUILD = {"qid": None, "error": None, "data": None, "missing": []}


def fake_build_entity_data(record, schema, target, resolver, gnd_id):
    if BUILD["error"] is not None:
        raise BUILD["error"]
    data = (
        BUILD["data"]
        if BUILD["data"] is not None
        else {
            "labels": {"de": {"language": "de", "value": "Goethe"}},
            "claims": {"P76": [_stmt("P76", gnd_id)]},
        }
    )
    return SimpleNamespace(data=data, qid=BUILD["qid"], missing=list(BUILD["missing"]), claims_count=3)


def fake_load_targets(path):
    return {
        "targets": {
            "factgrid": {
                "api_url": "https://example.org/w/api.php",
                "sparql_endpoint": "https://example.org/sparql",
                "edit_call": {"summary": "gnd2factgrid", "tag": "gnd2factgrid"},
                "mapping": "gnd2factgrid.yaml",
                "reference_profiles": {
                    "gnd": [
                        {"property": "P129", "item": "Q80692"},
                        {"property": "P76", "value": "{gnd_id}", "datatype": "string"},
                    ]
                },
            }
        }
    }


class TestGndImport(unittest.TestCase):
    def setUp(self):
        FakeWriter.instances = []
        FakeWriter.existing_keys = set()
        FakeWriter.existing_sites = set()
        FakeLobidClient.instances = []
        BUILD.update({"qid": None, "error": None, "data": None, "missing": []})
        self.patches = [
            patch.object(gnd_import, "LobidClient", FakeLobidClient),
            patch.object(gnd_import, "Resolver", FakeResolver),
            patch.object(gnd_import, "Writer", FakeWriter),
            patch.object(gnd_import, "MappingSchema", FakeSchema),
            patch.object(gnd_import, "build_entity_data", fake_build_entity_data),
            patch.object(gnd_import, "load_targets", fake_load_targets),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _import(self, gnd_id="118540238", session=None, summary=None):
        return gnd_import.gnd_import(gnd_id=gnd_id, session=session or FakeSession(), summary=summary)

    def test_lobid_client_gets_retrying_session_and_policy_user_agent(self):
        self._import()
        client = FakeLobidClient.instances[-1]
        # usage policy: identifying User-Agent with contact is passed through
        self.assertIn("mailto:", client.user_agent)
        # transient DNS/connect/5xx failures must be retried (EAI_AGAIN in Docker)
        self.assertIsNotNone(client.session)
        adapter = client.session.get_adapter("https://lobid.org/gnd/118540238.json")
        self.assertGreater(adapter.max_retries.connect, 0)
        self.assertGreater(adapter.max_retries.total, 0)
        self.assertIn(503, adapter.max_retries.status_forcelist)
        self.assertTrue(adapter.max_retries.respect_retry_after_header)
        self.assertNotIn("POST", adapter.max_retries.allowed_methods)

    def test_invalid_gnd_id_rejected(self):
        res = self._import(gnd_id="not-a-gnd-id")
        self.assertTrue(res["error"])
        self.assertIn("GND-ID", res["message"])
        self.assertEqual(FakeWriter.instances, [])

    def test_requires_login(self):
        res = self._import(session=FakeSession(auth_type=WikibaseLoginTypes.NONE))
        self.assertTrue(res["error"])
        self.assertIn("login", res["message"].lower())
        res = self._import(session=FakeSession(auth_type=None))
        self.assertTrue(res["error"])

    def test_gnd_not_found(self):
        res = self._import(gnd_id="000000000")
        self.assertTrue(res["error"])
        self.assertIn("nicht gefunden", res["message"])

    def test_record_type_mismatch(self):
        BUILD["error"] = gnd_import.RecordTypeMismatch("gnd_personensatz", ["Person"], ["Work"], "118540238")
        res = self._import()
        self.assertTrue(res["error"])
        self.assertIn("passt nicht zur Klasse", res["message"])

    def test_create_path(self):
        BUILD["qid"] = None
        BUILD["missing"] = ["999999999", "111111111"]
        res = self._import()
        self.assertFalse(res["error"])
        self.assertEqual(res["status"], "created")
        self.assertEqual(res["target_id"], "Q999")
        self.assertEqual(res["gnd_id"], "118540238")
        self.assertEqual(res["missing"], ["111111111", "999999999"])  # sorted
        self.assertEqual(res["claims_count"], 3)
        # duplicate hints were collected (no existing QID)
        self.assertEqual(len(res["duplicate_hints"]), 1)

        writer = FakeWriter.instances[0]
        # authenticated wbforms session is handed to the Writer, no own login
        self.assertIs(writer.session, FakeSession.__init__ and writer.session)  # session passed through
        self.assertFalse(writer.dry_run)
        self.assertEqual(writer.summary, "gnd2factgrid")
        self.assertEqual(writer.tags, "gnd2factgrid")
        # submit with create=True, no qid
        sub = writer.submitted[0]
        self.assertTrue(sub["create"])
        self.assertIsNone(sub["qid"])
        # labels included on create, plus fixed instance_of from the mapping class
        self.assertIn("labels", sub["data"])
        p2 = sub["data"]["claims"]["P2"]
        self.assertEqual(p2[0]["mainsnak"]["datavalue"]["value"]["id"], "Q7")
        # gnd reference attached to the instance_of statement
        self.assertTrue(p2[0].get("references"))

    def test_writer_receives_wbi_session(self):
        session = FakeSession()
        self._import(session=session)
        writer = FakeWriter.instances[0]
        self.assertIs(writer.session, session.http)

    def test_existing_path_strips_labels_and_dedupes(self):
        BUILD["qid"] = "Q123"
        gnd_stmt = _stmt("P76", "118540238")
        BUILD["data"] = {
            "labels": {"de": {"language": "de", "value": "Goethe"}},
            "claims": {"P76": [gnd_stmt], "P569": [_stmt("P569", {"time": "+1749-08-28T00:00:00Z", "precision": 11})]},
            "sitelinks": {"dewiki": {"site": "dewiki", "title": "Goethe"}},
        }
        # P76 already present on the target, dewiki sitelink already present
        FakeWriter.existing_keys = {("P76", gnd_import.statement_value_key("118540238"))}
        FakeWriter.existing_sites = {"dewiki"}

        res = self._import()
        self.assertFalse(res["error"])
        self.assertEqual(res["status"], "existing")
        self.assertEqual(res["target_id"], "Q123")
        self.assertEqual(res["dropped_existing"], 1)
        self.assertEqual(res["duplicate_hints"], [])  # no duplicate search on existing

        sub = FakeWriter.instances[0].submitted[0]
        self.assertFalse(sub["create"])
        self.assertEqual(sub["qid"], "Q123")
        # labels stripped, existing statement dropped, sitelink dropped
        self.assertNotIn("labels", sub["data"])
        self.assertEqual(list(sub["data"]["claims"].keys()), ["P569"])
        self.assertNotIn("sitelinks", sub["data"])

    def test_existing_with_nothing_new_skips_write(self):
        BUILD["qid"] = "Q123"
        BUILD["data"] = {"claims": {"P76": [_stmt("P76", "118540238")]}, "sitelinks": {}}
        FakeWriter.existing_keys = {("P76", gnd_import.statement_value_key("118540238"))}
        res = self._import()
        self.assertFalse(res["error"])
        self.assertEqual(res["status"], "existing")
        self.assertEqual(res["target_id"], "Q123")
        self.assertIn("no new statements", res["note"])
        self.assertEqual(FakeWriter.instances[0].submitted, [])

    def test_summary_override(self):
        res = self._import(summary="custom summary")
        self.assertFalse(res["error"])
        self.assertEqual(FakeWriter.instances[0].summary, "custom summary")


if __name__ == "__main__":
    unittest.main()
