"""Tests for sitelink slot support (schema -> model -> wbgenerator -> action API).

Covers the factgrid_besucherbuch schema: the `sitelink` slot maps to the entity's
sitelinks (not to claims), is read back into the form model, and the write delta
is applied after the main wbeditentity write via wbsetsitelink (linksite/linktitle;
FactGrid requires "linksite") and wbeditentity sitelinks-remove (FactGrid has no
wbremoveritelinks module).
No network calls are made.
"""

import json
import unittest
from pathlib import Path

from starlette.responses import Response
from wikibaseintegrator import WikibaseIntegrator
from wikibaseintegrator.entities import ItemEntity

from wbforms.api.utils import handle_item_creation, handle_item_update
from wbforms.codegen.pydantic_gen import generate_models
from wbforms.datamodel.item import SITELINK_WB_ID, SitelinkValue
from wbforms.wbgenerator import (
    create_item_from_model,
    get_model_from_item,
    get_sitelink_changes_from_model,
)
from wbforms.wikibase import Wikibase

BESUCHERBUCH_SCHEMA = (
    Path(__file__).resolve().parent.parent / "src" / "wbforms" / "schema" / "factgrid_besucherbuch.yaml"
)


def _besucherbuch_models():
    return generate_models(BESUCHERBUCH_SCHEMA)


def _item_with_sitelinks(qid: str = "Q123") -> ItemEntity:
    item = WikibaseIntegrator().item.new()
    item.id = qid
    item.labels.set("de", "Testperson")
    item.sitelinks.set("dewiki", "Alter_Titel")
    item.sitelinks.set("commonswiki", "Category:X")
    return item


class TestSitelinkCodegen(unittest.TestCase):
    """The schema's sitelink slot generates a list[SitelinkValue] field with sentinel extras."""

    @classmethod
    def setUpClass(cls):
        cls.models = _besucherbuch_models()

    def test_sitelink_slot_generated_in_all_besucherbuch_classes(self):
        for cls_name in (
            "Besucherbuch_Dresden",
            "Besucherbuch_Hofloesznitz_1694_1715",
            "Besucherbuch_Hofloesznitz_1710_1728",
        ):
            field = self.models[cls_name].model_fields.get("sitelink")
            self.assertIsNotNone(field, cls_name)
            self.assertEqual(field.annotation, list[SitelinkValue])
            extra = field.json_schema_extra
            self.assertEqual(extra.get("WIKIBASE_ID"), SITELINK_WB_ID)
            self.assertEqual(extra.get("wikibase_type"), "sitelink")
            self.assertEqual(extra.get("allowed_sites"), "dewiki,wikidatawiki")

    def test_update_model_allows_none_for_clearing(self):
        field = self.models["Besucherbuch_DresdenUpdate"].model_fields["sitelink"]
        self.assertIn(type(None), getattr(field.annotation, "__args__", ()))

    def test_create_model_validates_sitelink_values(self):
        model = self.models["Besucherbuch_DresdenCreate"].model_validate(
            {"label": "x", "description": "y", "sitelink": [{"site": "dewiki", "title": "Foo"}]}
        )
        self.assertEqual(model.sitelink, [SitelinkValue(site="dewiki", title="Foo")])
        self.assertIn("sitelink", model.model_fields_set)


