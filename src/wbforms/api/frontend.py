"""Frontend routes: schema metadata endpoint, entity-search proxy, and SPA shell."""

import html
import logging
import re
from pathlib import Path
from typing import Annotated, get_args

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from wbforms.api.auth import get_current_user
from wbforms.codegen import get_models
from wbforms.codegen.endpoints import derive_endpoints
from wbforms.datamodel.item import (
    SITELINK_WB_TYPE,
    WIKIBASE_ID,
    WIKIBASE_TYPE,
    StatementBase,
    WikibaseReferenceBase,
)
from wbforms.http import get_http_client
from wbforms.localdata import (
    LocalDataSource,
    fetch_rows,
    get_dataset,
    get_row,
    list_active_datasets,
    update_link,
    update_row,
)
from wbforms.session import WikibaseSession
from wbforms.settings import get_settings
from wbforms.wbgenerator import _is_list_annotation, _wikibase_reference_class, get_statement_field_type
from wbforms.wikibase import get_default_user_agent

_STATIC_DIR = Path(__file__).parent.parent / "static"

router = APIRouter()

logger = logging.getLogger(__name__)

_SKIP_FIELDS = {"qid", "statement_id", "sources"}
_INTERNAL_WB_IDS = {"rdf:subject", "rdfs:label", "schema:description"}

# Cache für das geladene Schema
_schema_cache: dict | None = None


def _get_schema() -> dict:
    """Lade und cache das LinkML Schema aus der Datei."""
    global _schema_cache
    if _schema_cache is None:
        schema_path = get_settings().schema_path
        _schema_cache = yaml.safe_load(schema_path.read_text(encoding="utf-8"))
    return _schema_cache


def _wikibase_type(field_info) -> str | None:
    extra = field_info.json_schema_extra
    if not isinstance(extra, dict):
        return None
    return extra.get(WIKIBASE_TYPE)


def _label(name: str) -> str:
    return name.replace("_", " ").title()


def _get_localized_label(slot_name: str, language: str = "de") -> str:
    """Hole das lokalisierte Label für einen Slot aus dem Schema.

    Falls der Slot local_names definiert hat, wird das Label für die
    angegebene Sprache zurückgegeben. Falls nicht, wird ein generisches
    Label aus dem Slot-Namen erstellt.
    """
    schema = _get_schema()

    # Suche nach dem Slot in den Slots des Schemas
    slots = schema.get("slots", {})
    if slot_name in slots:
        slot_def = slots[slot_name]
        local_names = slot_def.get("local_names", {})
        if local_names:
            # Versuche, das Label für die gewünschte Sprache zu finden
            lang_names = local_names.get(language, {})
            if lang_names:
                return lang_names.get("local_name_value", _label(slot_name))
            # Fallback: versuche englisch
            en_names = local_names.get("en", {})
            if en_names:
                return en_names.get("local_name_value", _label(slot_name))
            # Fallback: nehme den ersten verfügbaren lokalen Namen
            for lang_data in local_names.values():
                if isinstance(lang_data, dict) and "local_name_value" in lang_data:
                    return lang_data["local_name_value"]

    # Fallback: generisches Label aus dem Slot-Namen
    return _label(slot_name)


def _strict_variant(cls: type, all_models: dict) -> type:
    """Resolve a lenient read model to its strict Create variant so the form
    metadata reports the schema's requiredness, not the read model's leniency."""
    return all_models.get(f"{cls.__name__}Create", cls)


