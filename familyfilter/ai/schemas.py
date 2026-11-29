"""JSON schemas of every AI answer (docs/DESIGN.md §5.2) and a small stdlib validator.

All objects have ``additionalProperties: false`` and every property is required, as structured
outputs need. Only keywords supported by structured outputs are used in the schemas (types,
properties, required, items, enum, description) - no numeric or string constraints - so the same
schemas work with the Claude API (``output_config.format``) and the Claude Code CLI
(``--json-schema``). Descriptions avoid the characters ``& | < > ^ % "`` because the CLI schema is
passed on a command line that may go through cmd.exe (npm ``claude.cmd`` shim).

``validate(obj, schema)`` supports more (anyOf/allOf/const, min/max, minItems/maxItems,
minLength/maxLength) for general use.
"""
from __future__ import annotations

import copy
import math
import re

from ..review.report import CATEGORIES

CATEGORY_IDS = list(CATEGORIES)
SEVERITIES = ["mild", "moderate", "severe"]
FAMILY_ACTIONS = ["keep", "rewrite", "drop"]


# ----------------------------------------------------------------------------- builders

def _with_desc(schema: dict, description: str | None) -> dict:
    if description:
        schema["description"] = description
    return schema


def obj(properties: dict, description: str | None = None) -> dict:
    """Object schema: every property required, no additional properties."""
    return _with_desc({"type": "object", "properties": properties, "required": list(properties),
                       "additionalProperties": False}, description)


def arr(items: dict, description: str | None = None) -> dict:
    return _with_desc({"type": "array", "items": items}, description)


def string(description: str | None = None) -> dict:
    return _with_desc({"type": "string"}, description)


def enum(values, description: str | None = None) -> dict:
    return _with_desc({"type": "string", "enum": list(values)}, description)


def integer(description: str | None = None) -> dict:
    return _with_desc({"type": "integer"}, description)


def number(description: str | None = None) -> dict:
    return _with_desc({"type": "number"}, description)


def boolean(description: str | None = None) -> dict:
    return _with_desc({"type": "boolean"}, description)


# ----------------------------------------------------------------------------- schemas

_CATEGORY = enum(CATEGORY_IDS, "Category id, see the rules.")
_SEVERITY = enum(SEVERITIES, "mild, moderate or severe.")

SUBTITLE_SCAN = obj({
    "findings": arr(obj({
        "start": string("Start time copied exactly from the first subtitle line of the finding (H:MM:SS.mmm)."),
        "end": string("End time copied exactly from the last subtitle line of the finding (H:MM:SS.mmm)."),
        "category": _CATEGORY,
        "severity": _SEVERITY,
        "quote": string("The subtitle text of the finding, verbatim (several lines joined with a slash)."),
        "note_ar": string("Short neutral Arabic note; never repeat or translate the offending word."),
    }), "One entry per offending line or short exchange; empty when nothing is found."),
})

SHEET_SCAN = obj({
    "findings": arr(obj({
        "first_label": string("Label of the first thumbnail that shows the moment, copied exactly (HH:MM:SS.mmm)."),
        "last_label": string("Label of the last thumbnail that shows the moment, copied exactly (HH:MM:SS.mmm)."),
        "category": _CATEGORY,
        "severity": _SEVERITY,
        "what_ar": string("One short neutral Arabic sentence describing what is shown."),
        "confidence": number("0.0 to 1.0: how sure you are that the moment is what you report."),
        "needs_closer_look": boolean("True when the thumbnails are not clear enough to be sure."),
    }), "One entry per distinct moment; empty when nothing is found."),
    "sheet_notes_ar": string("One short Arabic sentence summarising what these sheets show."),
})

REFINE = obj({
    "is_unsuitable": boolean("True when the candidate really is unsuitable under the rules."),
    "category": _CATEGORY,
    "severity": _SEVERITY,
    "start_label": string("Label where the cut must start, copied exactly from the images or subtitle lines."),
    "end_label": string("Label where the movie is clean again, copied exactly from the images or subtitle lines."),
    "title_ar": string("Short Arabic title of 2 to 5 words."),
    "description_ar": string("One or two short neutral Arabic sentences."),
    "false_positive_reason_ar": string("Short Arabic reason when is_unsuitable is false, otherwise empty."),
})

TRANSLATE_BATCH = obj({
    "lines": arr(obj({
        "n": integer("Number of the source line."),
        "text": string("Translated text of that line."),
    })),
})

GLOSSARY = obj({
    "terms": arr(obj({
        "source": string("Name or term as written in the source subtitles."),
        "target": string("Its spelling in the target language."),
    })),
})

FAMILY_BATCH = obj({
    "lines": arr(obj({
        "n": integer("Number of the line."),
        "action": enum(FAMILY_ACTIONS, "keep, rewrite or drop."),
        "text": string("The line to show: unchanged for keep, the clean version for rewrite, empty for drop."),
    })),
})

ALL = {
    "SUBTITLE_SCAN": SUBTITLE_SCAN,
    "SHEET_SCAN": SHEET_SCAN,
    "REFINE": REFINE,
    "TRANSLATE_BATCH": TRANSLATE_BATCH,
    "GLOSSARY": GLOSSARY,
    "FAMILY_BATCH": FAMILY_BATCH,
}


