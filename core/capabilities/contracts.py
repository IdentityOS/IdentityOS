"""Runtime validation for capability skill contracts.

The project intentionally supports a small, dependency-free JSON Schema
subset.  Tool definitions and invocation validation therefore share the
same contract instead of letting model calls reach handlers unchecked.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any


class CapabilityContractError(ValueError):
    """Raised when capability parameters violate a skill contract."""


_PYTHON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
    "null": (type(None),),
}


def model_tool_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a provider-facing copy where optional values accept ``null``.

    Some tool-calling models represent an omitted optional argument as an
    explicit JSON ``null``.  Strict providers validate that generation before
    the runtime can apply a handler default, so optional properties must admit
    null at the provider boundary.  The runtime contract remains unchanged.
    """
    result = deepcopy(schema)
    _make_optional_properties_nullable(result)
    return result


def _coerce_value(name: str, value: Any, schema: dict[str, Any]) -> Any:
    """Coerce common string representations to proper types based on schema."""
    if not isinstance(value, str):
        return value
    expected = schema.get("type")
    if expected == "boolean":
        lower = value.lower().strip()
        if lower in ("true", "1", "yes", "on"):
            return True
        if lower in ("false", "0", "no", "off"):
            return False
    if expected == "integer":
        try:
            return int(value)
        except ValueError:
            pass
    if expected == "number":
        try:
            return float(value)
        except ValueError:
            pass
    return value


def normalize_parameters(
    schema: dict[str, Any], params: dict[str, Any]
) -> dict[str, Any]:
    """Drop model-emitted nulls for optional arguments before validation.

    A null explicitly allowed by the runtime schema is preserved.  Required
    arguments are also preserved so normal contract validation rejects them.

    Also performs basic type coercion (string "true" -> bool, string "123" -> int, etc.)
    """
    if not isinstance(params, dict) or not schema:
        return dict(params)
    normalized = _normalize_object(schema, params)
    # Apply type coercion for string inputs from model
    properties = schema.get("properties", {})
    for name, value in normalized.items():
        prop = properties.get(name)
        if prop:
            normalized[name] = _coerce_value(name, value, prop)
    return normalized


def _make_optional_properties_nullable(schema: Any) -> None:
    if not isinstance(schema, dict):
        return

    if schema.get("type") == "object" or "properties" in schema:
        required = set(schema.get("required", []))
        for name, prop in schema.get("properties", {}).items():
            if name not in required and isinstance(prop, dict):
                prop_type = prop.get("type")
                if isinstance(prop_type, str) and prop_type != "null":
                    prop["type"] = [prop_type, "null"]
                elif isinstance(prop_type, list) and "null" not in prop_type:
                    prop["type"] = [*prop_type, "null"]
            _make_optional_properties_nullable(prop)

    _make_optional_properties_nullable(schema.get("items"))


def _normalize_object(schema: dict[str, Any], value: dict[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))
    normalized: dict[str, Any] = {}
    for name, item in value.items():
        prop = properties.get(name)
        if (
            item is None
            and name not in required
            and isinstance(prop, dict)
            and not _allows_null(prop)
        ):
            continue
        if isinstance(item, dict) and isinstance(prop, dict):
            normalized[name] = _normalize_object(prop, item)
        else:
            normalized[name] = item
    return normalized


def _allows_null(schema: dict[str, Any]) -> bool:
    expected = schema.get("type")
    return expected == "null" or (
        isinstance(expected, list) and "null" in expected
    )


def validate_parameters(schema: dict[str, Any], params: dict[str, Any]) -> None:
    """Validate *params* against the supported object-schema subset."""
    if not isinstance(params, dict):
        raise CapabilityContractError("parameters must be an object")
    if not schema:
        return
    if schema.get("type", "object") != "object":
        raise CapabilityContractError("top-level skill schema must be an object")

    properties = schema.get("properties", {})
    required = schema.get("required", [])
    missing = [name for name in required if name not in params]
    if missing:
        raise CapabilityContractError(
            "missing required parameter(s): " + ", ".join(sorted(missing))
        )

    if schema.get("additionalProperties", True) is False:
        extras = sorted(set(params) - set(properties))
        if extras:
            raise CapabilityContractError(
                "unexpected parameter(s): " + ", ".join(extras)
            )

    for name, value in params.items():
        prop = properties.get(name)
        if prop is None:
            continue
        _validate_value(name, value, prop)


def _validate_value(name: str, value: Any, schema: dict[str, Any]) -> None:
    expected = schema.get("type")
    expected_types = [expected] if isinstance(expected, str) else expected
    if isinstance(expected_types, list) and all(
        item in _PYTHON_TYPES for item in expected_types
    ):
        valid = any(isinstance(value, _PYTHON_TYPES[item]) for item in expected_types)
        if any(item in ("integer", "number") for item in expected_types) and isinstance(value, bool):
            valid = False
        if not valid:
            expected_label = " or ".join(str(item) for item in expected_types)
            raise CapabilityContractError(
                f"parameter '{name}' must be {expected_label}, got {type(value).__name__}"
            )

    if "enum" in schema and value not in schema["enum"]:
        allowed = ", ".join(repr(item) for item in schema["enum"])
        raise CapabilityContractError(f"parameter '{name}' must be one of: {allowed}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise CapabilityContractError(
                f"parameter '{name}' must be >= {schema['minimum']}"
            )
        if "maximum" in schema and value > schema["maximum"]:
            raise CapabilityContractError(
                f"parameter '{name}' must be <= {schema['maximum']}"
            )

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise CapabilityContractError(
                f"parameter '{name}' must contain at least {schema['minLength']} character(s)"
            )
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise CapabilityContractError(
                f"parameter '{name}' must contain at most {schema['maxLength']} character(s)"
            )

def recover_unambiguous_tool_envelope(
    schema: dict[str, Any], params: dict[str, Any], tool_name: str | None = None
) -> dict[str, Any]:
    """Recover one extra wrapper only when its payload matches a strict schema.

    Preserve valid flat arguments, including declared "params", "parameters"
    or "task" fields. Never merge competing representations, guess missing
    fields or discard an unexpected key. Invalid arguments remain invalid and
    are rejected by the registry.

    Two shapes are recovered:

    * a single ``params``/``parameters`` object;
    * the OpenAI function-object echo some small models emit:
      ``{"type": "function", "function": <selected name>, "parameters": {...}}``.

    The echo is accepted only for the exact selected tool name and an exact
    three-key envelope, so a model cannot redirect the call or smuggle a second
    argument set alongside the payload.
    """
    if not isinstance(params, dict):
        return params

    if len(params) == 3 and params.get("type") == "function":
        declared = params.get("function")
        declared_name = declared.get("name") if isinstance(declared, dict) else declared
        names = {tool_name, tool_name.replace("__", ".") if tool_name else None}
        if tool_name and declared_name in names and isinstance(params.get("parameters"), dict):
            inner = params["parameters"]
            try:
                validate_parameters(schema, normalize_parameters(schema, inner))
            except CapabilityContractError:
                return params
            return dict(inner)

    if schema.get("additionalProperties", True) is not False or len(params) != 1:
        return params
    name, inner = next(iter(params.items()))
    if (name not in ("params", "parameters") or name in schema.get("properties", {})
            or not isinstance(inner, dict)):
        return params
    try:
        validate_parameters(schema, normalize_parameters(schema, inner))
    except CapabilityContractError:
        return params
    return dict(inner)