class TestSitelinkReadWriteMapping(unittest.TestCase):
    """wbgenerator maps sitelinks between ItemEntity and the form model."""

    @classmethod
    def setUpClass(cls):
        cls.models = _besucherbuch_models()
        cls.Read = cls.models["Besucherbuch_Dresden"]
        cls.Create = cls.models["Besucherbuch_DresdenCreate"]
        cls.Update = cls.models["Besucherbuch_DresdenUpdate"]

    def test_read_populates_sitelink_field(self):
        model = get_model_from_item(_item_with_sitelinks(), self.Read)
        self.assertEqual(
            {(s.site, s.title) for s in model.sitelink},
            {("dewiki", "Alter_Titel"), ("commonswiki", "Category:X")},
        )

    def test_delta_set_and_remove(self):
        item = _item_with_sitelinks()
        upd = self.Update.model_validate(
            {"sitelink": [{"site": "dewiki", "title": "Neuer_Titel"}, {"site": "wikidatawiki", "title": "Q42"}]}
        )
        changes = get_sitelink_changes_from_model(upd, item)
        self.assertEqual(changes["set"], {"dewiki": "Neuer_Titel", "wikidatawiki": "Q42"})
        self.assertEqual(changes["remove"], {"commonswiki": "Category:X"})

    def test_untouched_slot_yields_no_changes(self):
        item = _item_with_sitelinks()
        upd = self.Update.model_validate({"note": "etwas"})
        self.assertIsNone(get_sitelink_changes_from_model(upd, item))

    def test_cleared_slot_removes_all_current_sitelinks(self):
        item = _item_with_sitelinks()
        upd = self.Update.model_validate({"sitelink": None})
        changes = get_sitelink_changes_from_model(upd, item)
        self.assertEqual(changes["set"], {})
        self.assertEqual(changes["remove"], {"dewiki": "Alter_Titel", "commonswiki": "Category:X"})

    def test_unchanged_values_are_not_rewritten(self):
        item = _item_with_sitelinks()
        upd = self.Update.model_validate({"sitelink": [{"site": "dewiki", "title": "Alter_Titel"}]})
        changes = get_sitelink_changes_from_model(upd, item)
        self.assertEqual(changes["set"], {})
        self.assertEqual(changes["remove"], {"commonswiki": "Category:X"})

    def test_site_is_lowercased_and_empty_entries_skipped(self):
        item = _item_with_sitelinks()
        upd = self.Update.model_validate(
            {"sitelink": [{"site": "DEWIKI", "title": "Neu"}, {"site": "", "title": "x"}, {"site": "dewiki", "title": ""}]}
        )
        changes = get_sitelink_changes_from_model(upd, item)
        self.assertEqual(changes["set"], {"dewiki": "Neu"})

    def test_create_does_not_put_sitelinks_into_wbeditentity_payload(self):
        """create_item_from_model must leave item.sitelinks empty — write_item strips them
        from the payload (WMF-blocked page check on FactGrid) and applies them post-write."""
        model = self.Create.model_validate(
            {"label": "x", "description": "y", "sitelink": [{"site": "dewiki", "title": "Foo"}]}
        )
        item = create_item_from_model(model, WikibaseIntegrator())
        self.assertEqual(dict(item.sitelinks.sitelinks), {})
        changes = get_sitelink_changes_from_model(model, item)
        self.assertEqual(changes, {"set": {"dewiki": "Foo"}, "remove": {}})


class _FakeSession:
    """Records POSTed action-API params; can be told to fail specific actions."""

    def __init__(self, fail_actions: set[str] | None = None):
        self.calls: list[dict] = []
        self.fail_actions = fail_actions or set()

    def post(self, url, data=None, **kwargs):
        params = dict(data or {})
        self.calls.append(params)

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self_inner):
                if params.get("action") in self.fail_actions:
                    return {"error": {"code": "blocked", "info": "WMF page check blocked this write"}}
                return {"success": 1}

        return _Resp()


class _FakeLogin:
    def __init__(self, session):
        self._session = session

    def get_session(self):
        return self._session

    def get_edit_token(self):
        return "csrftoken"


def _wikibase_with_fake_session(session) -> Wikibase:
    wb = Wikibase(
        sparql_endpoint="https://example.org/query/sparql",
        website="https://example.org/",
        item_prefix="https://example.org/entity/",
        property_prefix="https://example.org/prop/direct/",
        mediawiki_api_url="https://example.org/w/api.php",
    )
    # inject a wbi whose login uses the fake session (no network login is performed)
    wbi = WikibaseIntegrator(login=_FakeLogin(session))
    wb._wbi = wbi
    return wb


class TestApplySitelinkChanges(unittest.TestCase):
    """apply_sitelink_changes uses wbsetsitelink (linksite/linktitle) and wbeditentity-remove
    and collects warnings. FactGrid requires "linksite" on wbsetsitelink and does not
    register wbremoveritelinks."""

    def test_set_and_remove_calls(self):
        session = _FakeSession()
        wb = _wikibase_with_fake_session(session)
        warnings = wb.apply_sitelink_changes(
            "Q123", {"set": {"dewiki": "Foo", "wikidatawiki": "Q42"}, "remove": {"commonswiki": "Category:X"}}
        )
        self.assertEqual(warnings, [])
        sets = [(c["linksite"], c["linktitle"]) for c in session.calls if c["action"] == "wbsetsitelink"]
        self.assertIn(("dewiki", "Foo"), sets)
        self.assertIn(("wikidatawiki", "Q42"), sets)
        removes = [c for c in session.calls if c["action"] == "wbeditentity"]
        self.assertEqual(len(removes), 1)
        self.assertEqual(json.loads(removes[0]["data"]), {"sitelinks": {"commonswiki": {"remove": ""}}, "type": "item"})
        for c in session.calls:
            self.assertEqual(c["id"], "Q123")
            self.assertEqual(c["token"], "csrftoken")
            self.assertEqual(c["format"], "json")

    def test_blocked_write_returns_warning_and_does_not_raise(self):
        session = _FakeSession(fail_actions={"wbsetsitelink"})
        wb = _wikibase_with_fake_session(session)
        warnings = wb.apply_sitelink_changes("Q123", {"set": {"dewiki": "Foo"}, "remove": {}})
        self.assertEqual(len(warnings), 1)
        self.assertIn("dewiki:Foo", warnings[0])
        self.assertIn("WMF page check blocked this write", warnings[0])


