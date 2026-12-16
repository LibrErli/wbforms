"""GND -> Wikibase import via the gnd2wikibase library (POST /gnd/import/{gnd_id}).

Mirrors the Wikidata import in api/wd_migrate.py: the frontend calls this with a
GND-ID from the lobid search results, the record is fetched from lobid.org,
mapped through gnd2wikibase's LinkML mapping (SPARQL resolution of linked GND
entities against the target Wikibase) and written with wbeditentity.

Authentication: writing uses the *already authenticated* session of the current
wbforms login (`session.wbi.login.get_session()`), handed to gnd2wikibase's
`Writer(session=...)` — so bot, OAuth1 and OAuth2 logins all work, no separate
credentials. lobid.org and SPARQL deliberately run over a separate, plain
session so no OAuth credentials are sent to lobid.org.

The target instance (api_url/sparql_endpoint) always comes from the wbforms
`wikibase_*` settings; property IDs / SPARQL templates / reference profiles come
from the `gnd_import_target` entry of the bundled targets.yaml
(resources/gnd_mappings/, copied from gnd2wikibase's mappings/).
"""

import logging
import re
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends
from gnd2wikibase.claims import (
    build_entity_data,
    build_reference,
    item_datavalue,
    make_statement,
    statement_value_key,
)
from gnd2wikibase.gnd import GndNotFound, LobidClient
from gnd2wikibase.resolve import Resolver
from gnd2wikibase.schema import (
    MappingSchema,
    RecordTypeMismatch,
    load_targets,
)
from gnd2wikibase.writer import Writer

from wbforms.api.auth import get_current_user
from wbforms.datamodel.auth import WikibaseLoginTypes
from wbforms.http import new_retrying_session
from wbforms.session import WikibaseSession
from wbforms.settings import get_settings
from wbforms.wikibase import get_default_user_agent

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/gnd",
    tags=["GND"],
    responses={404: {"description": "Not found"}},
)

# GND-IDs: digits, optional check digit "X" (z. B. 118540238, 122805875X)
GND_ID_PATTERN = re.compile(r"^\d{5,12}X?$", re.IGNORECASE)

# gnd2wikibase's mappings/ directory is not shipped with the pip/git install, so
# wbforms bundles the mapping config it needs (same pattern as the Wikidata
# migration profiles in resources/migration_profiles/).
DEFAULT_TARGETS_PATH = Path(__file__).parent.parent / "resources" / "gnd_mappings" / "targets.yaml"


def _targets_path() -> Path:
    settings = get_settings()
    if settings.gnd_import_targets_path is not None:
        return settings.gnd_import_targets_path
    return DEFAULT_TARGETS_PATH


def build_target() -> tuple[dict, Path]:
    """gnd2wikibase target config for the configured wikibase_* settings.

    Property IDs, SPARQL templates, reference profiles and edit_call come from the
    `gnd_import_target` entry of targets.yaml; api_url/sparql_endpoint are overridden
    with the wbforms settings so the import follows the configured deployment.
    """
    settings = get_settings()
    targets_path = _targets_path()
    targets = load_targets(targets_path)
    name = settings.gnd_import_target
    if name not in targets["targets"]:
        available = ", ".join(targets["targets"])
        raise ValueError(f"GND-Import-Ziel {name!r} nicht in {targets_path} (verfuegbar: {available})")
    target = dict(targets["targets"][name])
    target["api_url"] = settings.wikibase_mediawiki_api_url.unicode_string()
    target["sparql_endpoint"] = settings.wikibase_sparql_endpoint.unicode_string()
    target["user_agent"] = get_default_user_agent()
    return target, targets_path


def _mapping_path(target: dict, targets_path: Path) -> Path:
    settings = get_settings()
    if settings.gnd_import_mapping_path is not None:
        return settings.gnd_import_mapping_path
    mapping = target.get("mapping") or "gnd2wikidata.yaml"
    path = Path(mapping)
    if not path.exists():
        path = targets_path.parent / mapping
    return path


