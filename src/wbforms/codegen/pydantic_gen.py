"""Generate Pydantic models from a LinkML schema at runtime."""

from pathlib import Path
from typing import Any, get_origin

import yaml
from linkml_runtime.utils.schemaview import SchemaView
from pydantic import AnyHttpUrl, ConfigDict, Field, create_model
from wikibaseintegrator import datatypes
from wikibaseintegrator.wbi_enums import WikibaseSnakType

from wbforms.datamodel.item import (
    WIKIBASE_ID,
    WIKIBASE_TYPE,
    WIKIDATA_ID,
    EntityBase,
    ExtractedStatement,
    ItemBase,
    ItemStatementSubjectType,
    SitelinkValue,
    Statement,
    WikibaseReferenceBase,
)
from wbforms.datamodel.utils import make_field_optional, make_partial_model

WIKIBASE_REFERENCE_CLASS_NAME = "WikibaseReference"
SUPPORTS_REFERENCES_ANNOTATION = "supports_references"

# Term slots an entity_item class may declare to control requiredness of the
# label/description inherited from EntityBase. Maps slot name → fixed sentinel.
ENTITY_TERM_SLOTS: dict[str, str] = {
    "label": "rdfs:label",
    "description": "schema:description",
}


def _get_wikibase_reference_classes(view: SchemaView) -> list[str]:
    """Return all class names that have python_base: wikibase_reference annotation."""
    ref_classes: list[str] = []
    for class_name in view.all_classes():
        cls_def = view.get_class(class_name)
        if cls_def is None:
            continue
        anns = _ann_dict(cls_def.annotations)
        if anns.get("python_base") == "wikibase_reference":
            ref_classes.append(class_name)
    return ref_classes

RANGE_TO_PYTHON: dict[str, Any] = {
    "string": str,
    "integer": int,
    "anyuri": AnyHttpUrl,
    "item_statement_subject": ItemStatementSubjectType,
    "boolean": bool,
    "float": float,
    "uri": str,
    "sitelink": SitelinkValue,
}

WIKIBASE_DTYPE_MAP: dict[str, str] = {
    "item": datatypes.Item.DTYPE,
    "url": datatypes.URL.DTYPE,
    "monolingualtext": datatypes.MonolingualText.DTYPE,
    "string": datatypes.String.DTYPE,
    "external-id": datatypes.ExternalID.DTYPE,
    "quantity": datatypes.Quantity.DTYPE,
}

PYTHON_BASE_INFO: dict[str, tuple[type, type]] = {
    "entity_item": (EntityBase, ItemBase),
    "extracted_statement": (ExtractedStatement, Statement),
    "wikibase_reference": (WikibaseReferenceBase, WikibaseReferenceBase),
}


def _ann_dict(annotations) -> dict[str, str]:
    """Convert any annotation container (dict, JsonObj, …) to a plain {key: value_str} dict."""
    if not annotations:
        return {}
    result: dict[str, str] = {}
    try:
        pairs: list[tuple[Any, Any]]
        if isinstance(annotations, dict):
            pairs = list(annotations.items())
        else:
            pairs = [(k, annotations[k]) for k in annotations]
        for k, v in pairs:
            # Skip callable values (like _if_missing function from JsonObj)
            if callable(v):
                continue
            result[str(k)] = v.value if hasattr(v, "value") else str(v)
    except Exception:
        pass
    return result


def _slot_annotations(view: SchemaView, slot_name: str, class_name: str, induced_slot) -> dict[str, str]:
    """Return merged annotations for a slot in a class.

    LinkML SchemaView.induced_slot replaces (does not merge) annotations when slot_usage is present.
    To get a true merge we start from the global slot definition's annotations and then layer the
    current class's slot_usage annotations on top (slot_usage wins on conflicts).
    """
    base_slot = view.get_slot(slot_name)
    anns: dict[str, str] = _ann_dict(base_slot.annotations) if base_slot else {}
    # Also include whatever the induced slot carries (handles inherited slot_usage from ancestors).
    anns.update(_ann_dict(induced_slot.annotations))
    cls_def = view.get_class(class_name)
    if cls_def and cls_def.slot_usage and slot_name in cls_def.slot_usage:
        su = cls_def.slot_usage[slot_name]
        if su.annotations:
            anns.update(_ann_dict(su.annotations))
    return anns


