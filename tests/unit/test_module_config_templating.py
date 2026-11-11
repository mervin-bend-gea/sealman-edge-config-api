import pytest

from routers.module_config import templating as t


VARS = [
    {"name": "host", "type": "string"},
    {"name": "port", "type": "integer"},
    {"name": "interval", "type": "number", "required": False},
    {"name": "secure", "type": "boolean"},
    {"name": "mode", "type": "enum", "options": ["fast", "slow"]},
]
FILLED = {"host": "10.0.0.5", "port": 4840, "secure": False, "mode": "slow"}


def codes(findings, level=None):
    return [f["code"] for f in findings if level is None or f["level"] == level]


def test_whole_placeholder_keeps_type_and_interpolation_makes_text():
    body = {"url": "opc.tcp://${host}:${port}", "port": "${port}", "secure": "${secure}", "mode": "${mode}"}
    config, findings = t.render(body, VARS, FILLED)
    assert config == {"url": "opc.tcp://10.0.0.5:4840", "port": 4840, "secure": False, "mode": "slow"}
    assert codes(findings, "error") == []


def test_a_variable_without_value_is_missing_there_are_no_defaults():
    config, findings = t.render({"p": "${port}", "m": "${mode}"}, VARS, {"host": "h"})
    assert {f["path"]: f["code"] for f in findings if f["level"] == "error"} == {
        "/values/port": "missing-variable", "/values/secure": "missing-variable", "/values/mode": "missing-variable"}
    # a `default` in an old stored declaration is ignored
    config, findings = t.render({"p": "${port}"}, [{"name": "port", "type": "integer", "default": 4840}], {})
    assert [f["code"] for f in findings if f["level"] == "error"] == ["missing-variable"]


def test_values_are_coerced_from_form_strings():
    body = {"port": "${port}", "secure": "${secure}", "interval": "${interval}"}
    config, _ = t.render(body, VARS, {"host": "h", "port": "4841", "secure": "true", "interval": "2.5", "mode": "fast"})
    assert config == {"port": 4841, "secure": True, "interval": 2.5}


def test_optional_without_value_removes_key_and_list_item():
    body = {"interval": "${interval}", "items": ["a", "${interval}"], "text": "every ${interval}s"}
    config, findings = t.render(body, VARS, FILLED)
    assert config == {"items": ["a"], "text": "every s"}
    assert codes(findings, "error") == []


def test_missing_required_and_bad_values_are_errors_with_pointers():
    config, findings = t.render({"a": "${host}", "b": "${port}", "c": "${mode}"}, VARS, {"port": "x", "mode": "medium", "secure": True})
    errors = {f["path"]: f["code"] for f in findings if f["level"] == "error"}
    assert errors == {"/values/host": "missing-variable", "/values/port": "bad-value", "/values/mode": "bad-value"}


def test_device_fields_resolve_nested_and_report_missing():
    body = {"site": "${device.city}", "line": "${device.location.line}", "x": "${device.missing}"}
    config, findings = t.render(body, [], {}, {"city": "Aachen", "location": {"line": 3}})
    assert config == {"site": "Aachen", "line": 3}
    assert [(f["path"], f["code"]) for f in findings] == [("/x", "missing-device-field")]
    _, findings = t.render({"site": "${device.city}"}, [], {}, None)
    assert codes(findings) == ["missing-device-field"]


def test_escape_and_foreign_runtime_syntax_pass_through():
    config, findings = t.render({"a": "$${host}", "b": "{{$ENV}}", "c": "cost: $5"}, [], {})
    assert config == {"a": "${host}", "b": "{{$ENV}}", "c": "cost: $5"}
    assert findings == []


def test_lint_reports_template_problems():
    body = {"$ref": "x", "a": "${undeclared}", "b": "${bad name}", "${k}": 1}
    variables = [
        {"name": "1bad"}, {"name": "device"}, {"name": "dup"}, {"name": "dup"},
        {"name": "e", "type": "enum"},
    ]
    found = codes(t.lint(body, variables))
    for code in ("reserved-key", "unknown-variable", "bad-placeholder", "placeholder-in-key", "bad-variable-name",
                 "reserved-variable-name", "duplicate-variable", "enum-without-options", "unused-variable"):
        assert code in found
    assert codes(t.lint([], [])) == ["body-not-object"]


def test_render_refuses_invalid_template_and_warns_on_unknown_values():
    config, findings = t.render({"a": "${nope}"}, [], {})
    assert config is None and "unknown-variable" in codes(findings)
    config, findings = t.render({"a": 1}, [], {"extra": 1})
    assert config == {"a": 1} and codes(findings, "warning") == ["unknown-value"]


def test_text_variables_are_multiline_strings_that_keep_their_type():
    variables = [{"name": "script", "type": "text"}]
    config, findings = t.render({"script": "${script}", "n": "line: ${script}"}, variables, {"script": "a\nb"})
    assert config == {"script": "a\nb", "n": "line: a\nb"}
    assert codes(findings, "error") == []
    _, findings = t.render({"script": "${script}"}, variables, {"script": 5})
    assert codes(findings, "error") == ["bad-value"]


def test_references():
    assert t.references({"a": "${x} ${device.city}", "b": ["${y}", "$${z}"]}) == {
        "variables": ["x", "y"], "device": ["city"]}


@pytest.mark.parametrize("decl,value,expected", [
    ({"type": "number"}, "5", 5), ({"type": "number"}, "5.5", 5.5), ({"type": "integer"}, 3.0, 3),
    ({"type": "enum", "options": [1, 2]}, "2", 2), ({"type": "boolean"}, "FALSE", False),
])
def test_coerce(decl, value, expected):
    assert t.coerce(value, decl) == expected


@pytest.mark.parametrize("decl,value", [
    ({"type": "string"}, 5), ({"type": "integer"}, True), ({"type": "integer"}, 1.5), ({"type": "boolean"}, "yes"),
])
def test_coerce_rejects(decl, value):
    with pytest.raises(ValueError):
        t.coerce(value, decl)
