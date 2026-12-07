"""Deterministic source ZIP for the app watch Flex host (remote build); never deploys.

  python scripts/package_appwatch.py --output .build/appwatch/appwatch.zip
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentic_itops.app_watch import Pack  # noqa: E402

SUFFIXES = {".py", ".json", ".yaml", ".yml", ".md", ".sql", ".html", ".css"}
RUNTIME = ROOT / ".build" / "watch-reactive" / "r30-postmortem-projection" / "operator-worker-root" / ".runtime"


def requirements(path, seen=None):
    seen = set() if seen is None else seen
    path = path.resolve()
    if path in seen:
        return []
    seen.add(path)
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("-r "):
            out.extend(requirements(path.parent / line[3:], seen))
        elif line and not line.startswith("#"):
            out.append(line)
    return list(dict.fromkeys(out))


def package(output: Path) -> dict:
    entries = {}
    for directory in ("agentic_itops", "agents", "tools"):
        for path in (ROOT / directory).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix in SUFFIXES:
                entries[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    for name in ("function_app.py", "host.json"):
        entries[name] = (ROOT / "services" / "appwatch" / name).read_bytes()
    # Exact registered agent versions (receipt) + the bindings they were compiled with.
    for name in ("bindings.json", "registration-receipt.json", "runtime.json"):
        entries[f".runtime/{name}"] = (RUNTIME / name).read_bytes()
    entries["requirements.txt"] = ("\n".join(requirements(ROOT / "requirements-functions.txt")) + "\n").encode()
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for name, content in sorted(entries.items()):
            info = ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, content)
    return {"archive": str(output), "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            "files": len(entries), "pack_sha256": Pack.load().sha256}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    print(json.dumps(package(parser.parse_args().output)))
