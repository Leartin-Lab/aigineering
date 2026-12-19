"""Deterministic JSON output shape checks for matching and qualification."""

from __future__ import annotations

from collections.abc import Mapping
import json
import math


def _output_shape_error(value: object, shape: object, path: str = "$") -> str | None:
    """Validate the deliberately small deterministic JSON shape language."""
    if shape == "string":
        return None if isinstance(value, str) else f"{path} must be a string"
    if shape == "nonempty_string":
        return (
            None
            if isinstance(value, str) and bool(value.strip())
            else f"{path} must be a non-empty string"
        )
    if shape == "number":
        is_finite_number = (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and math.isfinite(value)
        )
        return None if is_finite_number else f"{path} must be a finite number"
    if shape == "boolean":
        return None if isinstance(value, bool) else f"{path} must be a boolean"
    if isinstance(shape, Mapping):
        if not isinstance(value, Mapping):
            return f"{path} must be an object"
        if set(value) != set(shape):
            expected = sorted(str(key) for key in shape)
            return f"{path} keys must be exactly {expected}"
        for key in sorted(shape, key=str):
            error = _output_shape_error(value[key], shape[key], f"{path}.{key}")
            if error is not None:
                return error
        return None
    if isinstance(shape, (list, tuple)) and len(shape) == 1:
        if not isinstance(value, list) or not value:
            return f"{path} must be a non-empty array"
        for index, item in enumerate(value):
            error = _output_shape_error(item, shape[0], f"{path}[{index}]")
            if error is not None:
                return error
        return None
    return f"{path} uses an unsupported output shape"


def _reject_non_finite_json_constant(value: str):
    raise ValueError(f"non-finite JSON constant {value}")


def validate_output_shape(
    policy: Mapping[str, object], output_name: str, content: str
) -> None:
    """Reject content that violates an immutable deterministic output shape."""
    output_shapes = policy.get("output_shapes", {})
    if not isinstance(output_shapes, Mapping):
        raise ValueError("acceptance output_shapes must be an object")
    if output_name not in output_shapes:
        return
    try:
        output_value = json.loads(
            content, parse_constant=_reject_non_finite_json_constant
        )
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError("acceptance output shape requires valid JSON") from exc
    shape_error = _output_shape_error(output_value, output_shapes[output_name])
    if shape_error is not None:
        raise ValueError(f"acceptance output shape mismatch: {shape_error}")