def _build_statement_fields(stmt_cls: type[StatementBase], language: str = "en") -> list[dict]:
    subject_field_name = stmt_cls.get_statement_subject(WIKIBASE_ID)
    fields = []
    for fname, finfo in stmt_cls.model_fields.items():
        if fname in _SKIP_FIELDS:
            continue
        extra = finfo.json_schema_extra if isinstance(finfo.json_schema_extra, dict) else {}
        wb_id = extra.get(WIKIBASE_ID, "")
        if wb_id in _INTERNAL_WB_IDS:
            continue
        entry = {
            "name": fname,
            "label": _get_localized_label(fname, language),
            "wikibase_type": _wikibase_type(finfo),
            "field_type": "list" if _is_list_annotation(finfo.annotation) else "single",
            "required": finfo.is_required(),
        }
        # Include default_value from json_schema_extra
        if "default_value" in extra:
            entry["default_value"] = extra["default_value"]
        # Include the full json_schema_extra as annotations for debugging and future use
        if extra:
            entry["annotations"] = extra
        if fname == subject_field_name:
            entry["is_subject"] = True
        # Mark as object_named_as if the field is named 'object_named_as' and is a qualifier
        if fname == "object_named_as" and wb_id and "/prop/qualifier/" in wb_id:
            entry["is_object_named_as"] = True
        fields.append(entry)
    return fields


def _reference_class_for(stmt_cls: type[StatementBase]) -> type[WikibaseReferenceBase] | None:
    """Return the WikibaseReference subclass attached via the `sources` field, or None."""
    sources_field = stmt_cls.model_fields.get("sources")
    if sources_field is None:
        return None
    for arg in get_args(sources_field.annotation):
        if isinstance(arg, type) and issubclass(arg, WikibaseReferenceBase):
            return arg
    return None


def _build_reference_fields(ref_cls: type[WikibaseReferenceBase], language: str = "en") -> list[dict]:
    """Return frontend field descriptors for a WikibaseReference inner class."""
    fields = []
    for fname in ref_cls.get_reference_fields(WIKIBASE_ID):
        finfo = ref_cls.model_fields[fname]
        extra = finfo.json_schema_extra if isinstance(finfo.json_schema_extra, dict) else {}
        field_desc = {
            "name": fname,
            "label": _get_localized_label(fname, language),
            "wikibase_type": _wikibase_type(finfo),
            "field_type": "list" if _is_list_annotation(finfo.annotation) else "single",
            "required": finfo.is_required(),
        }
        # Include default_value from json_schema_extra or from field default
        if "default_value" in extra:
            field_desc["default_value"] = extra["default_value"]
        elif finfo.default is not None and finfo.default != ...:
            field_desc["default_value"] = finfo.default
        # Include the full json_schema_extra as annotations for debugging and future use
        if extra:
            field_desc["annotations"] = extra
        fields.append(field_desc)
    return fields


def _get_class_local_names(class_name: str) -> dict[str, dict[str, str]]:
    """Extract local_names for a class from the LinkML schema."""
    schema = _get_schema()
    classes = schema.get("classes", {})
    cls_def = classes.get(class_name, {})
    local_names = {}
    if "local_names" in cls_def:
        for lang, name_obj in cls_def["local_names"].items():
            if isinstance(name_obj, dict) and "local_name_value" in name_obj:
                local_names[lang] = {"local_name_value": name_obj["local_name_value"]}
    return local_names


