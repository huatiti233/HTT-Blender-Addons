"""Build standalone installable Blender add-on ZIP packages into dist/.

Each ZIP contains a single top-level Python package directory, its bundled
resources, README.md, and a verbatim copy of LICENSE (GPL-3.0-or-later).
Also runs a privacy/traceability audit before writing SHA256SUMS.txt.
"""
from __future__ import annotations

import ast
import hashlib
from pathlib import Path
import re
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
ADDONS_DIR = ROOT / "addons"
DIST_DIR = ROOT / "dist"
LICENSE_FILE = ROOT / "LICENSE"

FORBIDDEN_PATTERNS = [
    (re.compile(r"抖音|QQ群|微信群|联系作者", re.I), "private contact info"),
    (re.compile(r"_INTERNAL_SCHEMA_DIGEST|_validate_internal_schema|_TRACE_A|_FIELD_PROFILE_ID|_DATA_LAYOUT_REV"), "private traceability code"),
    (re.compile(r"[A-Za-z]:\\Users\\"), "local Windows user path"),
    (re.compile(r"sk-[A-Za-z0-9]{20,}"), "API key literal"),
]

SKIP_NAMES = {"__pycache__", ".DS_Store", "Thumbs.db"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".blend1", ".blend2"}


def read_bl_info(init_py: Path) -> dict:
    tree = ast.parse(init_py.read_text(encoding="utf-8"), filename=str(init_py))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "bl_info":
                    return ast.literal_eval(node.value)
    raise ValueError(f"bl_info not found in {init_py}")


def audit_addon(addon_dir: Path) -> None:
    for path in sorted(addon_dir.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_NAMES for part in path.parts) or path.suffix.lower() in SKIP_SUFFIXES:
            continue
        if path.suffix.lower() in {".py", ".md", ".txt", ".json", ".toml"}:
            text = path.read_text(encoding="utf-8")
            for pattern, reason in FORBIDDEN_PATTERNS:
                m = pattern.search(text)
                if m:
                    raise SystemExit(f"Audit failed ({reason}) in {path.relative_to(ROOT)}: {m.group(0)!r}")
            if path.suffix.lower() == ".py":
                ast.parse(text, filename=str(path))


def pack_addon(addon_dir: Path, out_dir: Path) -> Path:
    init_py = addon_dir / "__init__.py"
    if not init_py.is_file():
        raise SystemExit(f"Missing __init__.py in {addon_dir}")
    audit_addon(addon_dir)
    info = read_bl_info(init_py)
    version = ".".join(str(v) for v in info["version"])
    zip_name = f"{addon_dir.name}_v{version}.zip"
    zip_path = out_dir / zip_name

    # Deterministic timestamps for reproducible archives
    fixed_time = (2026, 12, 31, 0, 0, 0)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        files = sorted(
            p for p in addon_dir.rglob("*")
            if p.is_file()
            and not any(part in SKIP_NAMES for part in p.parts)
            and p.suffix.lower() not in SKIP_SUFFIXES
        )
        for file_path in files:
            arcname = f"{addon_dir.name}/{file_path.relative_to(addon_dir).as_posix()}"
            zi = zipfile.ZipInfo(arcname, date_time=fixed_time)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o100644 << 16
            zf.writestr(zi, file_path.read_bytes())

        # Bundle verbatim GPL-3.0-or-later license inside each standalone package
        lic_arc = f"{addon_dir.name}/LICENSE"
        zi = zipfile.ZipInfo(lic_arc, date_time=fixed_time)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = 0o100644 << 16
        zf.writestr(zi, LICENSE_FILE.read_bytes())

    return zip_path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    if not LICENSE_FILE.is_file():
        raise SystemExit("Missing root LICENSE file")
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    for old in DIST_DIR.glob("*.zip"):
        old.unlink()

    addon_dirs = sorted(p for p in ADDONS_DIR.iterdir() if p.is_dir() and (p / "__init__.py").is_file())
    if not addon_dirs:
        raise SystemExit("No add-ons found under addons/")

    rows: list[str] = []
    for addon_dir in addon_dirs:
        zp = pack_addon(addon_dir, DIST_DIR)
        digest = sha256_file(zp)
        size_mb = zp.stat().st_size / (1024 * 1024)
        rows.append(f"{digest}  {zp.name}")
        print(f"PACKED {zp.name:36s}  {size_mb:6.2f} MiB  {digest}")

    sums_path = DIST_DIR / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")
    print(f"WROTE  {sums_path.relative_to(ROOT)} ({len(rows)} entries)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
