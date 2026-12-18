"""Validate saved model evidence without including provider text in diagnostics."""

import json
import re
from copy import deepcopy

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


def _resolve(schema, root):
    while isinstance(schema, dict) and isinstance(schema.get("$ref"), str) and schema["$ref"].startswith("#/"):
        target = root
        for part in schema["$ref"][2:].split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        schema = target
    return schema if isinstance(schema, dict) else {}


def _fits(branch, value, root):
    """Whether no discriminating const or enum in the branch contradicts the instance."""
    if not isinstance(value, dict):
        return True
    for name, rule in (_resolve(branch, root).get("properties") or {}).items():
        rule = _resolve(rule, root)
        if name in value and ("const" in rule and value[name] != rule["const"]
                              or "enum" in rule and value[name] not in rule["enum"]):
            return False
    return True


def _branches(schema, root, value=None):
    """The schema plus every allOf branch and each oneOf/anyOf branch the instance can still select."""
    schema = _resolve(schema, root)
    found = [schema]
    for branch in schema.get("allOf", ()):
        found.extend(_branches(branch, root, value))
    for key in ("oneOf", "anyOf"):
        for branch in schema.get(key, ()):
            if _fits(branch, value, root):
                found.extend(_branches(branch, root, value))
    return found


def _edit_distance(left, right):
    previous = list(range(len(right) + 1))
    for i, a in enumerate(left, 1):
        current = [i]
        for j, b in enumerate(right, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (a != b)))
        previous = current
    return previous[-1]


# Endings whose meaning a value cannot show: an identifier or a unit. A rename may never add, drop or change one,
# so 5 in estimatedDurationS never becomes 5 milliseconds, and locationID never becomes the location text.
_MEANINGFUL_ENDINGS = frozenset({"ids", "id", "seconds", "secs", "sec", "minutes", "mins", "min", "hours", "ms", "us",
                                 "ns", "percent", "pct", "px", "deg", "cm", "mm"})
# One-letter units count only as a capitalised camelCase ending (durationS); a plain plural s is not a unit.
_LETTER_UNITS = frozenset({"s", "h"})


def _changes_meaning(key, name):
    """True when two names differ in, or only by, an identifier or unit ending (letter case aside)."""
    folded_key, folded_name = key.casefold(), name.casefold()
    shared = 0
    while shared < min(len(key), len(name)) and folded_key[shared] == folded_name[shared]:
        shared += 1
    for original, folded in ((key, folded_key), (name, folded_name)):
        tail = folded[shared:]
        if tail in _MEANINGFUL_ENDINGS or (tail in _LETTER_UNITS and original[shared].isupper()):
            return True
    return False


def _misspelling(key, name):
    # Same leading letters and at most two edits; unrelated words such as allocation/location differ early.
    if _changes_meaning(key, name):
        return False
    key, name = key.casefold(), name.casefold()
    longer, shorter = (key, name) if len(key) >= len(name) else (name, key)
    return (len(shorter) >= 6 and key[:3] == name[:3] and len(longer) - len(shorter) <= 2
            and _edit_distance(key, name) <= 2)


def _known_keys(value, schema, root):
    """Rename a misspelled field only to the one unused field its own object contract declares."""
    branches = _branches(schema, root, value)
    if isinstance(value, list):
        items = [branch["items"] for branch in branches if isinstance(branch.get("items"), dict)]
        return [_known_keys(item, {"anyOf": items}, root) for item in value] if items else value
    if not isinstance(value, dict):
        return value
    properties = {}
    for branch in branches:
        for name, sub in (branch.get("properties") or {}).items():
            properties.setdefault(name, []).append(sub)
    claims = {}
    for key in value:
        if key not in properties:
            matches = [name for name in properties if name not in value and _misspelling(key, name)]
            if len(matches) == 1:
                claims.setdefault(matches[0], []).append(key)
    renames = {keys[0]: name for name, keys in claims.items() if len(keys) == 1}
    return {
        renames.get(key, key): _known_keys(item, {"anyOf": properties.get(renames.get(key, key), [])}, root)
        for key, item in value.items()
    }


def _with_known_keys(value, schema, role):
    if role not in _KEY_ROLES or _validator(schema).is_valid(value):
        return value
    return _known_keys(value, schema, schema)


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