def _build_entity_schema(
    entity_name: str,
    model_cls: type[BaseModel],
    all_models: dict,
    endpoints: list[dict],
    language: str = "en",
) -> dict:
    # Get local_names for the class from the LinkML schema
    class_local_names = _get_class_local_names(entity_name)

    fields: list[dict] = []

    # Always expose label and description as top-level text inputs; requiredness follows
    # the model (mandatory unless the schema declares the slot as optional).
    # Get local_names for term slots (label, description)
    def _get_term_slot_local_names(slot_name: str) -> dict[str, dict[str, str]]:
        schema = _get_schema()
        slots = schema.get("slots", {})
        if slot_name in slots:
            slot_def = slots[slot_name]
            if "local_names" in slot_def:
                local_names = {}
                for lang, name_obj in slot_def["local_names"].items():
                    if isinstance(name_obj, dict) and "local_name_value" in name_obj:
                        local_names[lang] = {"local_name_value": name_obj["local_name_value"]}
                return local_names
        return {}

    for meta_name in ["label", "description"]:
        finfo = model_cls.model_fields.get(meta_name)
        if finfo is None:
            continue
        # Use localized label for description if available in schema
        if meta_name == "description":
            label_value = _get_localized_label("description", language)
        elif meta_name == "label":
            # label is a special term slot without local_names in schema
            label_value = _get_localized_label("label", language)
        else:
            label_value = _label(meta_name)

        # Get local_names for term slots
        term_local_names = _get_term_slot_local_names(meta_name)

        extra = finfo.json_schema_extra if isinstance(finfo.json_schema_extra, dict) else {}
        term_field: dict = {
            "name": meta_name,
            "label": label_value,
            "local_names": term_local_names if term_local_names else None,
            "field_type": "single",
            "wikibase_type": "string",
            "required": finfo.is_required(),
        }
        if finfo.description:
            term_field["description"] = finfo.description
        # Include default_value from json_schema_extra
        if "default_value" in extra:
            term_field["default_value"] = extra["default_value"]
        # Include the full json_schema_extra as annotations for debugging and future use
        if extra:
            term_field["annotations"] = extra
        fields.append(term_field)

    # Helper function to get local_names for a slot
    def _get_slot_local_names(slot_name: str) -> dict[str, dict[str, str]]:
        schema = _get_schema()
        slots = schema.get("slots", {})
        if slot_name in slots:
            slot_def = slots[slot_name]
            if "local_names" in slot_def:
                local_names = {}
                for lang, name_obj in slot_def["local_names"].items():
                    if isinstance(name_obj, dict) and "local_name_value" in name_obj:
                        local_names[lang] = {"local_name_value": name_obj["local_name_value"]}
                return local_names
        return {}

    for fname, finfo in model_cls.model_fields.items():
        if fname in _SKIP_FIELDS or fname in {"label", "description"}:
            continue
        # `<X>_sources` companions are rendered alongside their base field, not as separate inputs.
        if fname.endswith("_sources"):
            continue

        extra = finfo.json_schema_extra if isinstance(finfo.json_schema_extra, dict) else {}
        wb_id = extra.get(WIKIBASE_ID, "")
        if wb_id in _INTERNAL_WB_IDS:
            continue

        # Get local_names for this field/slot
        slot_local_names = _get_slot_local_names(fname)

        # Statement-reference field (list[ScholarSignature], etc.)
        stmt_type = get_statement_field_type(finfo.annotation)
        if stmt_type is not None:
            stmt_name = stmt_type.__name__
            # The derived statement endpoint is linked to exactly this (entity, slot) pair.
            stmt_endpoint = next(
                (
                    ep
                    for ep in endpoints
                    if ep.get("type") == "statement"
                    and ep.get("parent_model") == entity_name
                    and ep.get("slot") == fname
                ),
                None,
            )
            ref_cls = _reference_class_for(stmt_type)
            if ref_cls is not None:
                ref_cls = _strict_variant(ref_cls, all_models)
            # Get local_names for statement fields from their class definition
            stmt_local_names = _get_class_local_names(stmt_name)

            fields.append(
                {
                    "name": fname,
                    "label": _get_localized_label(fname, language),
                    "local_names": slot_local_names if slot_local_names else None,
                    "field_type": "statement_list",
                    "statement_model": stmt_name,
                    "statement_endpoint": stmt_endpoint["prefix"] if stmt_endpoint else None,
                    "statement_fields": _build_statement_fields(_strict_variant(stmt_type, all_models), language),
                    "enforce_unknown_stmt_name": bool(getattr(stmt_type, "_enforce_unknown_stmt_name", False)),
                    "supports_references": ref_cls is not None,
                    "reference_fields": _build_reference_fields(ref_cls, language) if ref_cls is not None else [],
                }
            )
            continue

        if not wb_id or wb_id in _INTERNAL_WB_IDS:
            continue

        descriptor: dict = {
            "name": fname,
            "label": _get_localized_label(fname, language),
            "local_names": slot_local_names if slot_local_names else None,
            "field_type": "list" if _is_list_annotation(finfo.annotation) else "single",
            "wikibase_type": _wikibase_type(finfo),
            "required": finfo.is_required(),
        }
        # Sitelink slots get their own editor (site select + title input); the
        # allowed target wikis come from the slot's allowed_sites annotation.
        if descriptor["wikibase_type"] == SITELINK_WB_TYPE:
            descriptor["field_type"] = "sitelink"
            raw_sites = extra.get("allowed_sites")
            if raw_sites:
                descriptor["allowed_sites"] = [s.strip() for s in str(raw_sites).split(",") if s.strip()]
        # Include default_value from json_schema_extra
        if "default_value" in extra:
            descriptor["default_value"] = extra["default_value"]
        # Include the full json_schema_extra as annotations for debugging and future use
        if extra:
            descriptor["annotations"] = extra
        sources_field = model_cls.model_fields.get(f"{fname}_sources")
        if sources_field is not None:
            ref_cls = _wikibase_reference_class(sources_field)
            if ref_cls is not None:
                descriptor["supports_references"] = True
                descriptor["reference_fields"] = _build_reference_fields(_strict_variant(ref_cls, all_models), language)
        fields.append(descriptor)

    return {"name": entity_name, "local_names": class_local_names if class_local_names else None, "fields": fields}


