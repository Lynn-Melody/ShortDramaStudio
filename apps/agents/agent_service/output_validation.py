"""Validate saved model evidence without including provider text in diagnostics."""

import json
import re
from copy import deepcopy
from difflib import SequenceMatcher

from jsonschema import Draft202012Validator
from referencing.exceptions import Unresolvable

from . import script_reviewer
from .redact import SECRET_KEYS, redact


_TYPE_NAMES = {
    "object": "对象", "array": "数组", "string": "字符串", "integer": "整数",
    "number": "数字", "boolean": "布尔值", "null": "空值",
}
_JSON_TYPES = {dict: "object", list: "array", str: "string", int: "integer",
               float: "number", bool: "boolean", type(None): "null"}


def safe_evidence(raw):
    """Mask credentials inside serialized JSON too, preserving unchanged text verbatim."""
    try:
        value = _clean(raw, root=True)
        # PostgreSQL JSONB cannot store non-finite numbers or lone surrogates.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return value
    except (ValueError, RecursionError):
        return None


def _clean(raw, *, root=False):
    if isinstance(raw, dict):
        return {
            redact(key): "[redacted]" if key.lower() in SECRET_KEYS else _clean(item)
            for key, item in raw.items()
        }
    if isinstance(raw, list):
        return [_clean(item) for item in raw]
    value = redact(raw)
    if isinstance(raw, str) and raw.lstrip().startswith(("{", "[")):
        try:
            decoded = json.loads(raw, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            # Truncated or duplicate-key JSON cannot be safely reserialized.
            # Preserve ordinary stage directions such as [夜晚] while discarding
            # malformed envelopes and embedded objects, including escaped keys.
            if root or "{" in raw:
                raise
            return value
        cleaned = _clean(decoded)
        json.dumps(cleaned, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if decoded != cleaned:
            return json.dumps(cleaned, ensure_ascii=False)
    return value


def _normalized(raw, schema, role, version):
    value = safe_evidence(raw)
    if role == "script_reviewer" and version in script_reviewer.STEPS:
        return script_reviewer.complete_severities(value)
    if (role, version) == ("art_director", "art-asset-prompt-v1") and isinstance(value, dict):
        view_schema = schema.get("properties", {}).get("views", {}).get("items", {})
        if ("referenceVersionId" in view_schema.get("properties", {})
                and "referenceVersionId" not in view_schema.get("required", [])
                and isinstance(value.get("views"), list)):
            for view in value["views"]:
                if isinstance(view, dict) and view.get("referenceVersionId") is None:
                    view.pop("referenceVersionId", None)
    return value


def _validator(schema):
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def _detail(error):
    if error.validator == "oneOf" and isinstance(error.instance, dict):
        # Report a failure in the selected branch, not an unrelated sibling's constraints.
        for field in ("action", "decision"):
            rules = [branch.get("properties", {}).get(field) for branch in error.validator_value]
            if not all(rule and ("const" in rule or "enum" in rule) for rule in rules):
                continue
            matches = [i for i, rule in enumerate(rules)
                       if field in error.instance and _validator(rule).is_valid(error.instance[field])]
            if len(matches) == 1:
                selected = next((item for item in error.context if item.schema_path[0] == matches[0]), None)
                if selected is not None:
                    return _detail(selected)
            elif not matches:
                discriminator = next((item for item in error.context
                                      if list(item.path) == [field] or item.validator == "required"
                                      and field not in error.instance and field in item.validator_value), None)
                if discriminator is not None:
                    return _detail(discriminator)
    # Include only field names declared by the schema, never arbitrary model keys.
    tokens = list(error.absolute_schema_path)
    names = {tokens[i + 1] for i, token in enumerate(tokens[:-1]) if token == "properties"}
    path = "$" + "".join(
        f"[{part}]" if isinstance(part, int) else f".{part}" if part in names else ".…"
        for part in error.absolute_path
    )
    if error.validator == "required":
        missing = next((key for key in error.validator_value if key not in error.instance), None)
        if missing is not None:
            return f"{path}.{missing} 缺少必填字段。"
    actual = _TYPE_NAMES.get(_JSON_TYPES.get(type(error.instance)), "未知类型")
    if error.validator == "type" and isinstance(error.validator_value, str):
        expected = _TYPE_NAMES.get(error.validator_value, "契约指定类型")
    else:
        expected = {"format": "符合指定格式的值", "enum": "允许的枚举值", "const": "指定值",
                    "additionalProperties": "仅含契约字段的对象", "oneOf": "符合其中一个契约分支的对象",
                    "minItems": "满足最少条目数的数组", "maxItems": "满足最多条目数的数组",
                    "maxLength": "满足最长限制的文本", "minLength": "满足最短长度的文本"}.get(error.validator, "符合字段约束的值")
    return f"{path} 期望{expected}，实际为{actual}。"


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("重复字段")
    return obj


def _unwrap(value, expected):
    if expected in ("object", "array") and isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            return None
    if expected == "array" and isinstance(value, (str, dict)):
        return [value]
    if expected in ("object", "string") and isinstance(value, list) and len(value) == 1:
        return value[0]
    if expected == "integer" and isinstance(value, str) and re.fullmatch(r"-?(?:0|[1-9][0-9]{0,17})", value):
        return int(value)
    return None


_KEY_ROLES = ("art_director", "director", "screenwriter", "storyboard_director", "script_reviewer",
              "image_prompt_reviewer", "image_reviewer")


def _schema_keys(schema, names):
    if isinstance(schema, dict):
        if isinstance(schema.get("properties"), dict):
            names.update(schema["properties"])
        for item in schema.values():
            _schema_keys(item, names)
    elif isinstance(schema, list):
        for item in schema:
            _schema_keys(item, names)
    return names


def _known_keys(value, names):
    """Rename a misspelled field only when exactly one unused contract field is a close match."""
    if isinstance(value, list):
        return [_known_keys(item, names) for item in value]
    if not isinstance(value, dict):
        return value
    renamed = {}
    for key, item in value.items():
        if key not in names and len(key) >= 5:
            matches = [name for name in names if name not in value and name not in renamed
                       and SequenceMatcher(None, key, name).ratio() >= 0.8]
            if len(matches) == 1:
                key = matches[0]
        if key in renamed:
            return value
        renamed[key] = _known_keys(item, names)
    return renamed


def _with_known_keys(value, schema, role):
    if role not in _KEY_ROLES or _validator(schema).is_valid(value):
        return value
    return _known_keys(value, _schema_keys(schema, set()))


def _local_value(raw, schema, role, version):
    value = _normalized(raw, schema, role, version)
    if role not in ("art_director", "director", "screenwriter", "storyboard_director", "script_reviewer"):
        return _with_known_keys(value, schema, role)
    validator = _validator(schema)
    if not isinstance(value, dict):
        decoded = _unwrap(value, "object")
        if not isinstance(decoded, dict):
            return value
        value = _normalized(decoded, schema, role, version)
        if not isinstance(value, dict):
            return None
    if (set(value) == {"data"} and isinstance(value["data"], dict) and not validator.is_valid(value)
            and "data" not in schema.get("properties", {})):
        value = _normalized(value["data"], schema, role, version)
    for error in list(validator.iter_errors(value)):
        if error.validator != "type" or not error.path:
            continue
        *ancestors, key = error.path
        if any(isinstance(field, str) and field.lower().endswith(("id", "ids")) for field in error.path):
            continue
        parent = value
        for field in ancestors:
            parent = parent[field]
        if (error.validator_value == "array" and isinstance(parent[key], str)
                and parent[key].lstrip().startswith(("{", "["))
                and error.schema.get("items", {}).get("type") == "string"):
            # A serialized list could itself be a literal line of text.
            continue
        replacement = _unwrap(parent[key], error.validator_value)
        if replacement is not None:
            parent[key] = replacement
    return _with_known_keys(_normalized(value, schema, role, version), schema, role)


def assess(raw, schema, role, step_version):
    try:
        value = _local_value(raw, schema, role, step_version)
        error = next(_validator(schema).iter_errors(value), None)
    except (Unresolvable, RecursionError):
        return None, "输出契约无法解析。"
    if error is not None:
        return None, _detail(error)
    if not isinstance(value, dict):
        return None, "$ 期望对象。"
    return value, ""


# The model may group existing clauses into separate visual checks. It cannot edit
# them or change any other field. Every boundary keeps the punctuation in place.
_BOUNDARIES = "。；，、！？;,.!?\n"


def repair_plan(raw, schema, role, version):
    if (role, version) != ("art_director", "art-asset-prompt-v1"):
        return None
    try:
        value = _local_value(raw, schema, role, version)
        errors = list(_validator(schema).iter_errors(value))
    except (Unresolvable, RecursionError):
        return None
    if not errors:
        return None
    indexes = []
    for error in errors:
        path = list(error.absolute_path)
        if (error.validator != "maxLength" or len(path) != 4 or path[0] != "views" or path[2:] != ["checks", 0]
                or len(value["views"][path[1]]["checks"]) != 1):
            return None
        text = error.instance
        max_items = schema["properties"]["views"]["items"]["properties"]["checks"].get("maxItems")
        if not isinstance(max_items, int):
            return None
        if (len(text) > max_items * error.validator_value or not any(mark in text[:-1] for mark in _BOUNDARIES)
                or any(len(part) > error.validator_value for part in re.split(f"(?<=[{re.escape(_BOUNDARIES)}])", text))):
            return None
        indexes.append(path[1])
    return value, indexes


def preserves_checks(plan, proposal, schema, role, version):
    try:
        proposal = _local_value(proposal, schema, role, version)
    except (Unresolvable, RecursionError):
        return False
    if not plan or not isinstance(proposal, dict):
        return False
    source, indexes = plan
    restored = deepcopy(proposal)
    try:
        for index in indexes:
            original = source["views"][index]["checks"]
            parts = restored["views"][index]["checks"]
            if (not isinstance(parts, list) or not all(isinstance(item, str) and item for item in parts)
                    or "".join(parts) != original[0] or any(item[-1] not in _BOUNDARIES for item in parts[:-1])):
                return False
            restored["views"][index]["checks"] = original
    except (TypeError, KeyError, IndexError):
        return False
    return restored == source