@router.post("/import/{gnd_id}")
def gnd_import(
    gnd_id: str,
    session: Annotated[WikibaseSession, Depends(get_current_user)],
    summary: str | None = None,
):
    """Import the given GND record into the configured Wikibase and return the
    target entity ID, so the frontend can load it into the form for further editing.

    If the entity already exists on the target (resolved via the GND property /
    VIAF property of the target instance), it is augmented with the missing
    statements and returned with status "existing"; otherwise a new item is
    created (status "created").
    """
    gnd_id = gnd_id.strip()
    if not GND_ID_PATTERN.match(gnd_id):
        return {"error": True, "message": f"Ungueltige GND-ID {gnd_id!r} (erwartet z. B. 118540238)"}
    if session.auth_config is None or session.auth_config.auth_type == WikibaseLoginTypes.NONE:
        return {"error": True, "message": "Import requires login: no wikibase credentials in this session"}
    settings = get_settings()
    try:
        target, targets_path = build_target()
        schema = MappingSchema.load(_mapping_path(target, targets_path))

        # lobid.org + SPARQL over a plain session (no OAuth credentials to lobid.org);
        # only the write below uses the authenticated wbforms session. The session
        # carries a retry adapter so transient DNS/connect failures (EAI_AGAIN)
        # and 429/5xx responses from lobid.org are retried with backoff.
        lobid = LobidClient(
            session=new_retrying_session(),
            user_agent=settings.lobid_user_agent,
        )
        resolver = Resolver(target, lobid=lobid)

        try:
            record = lobid.fetch(gnd_id)
        except GndNotFound:
            return {"error": True, "message": f"GND {gnd_id} nicht gefunden (lobid.org)"}
        gnd_id = record.get("gndIdentifier") or gnd_id

        try:
            result = build_entity_data(record, schema, target, resolver, gnd_id)
        except RecordTypeMismatch as e:
            return {"error": True, "message": str(e)}

        data = result.data
        create = result.qid is None
        if not create:
            # Bei bestehender QID keine Labels mitsenden (wuerden ueberschrieben)
            data = {"claims": data.get("claims", {}), "sitelinks": data.get("sitelinks", {})}
        else:
            # fixed "instance of" beim Neuanlegen aus der Klassen-Annotation des Mappings
            instance_of = schema.instance_of()
            if instance_of:
                prop = instance_of["property"]
                data.setdefault("claims", {}).setdefault(prop, []).append(
                    make_statement(
                        prop,
                        item_datavalue(instance_of["item"]),
                        references=build_reference("gnd", target, gnd_id),
                    )
                )

        duplicate_hints: list[dict] = []
        if create:
            label = (record.get("preferredName") or "").split(",")[0]
            if label:
                try:
                    duplicate_hints = resolver.duplicate_search(label)
                except Exception as e:
                    logger.warning(f"GND {gnd_id}: duplicate search failed: {e}")

        edit_call = target.get("edit_call", {})
        writer = Writer(
            target["api_url"],
            dry_run=False,
            session=session.wbi.login.get_session(),
            summary=summary or edit_call.get("summary") or "GND-Daten uebernehmen (gnd2wikibase)",
            tags=edit_call.get("tag"),
        )

        dropped_existing = 0
        if not create:
            # vorhandene Statements/Sitelinks nicht erneut schreiben
            existing, existing_sites = writer.existing_entity_index(result.qid)
            kept: dict = {}
            for prop, stmts in data.get("claims", {}).items():
                for s in stmts:
                    dv = s.get("mainsnak", {}).get("datavalue", {}).get("value")
                    if (prop, statement_value_key(dv)) in existing:
                        dropped_existing += 1
                    else:
                        kept.setdefault(prop, []).append(s)
            data["claims"] = kept
            new_links = {site: link for site, link in data.get("sitelinks", {}).items() if site not in existing_sites}
            if new_links:
                data["sitelinks"] = new_links
            else:
                data.pop("sitelinks", None)
            if not kept and not new_links:
                return {
                    "error": False,
                    "gnd_id": gnd_id,
                    "target_id": result.qid,
                    "status": "existing",
                    "claims_count": 0,
                    "dropped_existing": dropped_existing,
                    "missing": sorted(set(result.missing)),
                    "duplicate_hints": duplicate_hints,
                    "note": "no new statements or sitelinks",
                }

        resp = writer.submit(data, qid=result.qid, create=create)
        target_id = resp.get("entity", {}).get("id") or result.qid
        if not target_id:
            raise ValueError("wbeditentity returned no entity id")
        return {
            "error": False,
            "gnd_id": gnd_id,
            "target_id": target_id,
            "status": "created" if create else "existing",
            "claims_count": result.claims_count,
            "dropped_existing": dropped_existing,
            "missing": sorted(set(result.missing)),
            "duplicate_hints": duplicate_hints,
        }
    except Exception as e:
        logger.exception(f"Failed to import GND {gnd_id}")
        return {"error": True, "message": str(e)}
