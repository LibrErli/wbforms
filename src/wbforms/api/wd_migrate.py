import logging
import re
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends
from wikibaseintegrator.wbi_config import config as wbi_config
from wikibasemigrator.migrator import WikibaseMigrator
from wikibasemigrator.model.profile import UserToken, WikibaseMigrationProfile, load_profile
from wikibasemigrator.model.translations import EntityTranslationResult

from wbforms.api.auth import get_current_user
from wbforms.datamodel.auth import WikibaseAuthorizationConfig, WikibaseLoginTypes
from wbforms.session import WikibaseSession
from wbforms.settings import get_settings
from wbforms.wikibase import get_default_user_agent

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/wd",
    tags=["Wikidata"],
    responses={404: {"description": "Not found"}},
)

ENTITY_ID_PATTERN = re.compile(r"^(Q|P)\d+$", re.IGNORECASE)

DEFAULT_PROFILE_PATH = Path(__file__).parent.parent / "resources" / "migration_profiles" / "wd_to_factgrid.yaml"


def get_migration_profile_path() -> Path:
    """Migration profile to use: settings override or the bundled wd_to_factgrid.yaml."""
    configured = get_settings().wikidata_migration_profile
    return configured if configured else DEFAULT_PROFILE_PATH


def load_migration_profile() -> WikibaseMigrationProfile:
    """
    Load the Wikidata -> target migration profile and point its target at the
    Wikibase instance this app is configured against (settings.wikibase_*).
    The mapping queries use $target_item_prefix / $target_property_prefix
    placeholders which are replaced with the configured prefixes here (plain
    replace — the migrator's Template.substitute only knows $source_entities).
    """
    settings = get_settings()
    profile = load_profile(get_migration_profile_path())
    profile.target.sparql_url = settings.wikibase_sparql_endpoint
    profile.target.mediawiki_api_url = settings.wikibase_mediawiki_api_url
    if settings.wikibase_mediawiki_rest_url is not None:
        profile.target.mediawiki_rest_url = settings.wikibase_mediawiki_rest_url
    profile.target.website = settings.wikibase_website
    profile.target.item_prefix = settings.wikibase_item_prefix
    item_prefix = settings.wikibase_item_prefix.unicode_string()
    property_prefix = settings.wikibase_property_prefix.unicode_string()
    profile.mapping.item_mapping_query = profile.mapping.item_mapping_query.replace("$target_item_prefix", item_prefix)
    profile.mapping.property_mapping_query = profile.mapping.property_mapping_query.replace(
        "$target_property_prefix", property_prefix
    ).replace("$target_item_prefix", item_prefix)
    return profile


@router.post("/import/{entity_id}")
def wikidata_import(
    entity_id: str,
    session: Annotated[WikibaseSession, Depends(get_current_user)],
    summary: str | None = None,
):
    """
    Import the given Wikidata entity into the configured Wikibase (target of the
    migration profile) and return the target entity ID, so the frontend can load
    it into the form for further editing.

    If the entity already exists on the target (mapping via sitelink), the
    existing item is augmented with the missing statements and returned with
    status "existing" instead of creating a duplicate.
    """
    entity_id = entity_id.upper()
    if not ENTITY_ID_PATTERN.match(entity_id):
        return {"error": True, "message": f"Invalid entity id {entity_id!r} (expected e.g. Q42 or P31)"}
    if session.auth_config is None or session.auth_config.auth_type == WikibaseLoginTypes.NONE:
        return {"error": True, "message": "Import requires login: no wikibase credentials in this session"}
    try:
        migration_profile = load_migration_profile()
        update_migration_profile(session.auth_config, migration_profile)
        # wikibasemigrator overrides the global wikibaseintegrator user agent at
        # import time; restore the app's friendly user agent for the API calls.
        wbi_config["USER_AGENT"] = get_default_user_agent()
        migrator = WikibaseMigrator(migration_profile)
        translations = migrator.translate_entities_by_id([entity_id])
        migrated_entities = migrator.migrate_entities_to_target(
            translations, summary=summary or f"Import {entity_id} from Wikidata via wbforms"
        )
        result = next(
            (
                r
                for r in migrated_entities
                if isinstance(r, EntityTranslationResult) and r.original_entity.id == entity_id
            ),
            None,
        )
        if result is None:
            raise ValueError(f"No migration result for {entity_id}")
        if result.created_entity is not None and result.created_entity.id:
            target_id = result.created_entity.id
            status = "created"
        elif result.entity.id:
            # merge case: the entity already existed on the target and was augmented
            target_id = result.entity.id
            status = "existing"
        else:
            detail = f": {'; '.join(result.errors)}" if result.errors else ""
            raise ValueError("Import failed: entity was neither created nor merged" + detail)
        return {
            "error": False,
            "wikidata_id": entity_id,
            "target_id": target_id,
            "status": status,
            "missing_properties": sorted(result.missing_properties),
            "missing_items": sorted(result.missing_items),
            "errors": result.errors,
        }
    except Exception as e:
        logger.exception(f"Failed to migrate {entity_id}")
        return {"error": True, "message": str(e)}


def update_migration_profile(auth_config: WikibaseAuthorizationConfig, profile: WikibaseMigrationProfile) -> None:
    """
    Update the authentication information of the migration profile target with
    the credentials of the current session.
    """
    match auth_config.auth_type:
        case WikibaseLoginTypes.USER:
            profile.target.user = auth_config.user
            profile.target.password = auth_config.password
        case WikibaseLoginTypes.BOT:
            profile.target.user = auth_config.user
            profile.target.bot_password = auth_config.password
        case WikibaseLoginTypes.OAUTH1:
            profile.target.consumer_key = auth_config.consumer_token
            profile.target.consumer_secret = auth_config.consumer_secret
            profile.target.user_token = UserToken(
                oauth_token=auth_config.access_token,
                oauth_token_secret=auth_config.access_secret,
                oauth_callback_confirmed=True,
            )
        case WikibaseLoginTypes.NONE:
            raise ValueError("Import requires a logged-in session (auth type NONE)")
        case _:
            raise ValueError(f"Auth type {auth_config.auth_type} is not supported by the wikidata import")