@router.get("/api/config")
def get_public_config() -> dict:
    """Public configuration the SPA needs before login (OAuth version, wiki URL)."""
    s = get_settings()
    return {
        "oauth_version": s.oauth_version,
        "oauth_configured": bool(
            s.oauth_client_id
            and s.oauth_client_secret
            and s.oauth_client_secret.get_secret_value()
            and s.oauth_redirect_uri
        ),
        "wikibase_website": s.wikibase_website.unicode_string(),
        "entity_search_autocomplete": s.entity_search_autocomplete,
        # Local data sources backing the tabbed "Lokale Daten" search
        # card (active datasets from the SQLite local data DB); labels are
        # returned as a map so the SPA can pick the active locale without
        # refetching.
        "local_data_sources": [{"id": src.id, "labels": src.labels()} for src in list_active_datasets()],
    }


@router.get("/api/schema/entities")
def get_schema_entities(
    language: str = Query(default="de", description="Language for localized labels (e.g., 'en', 'de')"),
) -> list[dict]:
    """Return schema metadata for all item-type entities, suitable for form generation.

    The language parameter controls which localized labels are returned for fields.
    Falls back to English if the requested language is not available.
    """
    endpoints = derive_endpoints(get_settings().schema_path)

    item_endpoints = [ep for ep in endpoints if ep.get("type") == "item"]
    all_models = get_models()

    result = []
    for ep in item_endpoints:
        model_name: str = ep["model"]
        # Use the strict Create model so `required` reflects the schema; the read
        # model is lenient (all fields optional) to allow loading partial items.
        model_cls = all_models.get(f"{model_name}Create") or all_models.get(model_name)
        if model_cls is None:
            continue
        entity = _build_entity_schema(model_name, model_cls, all_models, endpoints, language)
        entity["endpoint_prefix"] = ep["prefix"]
        entity["id_param"] = ep.get("id_param", "item_id")
        result.append(entity)

    return result


