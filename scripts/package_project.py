"""Build a source-only ZIP from an explicit allowlist, without clinical data."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
ROOT_FILES = (
    "README.md", "AGENTS.md", "GPT_REVIEW_STANDARD.md",
    "requirements.txt", "requirements-dev.txt", "config.json.example",
    ".env.example", ".gitignore", ".gitattributes",
)
TREES = {"scripts": {".py", ".sh"}, "tests": {".py"}, "docs": {".md", ".pdf"}}
PACKAGE_ROOT = "icu_patient_archive"


def source_files() -> list[Path]:
    files = [ROOT / name for name in ROOT_FILES]
    for directory, suffixes in TREES.items():
        files.extend(
            p for p in (ROOT / directory).rglob("*")
            if p.is_file() and p.suffix.lower() in suffixes
            and not any(part in {"__pycache__", ".pytest_cache", ".venv"}
                        for part in p.relative_to(ROOT).parts)
        )
    for path in files:
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(ROOT):
            raise ValueError(f"Missing or unsafe package source: {path.name}")
    return sorted(set(files), key=lambda path: path.relative_to(ROOT).as_posix())


def main() -> None:
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "releases" /
                        f"重症患者建档系统_源码_{now:%Y%m%d}.zip")
    args = parser.parse_args()
    target = args.output.resolve()
    if target.suffix.lower() != ".zip":
        parser.error("--output must end with .zip")
    checksum = target.with_suffix(target.suffix + ".sha256")
    if target.exists() or checksum.exists():
        parser.error("Output already exists; choose a new --output path")
    files = source_files()
    if target in files or checksum in files:
        parser.error("Output must not replace a source file")
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        commit = None
    manifest = {
        "package_kind": "source_only", "created_at": now.isoformat(),
        "base_git_commit": commit,
        "source": "Current working files; may include uncommitted changes.",
        "excludes": ["clinical data", "private configuration", "output", "git history",
                     "caches", "virtual environments", "historical backups"],
        "files": [],
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(target, "x", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for path in files:
            relative = path.relative_to(ROOT).as_posix()
            content = path.read_bytes()
            archive.writestr(f"{PACKAGE_ROOT}/{relative}", content)
            manifest["files"].append({
                "path": relative, "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            })
        archive.writestr(f"{PACKAGE_ROOT}/PACKAGE_MANIFEST.json",
                         json.dumps(manifest, ensure_ascii=False, indent=2))
    with ZipFile(target) as archive:
        bad_member = archive.testzip()
        if bad_member:
            raise RuntimeError(f"ZIP integrity check failed: {bad_member}")
        for item in manifest["files"]:
            content = archive.read(f"{PACKAGE_ROOT}/{item['path']}")
            if hashlib.sha256(content).hexdigest() != item["sha256"]:
                raise RuntimeError(f"Content hash mismatch: {item['path']}")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    checksum.write_text(f"{digest}  {target.name}\n", encoding="utf-8")
    print(json.dumps({"zip": str(target), "files": len(files),
                      "bytes": target.stat().st_size, "sha256": digest}, ensure_ascii=False))


if __name__ == "__main__":
    main()
