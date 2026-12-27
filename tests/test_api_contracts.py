"""Verify the published method/parameter contract without invoking any live capability."""

import re
from collections import Counter

from shadow_mdc.api import app
from shadow_mdc.skill_api import CAPABILITIES


def test_openapi_has_one_operation_id_per_method() -> None:
    paths = app.openapi()["paths"]
    identifiers = Counter(
        operation["operationId"] for methods in paths.values() for operation in methods.values()
    )
    assert not [key for key, count in identifiers.items() if count != 1]


def test_operator_catalog_targets_and_inputs_match_the_http_schema() -> None:
    schema = app.openapi()
    operations = {
        (re.sub(r"\{[^}]+\}", "{}", path), method): operation
        for path, methods in schema["paths"].items()
        for method, operation in methods.items()
    }
    assert len({item.name for item in CAPABILITIES}) == len(CAPABILITIES)
    for capability in CAPABILITIES:
        fields = set(capability.model.model_fields)
        path = capability.path
        if capability.path_key:
            fields.remove(capability.path_key)
            path = path.replace("{" + capability.path_key + "}", "{}")
        operation = operations[path, capability.method.lower()]
        if capability.method == "GET":
            parameters = [item for item in operation.get("parameters", []) if item["in"] == "query"]
            assert fields <= {item["name"] for item in parameters}, capability.name
            assert {item["name"] for item in parameters if item.get("required")} <= fields, capability.name
        elif "requestBody" in operation:
            body = operation["requestBody"]["content"]["application/json"]["schema"]
            if "$ref" in body:
                target = schema["components"]["schemas"][body["$ref"].split("/")[-1]]
                assert fields <= target.get("properties", {}).keys(), capability.name
                assert set(target.get("required", ())) <= fields, capability.name