def _is_statement_subject(anns: dict[str, str]) -> bool:
    val = anns.get("wikibase_id", "")
    parts = val.split("/")
    return len(parts) >= 2 and parts[-2] == "statement"


def _truthy(val) -> bool:
    """Treat True and the string 'true' (any case) as truthy. Everything else is falsy."""
    return val is True or (isinstance(val, str) and val.lower() == "true")


def _class_needs_wikibase_reference(view: SchemaView, cls) -> bool:
    """A class depends on WikibaseReference when it (a) opts in at class level, or
    (b) opts in any of its slots via slot_usage/slot annotations."""
    if _truthy(_ann_dict(cls.annotations).get(SUPPORTS_REFERENCES_ANNOTATION)):
        return True
    for slot_name in cls.slots or []:
        induced = view.induced_slot(slot_name, cls.name)
        anns = _slot_annotations(view, slot_name, cls.name, induced)
        if _truthy(anns.get(SUPPORTS_REFERENCES_ANNOTATION)):
            return True
    return False


def _build_field_def(
    slot, anns: dict[str, str], is_required: bool, is_stmt_subject: bool, models: dict
) -> tuple[Any, Any]:
    """Return (python_type, FieldInfo) for a single slot."""
    range_name = slot.range or "string"

    # Check if range refers to a generated schema class (statement-reference field)
    if range_name in models and range_name not in RANGE_TO_PYTHON:
        stmt_cls: Any = models[range_name]
        if slot.multivalued:
            return list[stmt_cls], Field(default_factory=list)
        else:
            return stmt_cls | None, Field(default=None)

    py_type: Any = RANGE_TO_PYTHON.get(range_name, str)

    if slot.multivalued:
        py_type = list[py_type]

    extra: dict[str, Any] = {}
    if wikibase_id := anns.get("wikibase_id"):
        extra[WIKIBASE_ID] = wikibase_id
    if wd_id := anns.get("wikidata_id"):
        extra[WIKIDATA_ID] = wd_id
    if wb_type := anns.get("wikibase_type"):
        extra[WIKIBASE_TYPE] = WIKIBASE_DTYPE_MAP.get(wb_type, wb_type)
    # Include all other annotations as-is (e.g., default_value)
    for key, value in anns.items():
        if key not in ("wikibase_id", "wikidata_id", "wikibase_type"):
            # Skip callable values (like _if_missing function from JsonObj)
            if not callable(value):
                extra[key] = value

    field_kwargs: dict[str, Any] = {}
    if extra:
        field_kwargs["json_schema_extra"] = extra
    
    # Use default_value as actual Field default when present (for optional fields)
    if default_val := anns.get("default_value"):
        field_kwargs["default"] = default_val
    if slot.pattern:
        field_kwargs["pattern"] = slot.pattern

    if is_stmt_subject:
        default: Any = WikibaseSnakType.UNKNOWN_VALUE.value
        field_kwargs["default"] = default
        return py_type, Field(**field_kwargs)
    elif is_required:
        field_kwargs["default"] = ...
        return py_type, Field(**field_kwargs)
    elif get_origin(py_type) is list:
        # Multivalued optional: keep as list[T] with empty-list default (not list[T] | None)
        return py_type, Field(default_factory=list, **field_kwargs)
    else:
        # Only set default=None if no default was set from annotations
        if "default" not in field_kwargs:
            field_kwargs["default"] = None
        return py_type | None, Field(**field_kwargs)


def _build_term_field_def(slot_name: str, induced, anns: dict[str, str], class_name: str) -> tuple[Any, Any]:
    """Return (python_type, FieldInfo) for a declared `label`/`description` term slot.

    Declaring the slot lets the schema decide requiredness via `required:`; the Wikibase
    mapping stays fixed to the term sentinel (labels/descriptions are terms, not claims).
    """
    sentinel = ENTITY_TERM_SLOTS[slot_name]
    wikibase_id = anns.get("wikibase_id")
    if wikibase_id and wikibase_id != sentinel:
        raise ValueError(
            f"{class_name}.{slot_name}: the {slot_name} slot maps to {sentinel} and "
            f"must not carry a wikibase_id annotation ({wikibase_id!r})"
        )
    if induced.multivalued:
        raise ValueError(f"{class_name}.{slot_name}: the {slot_name} slot must not be multivalued")

    field_kwargs: dict[str, Any] = {"json_schema_extra": {WIKIBASE_ID: sentinel}}
    if induced.pattern:
        field_kwargs["pattern"] = induced.pattern
    if induced.description:
        field_kwargs["description"] = str(induced.description)

    if induced.required:
        return str, Field(default=..., **field_kwargs)
    return str | None, Field(default=None, **field_kwargs)


