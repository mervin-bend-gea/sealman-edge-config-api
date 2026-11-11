"""
Structural JSON templating for module configurations.

A template is a JSON object whose string values may contain placeholders:

- ``${name}``          a declared variable (user input, falling back to its default); type ``text``
                       is a string entered in a multi-line field
- ``${device.field}``  a read-only device metadata field (dotted path into ``device_data``)
- ``$${``              a literal ``${``

A string that consists of exactly one placeholder keeps the value's JSON type, otherwise the
value is interpolated as text. An optional variable without value or default removes the
key (or list item) it stands in for. Keys are never substituted.

``$ref`` and ``$secret`` are reserved for later versions (sub-templates, secrets) and rejected.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

VARIABLE_TYPES = ("string", "text", "number", "integer", "boolean", "enum")
RESERVED_KEYS = ("$ref", "$secret")
DEVICE_PREFIX = "device."

_TOKEN_RE = re.compile(r"\$\$\{|\$\{([^{}]*)\}")
_WHOLE_RE = re.compile(r"\$\{([^{}]*)\}")
_VARIABLE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DEVICE_PATH_RE = re.compile(r"device(\.[A-Za-z0-9_\-]+)+")


class _Omit:
    def __repr__(self) -> str:
        return "OMIT"


OMIT = _Omit()


def finding(path: str, level: str, code: str, message: str) -> Dict[str, str]:
    return {"path": path, "level": level, "code": code, "message": message}


def has_errors(findings: Iterable[Dict[str, str]]) -> bool:
    return any(f["level"] == "error" for f in findings)


def pointer(parts: Iterable[Any]) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def _walk_strings(node: Any, path: Tuple[Any, ...] = ()):
    """Yields (path, string) for every string value and (path, key) markers for keys."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield ("key", path + (key,), key)
            yield from _walk_strings(value, path + (key,))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _walk_strings(value, path + (index,))
    elif isinstance(node, str):
        yield ("value", path, node)


def _placeholders(text: str) -> List[str]:
    return [m.group(1) for m in _TOKEN_RE.finditer(text) if m.group(0) != "$${"]


def _valid_reference(ref: str) -> bool:
    return bool(_VARIABLE_NAME_RE.fullmatch(ref) or _DEVICE_PATH_RE.fullmatch(ref))


def references(body: Any) -> Dict[str, List[str]]:
    """Variable and device field references used in a template body."""
    variables, device = set(), set()
    for kind, _, text in _walk_strings(body):
        if kind != "value":
            continue
        for ref in _placeholders(text):
            if ref.startswith(DEVICE_PREFIX) and _DEVICE_PATH_RE.fullmatch(ref):
                device.add(ref[len(DEVICE_PREFIX):])
            elif _VARIABLE_NAME_RE.fullmatch(ref):
                variables.add(ref)
    return {"variables": sorted(variables), "device": sorted(device)}


def coerce(value: Any, decl: Dict[str, Any]) -> Any:
    """Converts a supplied value to the declared type. Raises ValueError with a readable message."""
    var_type = decl.get("type", "string")
    if var_type in ("string", "text"):
        if isinstance(value, str):
            return value
        raise ValueError("expected a string")
    if var_type == "number":
        if isinstance(value, bool):
            raise ValueError("expected a number")
        if isinstance(value, (int, float)):
            return value
        if isinstance(value, str):
            try:
                number = float(value.strip())
            except ValueError:
                raise ValueError("expected a number") from None
            return int(number) if number.is_integer() and "." not in value and "e" not in value.lower() else number
        raise ValueError("expected a number")
    if var_type == "integer":
        if isinstance(value, bool):
            raise ValueError("expected an integer")
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError:
                raise ValueError("expected an integer") from None
        raise ValueError("expected an integer")
    if var_type == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return value.strip().lower() == "true"
        raise ValueError("expected true or false")
    if var_type == "enum":
        options = decl.get("options") or []
        if value in options:
            return value
        for option in options:
            if isinstance(value, str) and str(option) == value:
                return option
        raise ValueError(f"must be one of {', '.join(map(str, options))}")
    raise ValueError(f"unknown type '{var_type}'")


