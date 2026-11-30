"""Tests for the lobid.org GND search proxy (/api/gnd-search in api/frontend.py).

The network call is isolated in ``frontend._lobid_get`` and mocked here, so no
outbound requests are made.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from wbforms.api import frontend
from wbforms.settings import get_settings


def _member(gnd_id, **kw):
    m = {
        "gndIdentifier": gnd_id,
        "preferredName": kw.pop("preferredName", f"Name {gnd_id}"),
        "type": kw.pop("type", ["AuthorityResource", "DifferentiatedPerson", "Person"]),
    }
    m.update(kw)
    return m


def _payload(members, total):
    return {"totalItems": total, "member": members}


class TestGndSearch(unittest.TestCase):
    def _search(self, payload, **kwargs):
        with patch.object(frontend, "_lobid_get", new=AsyncMock(return_value=payload)) as mock_get:
            result = asyncio.run(frontend.gnd_search(**kwargs))
        return result, mock_get

    def test_mapping_filters_noise_types_and_builds_fields(self):
        payload = _payload(
            [
                _member(
                    "111",
                    preferredName="Grimm, Jacob",
                    dateOfBirth="1785",
                    dateOfDeath="1863",
                    professionOrOccupation=[{"id": "https://d-nb.info/gnd/4099395-4", "label": "Schriftsteller"}],
                    biographicalOrHistoricalInformation=["deutscher Philologe"],
                ),
                {"preferredName": "record without gndIdentifier"},  # skipped
            ],
            total=5,
        )
        result, mock_get = self._search(payload, q="Grimm", limit=20, sroffset=0)

        # lobid pagination params are passed through as size/from
        self.assertEqual(mock_get.call_args[0][0], {"q": "Grimm", "format": "json", "size": 20, "from": 0})
        self.assertEqual(result["totalhits"], 5)
        self.assertEqual(len(result["results"]), 1)
        r = result["results"][0]
        self.assertEqual(r["id"], "111")
        self.assertEqual(r["label"], "Grimm, Jacob")
        # AuthorityResource/DifferentiatedPerson are noise and filtered out of the chips
        self.assertEqual(r["types"], ["Person"])
        self.assertEqual(r["life_dates"], "1785–1863")
        self.assertEqual(r["professions"], ["Schriftsteller"])
        self.assertEqual(r["bio"], "deutscher Philologe")
        self.assertEqual(r["description"], "deutscher Philologe")
        # 0 + 1 result < total 5 -> next page offset is offered
        self.assertEqual(result["continue"], 1)

    def test_continue_is_none_when_exhausted(self):
        payload = _payload([_member("999")], total=5)
        result, _ = self._search(payload, q="x", limit=20, sroffset=4)
        # 4 + 1 >= total 5 -> no further page
        self.assertIsNone(result["continue"])
        self.assertEqual(result["totalhits"], 5)

    def test_life_dates_open_ended_and_description_fallback(self):
        payload = _payload(
            [_member("222", dateOfBirth="1900", professionOrOccupation=[{"label": "Bildhauer"}])],
            total=1,
        )
        result, _ = self._search(payload, q="x", limit=20, sroffset=0)
        r = result["results"][0]
        self.assertEqual(r["life_dates"], "1900–?")
        self.assertIsNone(r["bio"])
        # without bio the description falls back to the professions
        self.assertEqual(r["description"], "Bildhauer")

    def test_lobid_wraps_dates_in_lists(self):
        # lobid serializes dateOfBirth/dateOfDeath as single-element lists
        payload = _payload(
            [_member("444", dateOfBirth=["1749-08-28"], dateOfDeath=["1832-03-22"])], total=1
        )
        result, _ = self._search(payload, q="x", limit=20, sroffset=0)
        self.assertEqual(result["results"][0]["life_dates"], "1749-08-28–1832-03-22")

    def test_bio_is_truncated(self):
        long_bio = "x" * 500
        payload = _payload([_member("333", biographicalOrHistoricalInformation=[long_bio])], total=1)
        result, _ = self._search(payload, q="x", limit=20, sroffset=0)
        bio = result["results"][0]["bio"]
        self.assertLessEqual(len(bio), 300)
        self.assertTrue(bio.endswith("…"))

    def test_limit_is_clamped_to_lobid_max(self):
        payload = _payload([], total=0)
        result, mock_get = self._search(payload, q="x", limit=500, sroffset=0)
        self.assertEqual(mock_get.call_args[0][0]["size"], 100)
        self.assertEqual(result, {"results": [], "continue": None, "totalhits": 0})

    def test_settings_defaults(self):
        settings = get_settings()
        self.assertEqual(settings.lobid_api_url.unicode_string(), "https://lobid.org/gnd/search")
        # lobid usage policy requires app name + contact e-mail in the User-Agent
        self.assertIn("mailto:", settings.lobid_user_agent)


if __name__ == "__main__":
    unittest.main()
