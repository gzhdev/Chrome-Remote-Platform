"""Verify exported JSON Schemas in docs/protocol/ match Pydantic models."""

from __future__ import annotations

import json
from pathlib import Path

from rbp_protocol.errors import ErrorResponse
from rbp_protocol.messages import PAYLOAD_MODELS, ControlEnvelope


def test_exported_schemas_match_models() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    schema_dir = repo_root / "docs" / "protocol"
    expected: dict[str, dict[str, object]] = {
        "control-envelope": ControlEnvelope.model_json_schema(),
        "error-response": ErrorResponse.model_json_schema(),
    }
    for msg_type, model_cls in PAYLOAD_MODELS.items():
        expected[f"payload-{msg_type.value.lower()}"] = model_cls.model_json_schema()

    for name, schema in expected.items():
        path = schema_dir / f"{name}.schema.json"
        assert path.exists(), f"Missing exported schema: {path}"
        assert json.loads(path.read_text(encoding="utf-8")) == schema
