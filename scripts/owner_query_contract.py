"""The success schemas of the public contract, as JSON Schema, for checking a relayed response."""
from __future__ import annotations

from owner_query_e2e import require


def json_schema(node):
    """An OpenAPI 3.0 schema as JSON Schema, where null is a type of its own."""
    if isinstance(node, list):
        return [json_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    converted = {name: json_schema(value) for name, value in node.items() if name != "nullable"}
    return {"anyOf": [converted, {"type": "null"}]} if node.get("nullable") is True else converted


def response_schemas(document, successes):
    """The success schema of each operation in successes, which gives the success status by operation ID."""
    components = json_schema(document["components"])
    schemas = {}
    for path in document["paths"].values():
        for operation in path.values():
            name = operation.get("operationId") if isinstance(operation, dict) else None
            if name in successes:
                response = operation["responses"][str(successes[name])]
                if "$ref" in response:
                    response = document["components"]["responses"][response["$ref"].rsplit("/", 1)[-1]]
                schema = response["content"]["application/json"]["schema"]
                schemas[name] = {**json_schema(schema), "components": components}
    require(set(schemas) == set(successes), "CONTRACT_OPERATION_MISSING")
    return schemas


def read_schemas(context_path, successes):
    import yaml

    return response_schemas(yaml.safe_load((context_path / "openapi/core-api.yaml").read_text(encoding="utf-8-sig")), successes)


def problems(schema, body):
    """Where body differs from schema, without the values themselves."""
    from jsonschema import Draft202012Validator

    return [f"{'/'.join(map(str, error.absolute_path))}: {error.validator}"
            for error in Draft202012Validator(schema).iter_errors(body)]