def lint(body: Any, variables: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Static checks of a template (no values, no device)."""
    findings: List[Dict[str, str]] = []
    if not isinstance(body, dict):
        findings.append(finding("", "error", "body-not-object", "The template body must be a JSON object"))

    declared: Dict[str, Dict[str, Any]] = {}
    for index, decl in enumerate(variables):
        path = f"/variables/{index}"
        name = decl.get("name")
        if not isinstance(name, str) or not _VARIABLE_NAME_RE.fullmatch(name):
            findings.append(finding(path, "error", "bad-variable-name",
                                    f"Variable name '{name}' must be a letter or _ followed by letters, digits or _"))
            continue
        if name == "device":
            findings.append(finding(path, "error", "reserved-variable-name", "'device' is reserved for device metadata"))
            continue
        if name in declared:
            findings.append(finding(path, "error", "duplicate-variable", f"Variable '{name}' is declared twice"))
            continue
        declared[name] = decl
        var_type = decl.get("type", "string")
        if var_type not in VARIABLE_TYPES:
            findings.append(finding(path, "error", "bad-variable-type", f"Variable '{name}' has unknown type '{var_type}'"))
            continue
        if var_type == "enum" and not decl.get("options"):
            findings.append(finding(path, "error", "enum-without-options", f"Enum variable '{name}' needs options"))
            continue
        if decl.get("default") is not None:
            try:
                coerce(decl["default"], decl)
            except ValueError as exc:
                findings.append(finding(path, "error", "bad-default", f"Default of '{name}': {exc}"))

    used = set()
    for kind, path, text in _walk_strings(body):
        if kind == "key":
            if text in RESERVED_KEYS:
                findings.append(finding(pointer(path), "error", "reserved-key",
                                        f"'{text}' is reserved for a later version and not supported yet"))
            elif _placeholders(text):
                findings.append(finding(pointer(path), "warning", "placeholder-in-key",
                                        "Placeholders in keys are not substituted"))
            continue
        for ref in _placeholders(text):
            if not _valid_reference(ref):
                findings.append(finding(pointer(path), "error", "bad-placeholder", f"'${{{ref}}}' is not a valid placeholder"))
            elif ref.startswith(DEVICE_PREFIX):
                continue
            elif ref not in declared:
                findings.append(finding(pointer(path), "error", "unknown-variable", f"Variable '{ref}' is not declared"))
            else:
                used.add(ref)

    for index, decl in enumerate(variables):
        if decl.get("name") in declared and decl["name"] not in used:
            findings.append(finding(f"/variables/{index}", "warning", "unused-variable",
                                    f"Variable '{decl['name']}' is not used in the body"))
    return findings


def _text(value: Any) -> str:
    if value is OMIT or value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


class _Renderer:
    def __init__(self, variables: List[Dict[str, Any]], values: Dict[str, Any], device: Optional[Dict[str, Any]]):
        self.findings: List[Dict[str, str]] = []
        self.device = device
        self.scope: Dict[str, Any] = {}
        declared = {d["name"]: d for d in variables if isinstance(d.get("name"), str)}
        for name in values:
            if name not in declared:
                self.findings.append(finding(f"/values/{name}", "warning", "unknown-value",
                                             f"Value '{name}' is not a declared variable and is ignored"))
        for name, decl in declared.items():
            supplied = values.get(name)
            if supplied is not None and supplied != "":
                try:
                    self.scope[name] = coerce(supplied, decl)
                except ValueError as exc:
                    self.findings.append(finding(f"/values/{name}", "error", "bad-value", f"'{name}': {exc}"))
                    self.scope[name] = OMIT
            elif decl.get("default") is not None:
                try:
                    self.scope[name] = coerce(decl["default"], decl)
                except ValueError:
                    self.scope[name] = OMIT
            elif decl.get("required", True):
                self.findings.append(finding(f"/values/{name}", "error", "missing-variable",
                                             f"'{decl.get('label') or name}' is required"))
                self.scope[name] = OMIT
            else:
                self.scope[name] = OMIT

    def _resolve(self, ref: str, path: Tuple[Any, ...]) -> Any:
        if ref.startswith(DEVICE_PREFIX):
            node: Any = self.device
            if node is None:
                self.findings.append(finding(pointer(path), "error", "missing-device-field",
                                             f"'{ref}': the device has no metadata"))
                return OMIT
            for part in ref[len(DEVICE_PREFIX):].split("."):
                if not isinstance(node, dict) or part not in node:
                    self.findings.append(finding(pointer(path), "error", "missing-device-field",
                                                 f"'{ref}' is not set on this device"))
                    return OMIT
                node = node[part]
            return node
        return self.scope.get(ref, OMIT)

    def _string(self, text: str, path: Tuple[Any, ...]) -> Any:
        whole = _WHOLE_RE.fullmatch(text)
        if whole and _valid_reference(whole.group(1)):
            return self._resolve(whole.group(1), path)

        def replace(match: re.Match) -> str:
            if match.group(0) == "$${":
                return "${"
            ref = match.group(1)
            return _text(self._resolve(ref, path)) if _valid_reference(ref) else match.group(0)

        return _TOKEN_RE.sub(replace, text)

    def node(self, node: Any, path: Tuple[Any, ...] = ()) -> Any:
        if isinstance(node, dict):
            out = {}
            for key, value in node.items():
                rendered = self.node(value, path + (key,))
                if rendered is not OMIT:
                    out[key] = rendered
            return out
        if isinstance(node, list):
            rendered_items = (self.node(v, path + (i,)) for i, v in enumerate(node))
            return [item for item in rendered_items if item is not OMIT]
        if isinstance(node, str):
            return self._string(node, path)
        return node


def render(
    body: Any,
    variables: List[Dict[str, Any]],
    values: Optional[Dict[str, Any]] = None,
    device: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, str]]]:
    """Renders a template. Returns (config, findings); config is None if the template itself is invalid."""
    findings = lint(body, variables)
    if has_errors(findings):
        return None, findings
    renderer = _Renderer(variables, values or {}, device)
    config = renderer.node(body)
    return config, findings + renderer.findings
