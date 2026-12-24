"""Writes or checks the JSON Schemas that editors use to validate mission files.

python -m remedy.config.schema            # write schemas/
python -m remedy.config.schema --check    # exit 1 if a file is missing or stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from remedy.config.models import Mission, RepoOverrides

DEFAULT_DIR = Path(__file__).resolve().parents[3] / "schemas"
TARGETS: dict[str, type[BaseModel]] = {
    "mission.schema.json": Mission,
    "repo-overrides.schema.json": RepoOverrides,
}


def render(model: type[BaseModel]) -> str:
    schema: dict[str, Any] = model.model_json_schema()
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m remedy.config.schema")
    parser.add_argument("--check", action="store_true", help="compare, do not write")
    parser.add_argument(
        "--dir", type=Path, default=DEFAULT_DIR, help="output directory"
    )
    args = parser.parse_args(argv)

    stale: list[str] = []
    for name, model in TARGETS.items():
        path = args.dir / name
        wanted = render(model)
        if args.check:
            current = path.read_text(encoding="utf-8") if path.is_file() else None
            if current != wanted:
                stale.append(name)
        else:
            args.dir.mkdir(parents=True, exist_ok=True)
            path.write_text(wanted, encoding="utf-8")
            print(f"wrote {path}")
    if stale:
        print("out of date: " + ", ".join(stale), file=sys.stderr)
        print("run: python -m remedy.config.schema", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