def _topological_order(view: SchemaView) -> list[str]:
    """Return class names in dependency order (parents and slot-range classes before dependents)."""
    visited: set[str] = set()
    result: list[str] = []
    all_class_names: set[str] = set(view.all_classes().keys())

    def visit(name: str) -> None:
        if name in visited:
            return
        visited.add(name)
        cls = view.get_class(name)
        if cls is None:
            return
        if cls.is_a:
            visit(cls.is_a)
        # Treat slot ranges that are schema classes as dependencies
        for slot_name in cls.slots or []:
            slot_def = view.get_slot(slot_name)
            if slot_def and slot_def.range in all_class_names:
                visit(slot_def.range)
        # supports_references opt-in (class-level or slot-level) induces a dependency on WikibaseReference classes
        if _class_needs_wikibase_reference(view, cls):
            for ref_class_name in _get_wikibase_reference_classes(view):
                if ref_class_name in all_class_names:
                    visit(ref_class_name)
        result.append(name)

    for name in view.all_classes():
        visit(name)
    return result


def generate_models(schema_path: Path) -> dict[str, type]:
    """Parse the LinkML schema and return a dict of generated Pydantic model classes."""
    raw = yaml.safe_load(schema_path.read_text(encoding="utf-8"))
    raw.pop("endpoints", None)
    view = SchemaView(yaml.dump(raw))
    models: dict[str, type] = {}

    for class_name in _topological_order(view):
        cls_def = view.get_class(class_name)
        if cls_def is None:
            continue

        python_base_key = _ann_dict(cls_def.annotations).get("python_base")
        parent_name = cls_def.is_a

        if python_base_key is None and parent_name:
            parent_def = view.get_class(parent_name)
            if parent_def:
                python_base_key = _ann_dict(parent_def.annotations).get("python_base")

        if python_base_key not in PYTHON_BASE_INFO:
            continue

        root_base_cls, read_extra_cls = PYTHON_BASE_INFO[python_base_key]

        if parent_name and f"{parent_name}Base" in models:
            base_cls = models[f"{parent_name}Base"]
        else:
            base_cls = root_base_cls

        own_slots_ordered: list[str] = list(cls_def.slots or [])
        own_slots_set = set(own_slots_ordered)
        slot_usage_only: list[str] = [s for s in (cls_def.slot_usage or {}) if s not in own_slots_set]
        slots_to_gen = own_slots_ordered + slot_usage_only

        field_defs: dict[str, tuple[Any, Any]] = {}
        # Find the appropriate WikibaseReference class for this schema
        # First, check if the class explicitly specifies a reference model via annotation
        ref_cls: Any = None
        class_anns = _ann_dict(cls_def.annotations)
        explicit_ref_model = class_anns.get("reference_model")
        
        if explicit_ref_model:
            # Use the explicitly specified reference model
            if explicit_ref_model in models:
                ref_cls = models[explicit_ref_model]
        else:
            # Use the first available wikibase_reference class that has been generated
            for ref_class_name in _get_wikibase_reference_classes(view):
                if ref_class_name in models:
                    ref_cls = models[ref_class_name]
                    break
        
        # Fallback to the hardcoded name for backward compatibility
        if ref_cls is None:
            ref_cls = models.get(WIKIBASE_REFERENCE_CLASS_NAME)
        for slot_name in slots_to_gen:
            induced = view.induced_slot(slot_name, class_name)
            anns = _slot_annotations(view, slot_name, class_name, induced)

            # Declared label/description term slot: overrides the required field
            # inherited from EntityBase so the schema controls requiredness.
            if python_base_key == "entity_item" and slot_name in ENTITY_TERM_SLOTS:
                field_defs[slot_name] = _build_term_field_def(slot_name, induced, anns, class_name)
                continue

            is_req = bool(induced.required)
            is_stmt_subj = _is_statement_subject(anns)
            if is_stmt_subj:
                is_req = False

            py_type, field_info = _build_field_def(induced, anns, is_req, is_stmt_subj, models)
            field_defs[slot_name] = (py_type, field_info)

            # Slot-level supports_references: pair the slot with a sibling `<slot>_sources` field.
            if _truthy(anns.get(SUPPORTS_REFERENCES_ANNOTATION)):
                # Check if this slot specifies a different reference model
                slot_ref_model = anns.get("reference_model")
                slot_ref_cls = ref_cls
                if slot_ref_model and slot_ref_model in models:
                    slot_ref_cls = models[slot_ref_model]
                
                if slot_ref_cls is not None:
                    sources_type: Any = list[list[slot_ref_cls]] if induced.multivalued else list[slot_ref_cls]
                    field_defs[f"{slot_name}_sources"] = (sources_type, Field(default_factory=list))

        # Class-level supports_references opt-in: a flat `sources: list[WikibaseReference]` per row.
        if _truthy(_ann_dict(cls_def.annotations).get(SUPPORTS_REFERENCES_ANNOTATION)) and ref_cls is not None:
            field_defs["sources"] = (list[ref_cls], Field(default_factory=list))

        model_title = _ann_dict(cls_def.annotations).get("model_title")
        _raw_enforce = _ann_dict(cls_def.annotations).get("enforce_unknown_stmt_name", False)
        enforce_stmt_name = _raw_enforce is True or (isinstance(_raw_enforce, str) and _raw_enforce.lower() == "true")
        if model_title or enforce_stmt_name:
            extra_attrs: dict = {"__module__": "wbforms.codegen"}
            if model_title:
                extra_attrs["model_config"] = ConfigDict(title=model_title)
            if enforce_stmt_name:
                extra_attrs["_enforce_unknown_stmt_name"] = True
            base_cls = type(f"_{class_name}Configured", (base_cls,), extra_attrs)
        
        # Add custom __eq__ method to base_cls for all extracted_statement classes
        # This is needed for statement content-based resolution in wbgenerator.py
        # For classes with object_named_as: compare by subject if object_named_as is None, else by object_named_as
        # For classes without object_named_as: compare by subject only
        if python_base_key == "extracted_statement":
            def _eq_extracted_statement(self, other):
                """Custom equality for extracted statements."""
                other_object_named_as = getattr(other, "object_named_as", None)
                self_object_named_as = getattr(self, "object_named_as", None)
                if None in [self_object_named_as, other_object_named_as]:
                    if isinstance(other, str):
                        return False
                    stmt_object_field = self.get_statement_subject(WIKIBASE_ID)
                    return getattr(self, stmt_object_field, None) == getattr(other, stmt_object_field, None)
                else:
                    return self_object_named_as == other_object_named_as
            
            base_cls = type(f"_{class_name}ExtractedStatement", (base_cls,), {"__eq__": _eq_extracted_statement, "__module__": "wbforms.codegen"})

        base_model = create_model(
            f"{class_name}Base",
            __base__=base_cls,
            __module__="wbforms.codegen",
            **field_defs,
        )

        create_model_cls = create_model(
            f"{class_name}Create",
            __base__=base_model,
            __module__="wbforms.codegen",
        )

        update_model = make_partial_model(create_model_cls, f"{class_name}Update")

        # The read model is lenient: required fields are loosened to `T | None = None`
        # so partial items (missing mandatory values) can still be loaded into the form.
        # Requiredness stays enforced on the Create model.
        lenient_overrides = {
            name: make_field_optional(finfo) for name, finfo in base_model.model_fields.items() if finfo.is_required()
        }
        read_model = create_model(
            class_name,
            __base__=(base_model, read_extra_cls),
            __module__="wbforms.codegen",
            **lenient_overrides,
        )

        models[f"{class_name}Base"] = base_model
        models[f"{class_name}Create"] = create_model_cls
        models[f"{class_name}Update"] = update_model
        models[class_name] = read_model

    return models


