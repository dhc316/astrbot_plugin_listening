"""Build a small install ZIP using an explicit runtime file allowlist."""

from __future__ import annotations

import hashlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parents[1]
version = next(
    line.split(":", 1)[1].strip().lstrip("v")
    for line in (root / "metadata.yaml").read_text(encoding="utf-8").splitlines()
    if line.startswith("version:")
)
output = root.parent / f"astrbot_plugin_listening_v{version}.zip"
files = (
    "__init__.py",
    "main.py",
    "config.py",
    "state.py",
    "judge.py",
    "metadata.yaml",
    "_conf_schema.json",
    "requirements.txt",
    "logo.png",
    "LICENSE",
    "README.md",
    "VALIDATION.md",
)
with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
    for name in files:
        archive.write(root / name, f"astrbot_plugin_listening/{name}")
print(f"Created {output} ({output.stat().st_size} bytes)")
print("SHA256 " + hashlib.sha256(output.read_bytes()).hexdigest())