class _RecordingFakeWikibase:
    """Fake Wikibase for handle_item_update: echoes the item, records sitelink application."""

    def __init__(self, item: ItemEntity, warnings: list[str] | None = None):
        self._item = item
        self._warnings = warnings or []
        self.applied: list[tuple[str, dict]] = []

    def get_item(self, item_id: str) -> ItemEntity:
        return self._item

    def write_item(self, item: ItemEntity, *args, **kwargs) -> ItemEntity:
        return item

    def apply_sitelink_changes(self, item_id: str, changes: dict) -> list[str]:
        self.applied.append((item_id, changes))
        return list(self._warnings)


class TestHandleItemUpdateSitelinks(unittest.TestCase):
    """The update handler applies the sitelink delta post-write and reports warnings via header."""

    @classmethod
    def setUpClass(cls):
        cls.models = _besucherbuch_models()
        cls.Read = cls.models["Besucherbuch_Dresden"]
        cls.Update = cls.models["Besucherbuch_DresdenUpdate"]

    def test_update_applies_delta_and_sets_warning_header(self):
        item = _item_with_sitelinks()
        fake = _RecordingFakeWikibase(item, warnings=["wbsetsitelink dewiki:Foo on Q123: blocked"])
        upd = self.Update.model_validate({"sitelink": [{"site": "dewiki", "title": "Foo"}]})
        response = Response()
        model = handle_item_update(
            wikibase=fake,
            item_id="Q123",
            model_obj=upd,
            target_model=self.Read,
            response=response,
        )
        self.assertEqual(len(fake.applied), 1)
        item_id, changes = fake.applied[0]
        self.assertEqual(item_id, "Q123")
        self.assertEqual(changes["set"], {"dewiki": "Foo"})
        self.assertEqual(changes["remove"], {"commonswiki": "Category:X"})
        self.assertEqual(json.loads(response.headers["X-Sitelink-Warnings"]), fake._warnings)
        # returned model reflects the (re-read) item
        self.assertEqual({(s.site, s.title) for s in model.sitelink}, {("dewiki", "Alter_Titel"), ("commonswiki", "Category:X")})

    def test_update_without_sitelink_change_does_not_call_apply(self):
        item = _item_with_sitelinks()
        fake = _RecordingFakeWikibase(item)
        upd = self.Update.model_validate({"note": "nur eine Notiz"})
        handle_item_update(wikibase=fake, item_id="Q123", model_obj=upd, target_model=self.Read)
        self.assertEqual(fake.applied, [])


class _CreatingFakeWikibase(_RecordingFakeWikibase):
    """Fake whose write_item assigns a fresh QID, like a real create."""

    def __init__(self):
        item = WikibaseIntegrator().item.new()
        item.id = "Q999"
        item.labels.set("de", "neu")
        super().__init__(item)
        self.wbi = WikibaseIntegrator()

    def write_item(self, item: ItemEntity, *args, **kwargs) -> ItemEntity:
        item.id = "Q999"
        return item


class TestHandleItemCreationSitelinks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.models = _besucherbuch_models()
        cls.Read = cls.models["Besucherbuch_Dresden"]
        cls.Create = cls.models["Besucherbuch_DresdenCreate"]

    def test_create_applies_sitelinks_to_new_qid(self):
        fake = _CreatingFakeWikibase()
        model = self.Create.model_validate(
            {"label": "x", "description": "y", "sitelink": [{"site": "dewiki", "title": "Foo"}]}
        )
        response = Response()
        result = handle_item_creation(wikibase=fake, model_obj=model, target_model=self.Read, response=response)
        self.assertEqual(len(fake.applied), 1)
        item_id, changes = fake.applied[0]
        self.assertEqual(item_id, "Q999")
        self.assertEqual(changes, {"set": {"dewiki": "Foo"}, "remove": {}})
        self.assertNotIn("X-Sitelink-Warnings", response.headers)
        self.assertEqual(result.sitelink, [])  # fake item was re-read without sitelinks

    def test_create_without_sitelinks_does_not_call_apply(self):
        fake = _CreatingFakeWikibase()
        model = self.Create.model_validate({"label": "x", "description": "y"})
        handle_item_creation(wikibase=fake, model_obj=model, target_model=self.Read)
        self.assertEqual(fake.applied, [])


if __name__ == "__main__":
    unittest.main()
