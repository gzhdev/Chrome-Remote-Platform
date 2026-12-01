"""Export JSON Schemas for RBP protocol models into docs/protocol/."""

from __future__ import annotations

import json
from pathlib import Path

from rbp_protocol.errors import ErrorResponse
from rbp_protocol.messages import PAYLOAD_MODELS, ControlEnvelope


def export_schemas(out_dir: Path) -> list[Path]:
    """Write ControlEnvelope, ErrorResponse, and all payload JSON Schemas to out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    models: dict[str, dict[str, object]] = {
        "control-envelope": ControlEnvelope.model_json_schema(),
        "error-response": ErrorResponse.model_json_schema(),
    }
    for msg_type, model_cls in PAYLOAD_MODELS.items():
        models[f"payload-{msg_type.value.lower()}"] = model_cls.model_json_schema()

    for name, schema in sorted(models.items()):
        target = out_dir / f"{name}.schema.json"
        target.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        written.append(target)

    return written


def main() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    out_dir = repo_root / "docs" / "protocol"
    files = export_schemas(out_dir)
    print(f"Exported {len(files)} JSON Schema files to {out_dir}")


if __name__ == "__main__":
    main()
