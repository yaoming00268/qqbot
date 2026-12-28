"""Export single-source-of-truth help/schema JSON snapshots from contracts.py for Rust CLI."""
from __future__ import annotations

import json
from pathlib import Path
import sys

SRC_ROOT = Path(__file__).resolve().parents[1]
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from console_tools.contracts import help_schema, schema  # noqa: E402


def _sanitize_portable(obj):
    if isinstance(obj, list):
        if len(obj) >= 2 and isinstance(obj[0], str) and obj[0].lower().endswith(("python.exe", "python", "python3")):
            if isinstance(obj[1], str) and obj[1].replace("\\", "/").endswith("/console_tools/cli.py"):
                return ["python", "src/console_tools/cli.py", *(_sanitize_portable(x) for x in obj[2:])]
        return [_sanitize_portable(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _sanitize_portable(v) for k, v in obj.items()}
    if isinstance(obj, str):
        import re
        out = re.sub(r"'[A-Za-z]:\\[^']*?python(?:\.exe)?'\s+'[A-Za-z]:\\[^']*?\\console_tools\\cli\.py'",
                     "'python' 'src/console_tools/cli.py'", obj, flags=re.I)
        out = re.sub(r"[A-Za-z]:\\[^\"'\s]*?\\console_tools\\cli\.py", "src/console_tools/cli.py", out, flags=re.I)
        out = re.sub(r"[A-Za-z]:\\[^\"'\s]*?python(?:\.exe)?", "python", out, flags=re.I)
        return out
    return obj


def main():
    out_dir = Path(__file__).resolve().parent / "src"
    out_dir.mkdir(parents=True, exist_ok=True)
    help_line = json.dumps(_sanitize_portable({"ok": True, **help_schema()}), ensure_ascii=False)
    schema_line = json.dumps(_sanitize_portable({"ok": True, **schema()}), ensure_ascii=False)
    (out_dir / "help_snapshot.json").write_text(help_line, encoding="utf-8")
    (out_dir / "schema_snapshot.json").write_text(schema_line, encoding="utf-8")
    print(f"Synced Rust CLI contract snapshots: help={len(help_line)}B, schema={len(schema_line)}B")


if __name__ == "__main__":
    main()