def _get_slot_local_names(view: SchemaView, slot_name: str, class_name: str) -> dict[str, dict[str, str]]:
    """Extract local_names for a slot, considering slot_usage overrides."""
    local_names: dict[str, dict[str, str]] = {}
    
    # Get the base slot
    base_slot = view.get_slot(slot_name)
    if base_slot and hasattr(base_slot, "local_names") and base_slot.local_names:
        for lang, name_obj in base_slot.local_names.items():
            local_names[lang] = {"local_name_value": name_obj.local_name_value}
    
    # Check class-level slot_usage for overrides
    cls_def = view.get_class(class_name)
    if cls_def and cls_def.slot_usage and slot_name in cls_def.slot_usage:
        su = cls_def.slot_usage[slot_name]
        if hasattr(su, "local_names") and su.local_names:
            for lang, name_obj in su.local_names.items():
                local_names[lang] = {"local_name_value": name_obj.local_name_value}
    
    return local_names


def generate_frontend_schema(schema_path: Path) -> dict:
    """Generate a frontend-compatible schema with local_names for classes and slots.
    
    Returns a dict with an 'entities' list, where each entity has:
    - name: the class name (e.g., 'Besucherbuch_Dresden')
    - local_names: dict of {lang: {local_name_value: '...'}}
    - fields: list of field definitions with their own local_names
    - endpoint_prefix: if defined in annotations
    """
    raw = yaml.safe_load(schema_path.read_text(encoding="utf-8"))
    view = SchemaView(yaml.dump(raw))
    entities = []

    for class_name in view.all_classes():
        cls_def = view.get_class(class_name)
        if cls_def is None:
            continue

        # Only include classes with python_base: entity_item
        python_base_key = _ann_dict(cls_def.annotations).get("python_base")
        if python_base_key != "entity_item":
            continue

        # Extract class local_names
        class_local_names = {}
        if hasattr(cls_def, "local_names") and cls_def.local_names:
            for lang, name_obj in cls_def.local_names.items():
                class_local_names[lang] = {"local_name_value": name_obj.local_name_value}

        # Collect all slots (own slots + slot_usage)
        own_slots = list(cls_def.slots or [])
        slot_usage_only = [s for s in (cls_def.slot_usage or {}) if s not in own_slots]
        slots_to_process = own_slots + slot_usage_only

        # Build fields list
        fields = []
        for slot_name in slots_to_process:
            induced = view.induced_slot(slot_name, class_name)
            if induced is None:
                continue

            # Get slot annotations
            anns = _slot_annotations(view, slot_name, class_name, induced)
            
            # Get slot local_names
            slot_local_names = _get_slot_local_names(view, slot_name, class_name)

            # Determine field type
            range_name = induced.range or "string"
            is_stmt_subject = _is_statement_subject(anns)
            
            # For statement-level fields (range is another class with python_base)
            if range_name in view.all_classes():
                range_cls_def = view.get_class(range_name)
                if range_cls_def:
                    range_python_base = _ann_dict(range_cls_def.annotations).get("python_base")
                    if range_python_base in ("extracted_statement", "wikibase_reference"):
                        field_type = "statement_list"
                    else:
                        field_type = "item"
                else:
                    field_type = "string"
            elif range_name in RANGE_TO_PYTHON:
                field_type = range_name
            elif induced.multivalued:
                field_type = "list"
            else:
                field_type = "string"

            # Check for statement subject (from annotations)
            if is_stmt_subject:
                field_type = "statement_list"

            fields.append({
                "name": slot_name,
                "field_type": field_type,
                "local_names": slot_local_names if slot_local_names else None,
                "required": induced.required,
                "default_value": anns.get("default_value"),
                "annotations": {k: v for k, v in anns.items() 
                               if k not in ("wikibase_id", "wikidata_id", "wikibase_type")},
                "supports_references": _truthy(anns.get(SUPPORTS_REFERENCES_ANNOTATION)),
                "multivalued": induced.multivalued,
                "pattern": induced.pattern,
                "description": str(induced.description) if induced.description else None,
            })

        # Get endpoint_prefix from annotations
        endpoint_prefix = _ann_dict(cls_def.annotations).get("endpoint_prefix", "")

        entities.append({
            "name": class_name,
            "local_names": class_local_names if class_local_names else None,
            "fields": fields,
            "endpoint_prefix": endpoint_prefix,
        })

    return {"entities": entities}