def name_of(schema: dict) -> str:
    """Name of a schema defined here ("SHEET_SCAN", ...) or "" for other schemas."""
    for name, s in ALL.items():
        if s is schema or s == schema:
            return name
    return ""


# ----------------------------------------------------------------------------- validation

def _type_name(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _is_type(value, t: str) -> bool:
    if t == "null":
        return value is None
    if t == "boolean":
        return isinstance(value, bool)
    if t == "integer":
        if isinstance(value, bool):
            return False
        return isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)
                                          and value.is_integer())
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and \
            (not isinstance(value, float) or math.isfinite(value))
    if t == "string":
        return isinstance(value, str)
    if t == "array":
        return isinstance(value, (list, tuple))
    if t == "object":
        return isinstance(value, dict)
    return True   # unknown type names are not enforced


def _in_enum(value, values) -> bool:
    for e in values:
        if isinstance(e, bool) != isinstance(value, bool):
            continue
        if e == value:
            return True
    return False


def _short(value, limit: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _check(value, schema, path: str) -> None:
    if schema is True or schema is None or schema == {}:
        return
    if schema is False:
        raise ValueError(f"{path}: no value is allowed here")
    if not isinstance(schema, dict):
        raise TypeError(f"{path}: invalid schema {schema!r}")

    if "anyOf" in schema:
        errors = []
        for sub in schema["anyOf"]:
            try:
                _check(value, sub, path)
                break
            except ValueError as e:
                errors.append(str(e))
        else:
            raise ValueError(f"{path}: matches none of the allowed forms ({'; '.join(errors)[:300]})")
    for sub in schema.get("allOf", ()):
        _check(value, sub, path)
    if "const" in schema and not _in_enum(value, [schema["const"]]):
        raise ValueError(f"{path}: expected {schema['const']!r}, got {_short(value)}")

    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        if not any(_is_type(value, x) for x in types):
            raise ValueError(f"{path}: expected {' or '.join(types)}, got {_type_name(value)} {_short(value)}")
    if "enum" in schema and not _in_enum(value, schema["enum"]):
        raise ValueError(f"{path}: {_short(value)} is not one of {schema['enum']}")

    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for key in schema.get("required") or ():
            if key not in value:
                raise ValueError(f"{path}: missing required property '{key}'")
        extra = schema.get("additionalProperties", True)
        for key, v in value.items():
            if key in props:
                _check(v, props[key], f"{path}.{key}")
            elif extra is False:
                raise ValueError(f"{path}: unexpected property '{key}'")
            elif isinstance(extra, dict):
                _check(v, extra, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise ValueError(f"{path}: needs at least {schema['minItems']} items, got {len(value)}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ValueError(f"{path}: allows at most {schema['maxItems']} items, got {len(value)}")
        items = schema.get("items")
        if isinstance(items, dict):
            for i, v in enumerate(value):
                _check(v, items, f"{path}[{i}]")
    elif isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise ValueError(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise ValueError(f"{path}: longer than {schema['maxLength']} characters")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise ValueError(f"{path}: {_short(value)} does not match {schema['pattern']!r}")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"{path}: {value} is below the minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"{path}: {value} is above the maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            raise ValueError(f"{path}: {value} must be greater than {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            raise ValueError(f"{path}: {value} must be less than {schema['exclusiveMaximum']}")


def validate(obj_, schema: dict):
    """Validate ``obj_`` against ``schema``; return it unchanged or raise ValueError whose message
    starts with the JSON path of the first problem, e.g. ``$.findings[2].category: 'kiss' is not
    one of [...]``."""
    _check(obj_, schema, "$")
    return obj_


def is_valid(obj_, schema: dict) -> bool:
    try:
        validate(obj_, schema)
        return True
    except ValueError:
        return False


def minimal_object(schema: dict):
    """The smallest value that validates against ``schema`` (empty arrays, "" strings, 0, False,
    first enum value). Used by the mock engine."""
    if not isinstance(schema, dict) or not schema:
        return None
    if "const" in schema:
        return copy.deepcopy(schema["const"])
    if "enum" in schema and schema["enum"]:
        return copy.deepcopy(schema["enum"][0])
    if "anyOf" in schema and schema["anyOf"]:
        return minimal_object(schema["anyOf"][0])
    t = schema.get("type")
    if isinstance(t, list):
        t = "null" if "null" in t else (t[0] if t else None)
    if t == "object":
        props = schema.get("properties") or {}
        keys = list(schema.get("required") or props)
        return {k: minimal_object(props.get(k, {})) for k in keys}
    if t == "array":
        n = int(schema.get("minItems", 0) or 0)
        return [minimal_object(schema.get("items") or {}) for _ in range(n)]
    if t == "string":
        return "x" * int(schema.get("minLength", 0) or 0)
    if t == "integer":
        return int(math.ceil(schema.get("minimum", 0) or 0))
    if t == "number":
        return float(schema.get("minimum", 0.0) or 0.0)
    if t == "boolean":
        return False
    return None
