"""Unit tests for payload schema extractor."""

import json
from app.services.schema_extractor import extract_payload_schema


def test_nested_object_paths_and_types():
    payload = json.dumps({
        "user": {
            "name": "Alice",
            "age": 30,
            "active": True,
            "score": 98.6,
        }
    })
    schema = extract_payload_schema(payload, "application/json")
    assert schema is not None
    assert schema["user"] == {"object"}
    assert schema["user.name"] == {"string"}
    assert schema["user.age"] == {"integer"}
    assert schema["user.active"] == {"boolean"}
    assert schema["user.score"] == {"number"}


def test_array_of_objects_path():
    payload = json.dumps({
        "items": [
            {"sku": "SKU-100", "qty": 2},
            {"sku": "SKU-200", "qty": 5},
        ]
    })
    schema = extract_payload_schema(payload, "application/json")
    assert schema is not None
    assert schema["items"] == {"array"}
    assert schema["items[]"] == {"object"}
    assert schema["items[].sku"] == {"string"}
    assert schema["items[].qty"] == {"integer"}


def test_mixed_array_element_types_merge():
    payload = json.dumps({
        "tags": ["admin", 123, True]
    })
    schema = extract_payload_schema(payload, "application/json")
    assert schema is not None
    assert schema["tags"] == {"array"}
    assert schema["tags[]"] == {"string", "integer", "boolean"}


def test_empty_array_records_array_only():
    payload = json.dumps({
        "items": []
    })
    schema = extract_payload_schema(payload, "application/json")
    assert schema is not None
    assert schema["items"] == {"array"}
    assert "items[]" not in schema


def test_null_value_records_null():
    payload = json.dumps({
        "deleted_at": None
    })
    schema = extract_payload_schema(payload, "application/json")
    assert schema is not None
    assert schema["deleted_at"] == {"null"}


def test_top_level_array():
    payload = json.dumps([
        {"id": 1, "name": "Item A"},
        {"id": 2, "name": "Item B"},
    ])
    schema = extract_payload_schema(payload, "application/json")
    assert schema is not None
    assert schema["[]"] == {"object"}
    assert schema["[].id"] == {"integer"}
    assert schema["[].name"] == {"string"}


def test_form_encoded_payload():
    payload = "user_name=alice&event_type=order.created&duplicate_key=one&duplicate_key=two"
    schema = extract_payload_schema(payload, "application/x-www-form-urlencoded")
    assert schema is not None
    assert schema["user_name"] == {"string"}
    assert schema["event_type"] == {"string"}
    assert schema["duplicate_key"] == {"string"}


def test_invalid_json_returns_none():
    payload = "{\"invalid_json: true"
    schema = extract_payload_schema(payload, "application/json")
    assert schema is None


def test_unsupported_content_type_returns_none():
    payload = "plain text message"
    schema = extract_payload_schema(payload, "text/plain")
    assert schema is None


def test_missing_content_type_with_valid_json():
    payload = json.dumps({"action": "ping", "count": 1})
    schema = extract_payload_schema(payload, None)
    assert schema is not None
    assert schema["action"] == {"string"}
    assert schema["count"] == {"integer"}


def test_missing_content_type_with_form_data():
    payload = "action=ping&count=1"
    schema = extract_payload_schema(payload, None)
    assert schema is not None
    assert schema["action"] == {"string"}
    assert schema["count"] == {"string"}


def test_depth_cap_stops_recursion():
    payload = json.dumps({
        "l1": {
            "l2": {
                "l3": "deep_val"
            }
        }
    })
    schema = extract_payload_schema(payload, "application/json", max_depth=2)
    assert schema is not None
    assert schema["l1"] == {"object"}
    assert schema["l1.l2"] == {"object"}
    assert "l1.l2.l3" not in schema


def test_field_cap_stops_adding_new_paths():
    payload = json.dumps({
        "f1": 1,
        "f2": 2,
        "f3": 3,
        "f4": 4,
    })
    schema = extract_payload_schema(payload, "application/json", max_fields=2)
    assert schema is not None
    assert len(schema) == 2


def test_oversized_payload_returns_none():
    payload = json.dumps({"data": "x" * 1000})
    schema = extract_payload_schema(payload, "application/json", max_payload_bytes=100)
    assert schema is None


def test_path_longer_than_512_is_skipped():
    long_key = "k" * 513
    payload = json.dumps({
        long_key: "value",
        "short_key": "ok",
    })
    schema = extract_payload_schema(payload, "application/json")
    assert schema is not None
    assert long_key not in schema
    assert schema["short_key"] == {"string"}