@router.get("/api/entity-search")
async def entity_search(
    q: str = Query(..., min_length=1),
    limit: int = 10,
    language: str = "de",
    sroffset: int = Query(0, ge=0),
) -> dict:
    """Proxy to the target Wikibase's search API (action=query, list=search) to avoid CORS issues.

    Uses list=search instead of wbsearchentities because wbsearchentities only matches
    labels/aliases verbatim — list=search finds e.g. 'Grimm' inside 'Friedrich Melchior Grimm'.
    On wikibase.cloud instances (FactGrid) items live in namespace 120, unlike
    www.wikidata.org where items are in namespace 0.

    Pagination: pass the ``continue`` value (sroffset) from a previous response as
    ``sroffset`` to fetch the next page; the response carries the next ``continue``
    (None when exhausted) plus ``totalhits``.
    """
    params = {
        "action": "query",
        "format": "json",
        "uselang": language,
        "list": "search",
        "formatversion": 2,
        "srsearch": q,
        "srnamespace": "120",
        "srlimit": limit,
        "srprop": "size|wordcount|timestamp|snippet|titlesnippet|extensiondata|redirecttitle|sectiontitle",
    }
    if sroffset:
        params["sroffset"] = sroffset
    client = get_http_client()
    resp = await client.get(
        get_settings().wikibase_mediawiki_api_url.unicode_string(),
        params=params,
        headers={"User-Agent": get_default_user_agent()},
        timeout=10.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    results = []
    for r in payload.get("query", {}).get("search", []):

        def clean_html(text):
            return html.unescape(re.sub(r"<[^>]+>", "", text))

        results.append(
            {
                "id": re.sub("Item:", "", r.get("title", "")),
                "label": clean_html(r.get("titlesnippet", r.get("title", ""))),
                "description": clean_html(r.get("snippet", "")),
                "match": None,
                "display": clean_html(r.get("titlesnippet", r.get("title", ""))),
            }
        )
    next_offset = payload.get("continue", {}).get("sroffset")
    totalhits = payload.get("query", {}).get("searchinfo", {}).get("totalhits")
    return {"results": results, "continue": next_offset, "totalhits": totalhits}


@router.get("/api/wikidata-search")
async def wikidata_search(
    q: str = Query(..., min_length=1),
    limit: int = 20,
    language: str = "de",
    sroffset: int = Query(0, ge=0),
) -> dict:
    """Proxy to Wikidata's search API (action=query, list=search) to avoid CORS issues.

    Uses list=search instead of wbsearchentities because wbsearchentities only matches
    labels/aliases verbatim — list=search finds e.g. 'Grimm' inside 'Friedrich Melchior Grimm'.
    On www.wikidata.org items live in namespace 0 (120 is Property), unlike wikibase.cloud
    instances where items are in namespace 120.

    Pagination: pass the ``continue`` value (sroffset) from a previous response as
    ``sroffset`` to fetch the next page; the response carries the next ``continue``
    (None when exhausted) plus ``totalhits``.
    """
    params = {
        "action": "query",
        "format": "json",
        "uselang": language,
        "list": "search",
        "formatversion": 2,
        "srsearch": q,
        "srnamespace": "0",
        "srlimit": limit,
        "srprop": "size|wordcount|timestamp|snippet|titlesnippet|extensiondata|redirecttitle|sectiontitle",
    }
    if sroffset:
        params["sroffset"] = sroffset
    client = get_http_client()
    resp = await client.get(
        "https://www.wikidata.org/w/api.php",
        params=params,
        headers={"User-Agent": get_default_user_agent()},
        timeout=10.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    results = []
    for r in payload.get("query", {}).get("search", []):

        def clean_html(text):
            return html.unescape(re.sub(r"<[^>]+>", "", text))

        title = r.get("title", "")
        results.append(
            {
                "id": title,
                "label": clean_html(r.get("titlesnippet", title)),
                "description": clean_html(r.get("snippet", "")),
                "match": None,
                "display": clean_html(r.get("titlesnippet", title)),
            }
        )
    next_offset = payload.get("continue", {}).get("sroffset")
    totalhits = payload.get("query", {}).get("searchinfo", {}).get("totalhits")
    return {"results": results, "continue": next_offset, "totalhits": totalhits}


# lobid "type" values present on (nearly) every authority record; they carry no
# information for the result chips, so they are filtered out of `types`.
_LOBID_TYPE_NOISE = {"AuthorityResource", "DifferentiatedPerson", "UndifferentiatedPerson"}

_BIO_MAX_LEN = 300


async def _lobid_get(params: dict) -> dict:
    """GET the configured lobid.org endpoint with the configured User-Agent.

    Split out from the route so tests can monkeypatch the network call.
    """
    settings = get_settings()
    client = get_http_client()
    resp = await client.get(
        settings.lobid_api_url.unicode_string(),
        params=params,
        headers={
            "User-Agent": settings.lobid_user_agent,
            "Accept": "application/json",
        },
        timeout=15.0,
    )
    resp.raise_for_status()
    return resp.json()


def _first(value):
    """lobid serializes scalar fields as single-element lists; unwrap them."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _map_lobid_member(m: dict) -> dict | None:
    """Map one lobid JSON-LD member to the frontend result shape."""
    gnd_id = m.get("gndIdentifier")
    if not gnd_id:
        return None
    types = [t for t in m.get("type", []) if isinstance(t, str) and t not in _LOBID_TYPE_NOISE]
    professions = [
        p.get("label") for p in m.get("professionOrOccupation", []) if isinstance(p, dict) and p.get("label")
    ]
    dob, dod = _first(m.get("dateOfBirth")), _first(m.get("dateOfDeath"))
    life_dates = f"{dob or '?'}–{dod or '?'}" if (dob or dod) else None
    bio_parts = m.get("biographicalOrHistoricalInformation") or []
    bio = " ".join(str(b) for b in bio_parts).strip() or None
    if bio and len(bio) > _BIO_MAX_LEN:
        bio = bio[: _BIO_MAX_LEN - 1].rstrip() + "…"
    description = bio or (", ".join(professions) if professions else "")
    return {
        "id": gnd_id,
        "label": m.get("preferredName") or gnd_id,
        "description": description,
        "types": types,
        "life_dates": life_dates,
        "professions": professions,
        "bio": bio,
    }


@router.get("/api/gnd-search")
async def gnd_search(
    q: str = Query(..., min_length=1),
    limit: int = 20,
    sroffset: int = Query(0, ge=0),
) -> dict:
    """Proxy to the lobid.org GND search API (JSON-LD) to avoid CORS issues and to
    send the identifying User-Agent required by the lobid usage policy.

    lobid paginates with `from`/`size` and reports `totalItems`; there is no
    `continue` object, so the next offset is computed here and returned as
    `continue` (None when exhausted) — same contract as /api/wikidata-search.
    Pass the previous `continue` value as `sroffset` to fetch the next page.
    """
    limit = max(1, min(limit, 100))
    payload = await _lobid_get({"q": q, "format": "json", "size": limit, "from": sroffset})
    results = [r for m in payload.get("member", []) if (r := _map_lobid_member(m)) is not None]
    total = payload.get("totalItems") or 0
    next_offset = sroffset + len(results)
    return {
        "results": results,
        "continue": next_offset if next_offset < total else None,
        "totalhits": total,
    }


# --- Local data sources (XLSX dumps, SQLite-backed via wbforms.localdata) -----

# Date fragments in the dumps use the yyyy.mm.dd pattern (sometimes as ranges
# like "1753.07.23-1753.07.30"); displayed values are converted to dd.mm.yyyy.
_LOCAL_DATA_DATE_RE = re.compile(r"\b(\d{4})\.(\d{1,2})\.(\d{1,2})\b")


def _format_dates_de(value: str) -> str:
    """Convert yyyy.mm.dd date fragments in a display value to dd.mm.yyyy.

    Only applied to values returned for display; the search itself matches
    against the raw dump values, so both date formats find the same records.
    """

    def repl(m: re.Match) -> str:
        return f"{int(m.group(3)):02d}.{int(m.group(2)):02d}.{m.group(1)}"

    return _LOCAL_DATA_DATE_RE.sub(repl, value)


def _local_data_result(source: LocalDataSource, rec: dict) -> dict:
    """Map one dump record to the frontend result shape."""
    cols = source.columns

    def display(value: str) -> str:
        return _format_dates_de(value) if cols.format_dates else value

    label = (
        rec.get(cols.label) or " ".join(p for p in (rec.get(k) for k in cols.name_parts) if p) or rec.get(cols.id) or ""
    )
    return {
        "id": rec.get(cols.id) or label,
        "source": source.id,
        "label": label,
        "qid": rec.get(cols.qid) or None,
        "description": " · ".join(display(rec[c]) for c in cols.description if rec.get(c)) or None,
        "gnd": rec.get(cols.gnd) or None,
        "wikidata": rec.get(cols.wikidata) or None,
        # Complete row (non-empty cells only) so the frontend can show
        # the source data in the draggable info modal while editing.
        "fields": {k: display(v) for k, v in rec.items() if v},
    }


def _local_data_result_with_key(source: LocalDataSource, row: dict) -> dict:
    """Map one DB row ({row_key, data, qid}) to the frontend result shape.

    Adds `dataset_id` and `row_key` (link context for the write-back); the
    display `id` is the stable `row_key`. The QID comes from the DB column
    (authoritative), the row JSON mirrors it into the qid column for display.
    """
    result = _local_data_result(source, row["data"])
    result["id"] = row["row_key"]
    result["qid"] = row["qid"]
    result["dataset_id"] = source.id
    result["row_key"] = row["row_key"]
    return result


def _local_data_row_matches(data: dict, tokens: list[str]) -> bool:
    """AND match of casefolded query tokens against one row's raw values.

    Every token must appear as a substring in at least one non-empty column
    value; tokens may match in different columns, so "Just Wustemann" finds
    "Just. A. Wustemann". An empty token list matches everything (unfiltered
    listing).
    """
    if not tokens:
        return True
    values = [v.casefold() for v in data.values() if v]
    return all(any(token in v for v in values) for token in tokens)


@router.get("/api/local-data-search")
def local_data_search(
    q: str = Query(""),
    limit: int = Query(50, ge=1, le=500),
) -> dict:
    """Search all active local data sources and return the results grouped
    per source — this backs the tabbed "Lokale Daten" search card in the SPA.

    The query is split on whitespace; a row matches when EVERY token appears
    as a case-insensitive substring in at least one of its column values
    (tokens may match in different columns). Reads from the SQLite local data
    DB (wbforms.localdata), which is synced with the YAML config at startup.
    The filter runs in Python over the raw row values (casefold) to keep
    umlaut parity — SQLite LIKE is only ASCII-case-insensitive and would
    break umlaut search.

    Without a query (empty `q`) all records of every source are listed
    unfiltered — this backs the frontend's "Lokale Daten zeigen" button.
    `limit` caps the results per source; `totalhits` per source (and in
    total) reports all matches. The per-record shape matches the other
    searches; each record additionally carries its `source` id plus
    `dataset_id` and `row_key` for the QID write-back.
    """
    tokens = [t for t in q.casefold().split() if t]
    out_sources = []
    total_all = 0
    for source in list_active_datasets():
        matches = []
        for row in fetch_rows(source.id):
            if not _local_data_row_matches(row["data"], tokens):
                continue
            matches.append(_local_data_result_with_key(source, row))
        total_all += len(matches)
        out_sources.append(
            {
                "id": source.id,
                "labels": source.labels(),
                "results": matches[:limit],
                "totalhits": len(matches),
            }
        )
    return {"sources": out_sources, "totalhits": total_all}


class LocalDataLink(BaseModel):
    """QID write-back payload: link one local data row to a FactGrid item."""

    dataset_id: str
    row_key: str
    qid: str = Field(min_length=1)


@router.post("/api/local-data/link")
def local_data_link(
    payload: LocalDataLink,
    session: Annotated[WikibaseSession, Depends(get_current_user)],
) -> dict:
    """Write back the FactGrid QID of an item created from a local data record.

    Called by the SPA after a successful save of a "Neu" started from a local
    data row (`startNewFromLd` context). Any authenticated user may set the
    link — it originates from their own item creation. Returns the updated
    record in the search-result shape so the frontend can patch its open
    result list (qid + "Laden" button show immediately). Linking the same row
    again overwrites the qid (last write wins); stale links (item deleted in
    the Wikibase) are kept — no automatic reconciliation.
    """
    updated = update_link(payload.dataset_id, payload.row_key, payload.qid)
    if updated is None:
        raise HTTPException(status_code=404, detail="Local data row not found")
    source = get_dataset(payload.dataset_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Local data source not found")
    return _local_data_result_with_key(source, updated)


@router.get("/api/local-data/row")
def get_local_data_row(
    dataset_id: str = Query(...),
    row_key: str = Query(...),
) -> dict:
    """Raw row of one local data record for the edit modal: all columns
    (including empty ones) with their raw, unformatted values — unlike the
    search results, whose `fields` are display-formatted and omit empty
    cells. Reading is public like the search itself."""
    row = get_row(dataset_id, row_key)
    if row is None:
        raise HTTPException(status_code=404, detail="Local data row not found")
    return {
        "dataset_id": dataset_id,
        "row_key": row["row_key"],
        "qid": row["qid"],
        "fields": row["data"],
    }


class LocalDataRowPatch(BaseModel):
    """Direct-edit payload: patch single columns of one local data row."""

    dataset_id: str
    row_key: str
    fields: dict[str, str]


@router.patch("/api/local-data/row")
def patch_local_data_row(
    payload: LocalDataRowPatch,
    session: Annotated[WikibaseSession, Depends(get_current_user)],
) -> dict:
    """Direct edit of one local data row: correct column values or set /
    change / clear the FactGrid QID (the source's qid column stays
    authoritative for the link). Any authenticated user may edit, consistent
    with the link write-back. Only columns present in the row are accepted
    (400 otherwise); unknown dataset/row yields 404. Returns the updated raw
    row in the same shape as GET /api/local-data/row."""
    try:
        updated = update_row(payload.dataset_id, payload.row_key, payload.fields)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if updated is None:
        raise HTTPException(status_code=404, detail="Local data row not found")
    return {
        "dataset_id": payload.dataset_id,
        "row_key": updated["row_key"],
        "qid": updated["qid"],
        "fields": updated["data"],
    }


@router.get("/api/entity-label")
async def entity_label(qid: str = Query(...), language: str = "de") -> dict:
    """Resolve a single QID to its label and description via wbgetentities."""
    client = get_http_client()
    resp = await client.get(
        get_settings().wikibase_mediawiki_api_url.unicode_string(),
        params={
            "action": "wbgetentities",
            "ids": qid,
            "props": "labels|descriptions",
            "languages": language,
            "uselang": language,
            "format": "json",
        },
        headers={"User-Agent": get_default_user_agent()},
        timeout=10.0,
    )
    resp.raise_for_status()
    entities = resp.json().get("entities", {})
    entity = entities.get(qid, {})
    label = entity.get("labels", {}).get(language, {}).get("value", qid)
    description = entity.get("descriptions", {}).get(language, {}).get("value", "")
    return {"qid": qid, "label": label, "description": description}


@router.get("/")
def serve_index() -> FileResponse:
    return _index_response()


@router.get("/form/{path:path}")
def serve_form(path: str) -> FileResponse:
    return _index_response()


def _index_response() -> FileResponse:
    """Serve the SPA shell without allowing stale cross-deployment caching."""
    return FileResponse(
        _STATIC_DIR / "index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )
