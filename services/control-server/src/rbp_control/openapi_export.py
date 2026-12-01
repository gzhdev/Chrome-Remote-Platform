"""Export OpenAPI 3.1 schema for rbp-api cleanly into docs/openapi.json."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rbp_control.api.app import create_api_app
from rbp_control.config import ControlSettings


def build_openapi_spec() -> dict[str, Any]:
    app = create_api_app(ControlSettings(), enable_leader_tasks=False)
    return app.openapi()


def export_openapi(target: Path) -> Path:
    spec = build_openapi_spec()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(spec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target


if __name__ == "__main__":
    default_out = Path(__file__).resolve().parents[4] / "docs" / "openapi.json"
    out = export_openapi(default_out)
    print(f"Exported OpenAPI schema to {out}")
