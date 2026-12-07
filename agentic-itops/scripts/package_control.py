"""Build the Control Center zip: the review source set plus control templates/static.

Usage: python scripts/package_control.py <output.zip>
"""
from pathlib import Path
import json
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from deployment.package import sources, write_zip  # noqa: E402


def main():
    files = sources(ROOT, "review")
    control = ROOT / "agentic_itops" / "control"
    for folder in ("templates", "static"):
        for path in sorted((control / folder).rglob("*")):
            if path.is_file():
                files[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    print(json.dumps(write_zip(Path(sys.argv[1]), files)))


if __name__ == "__main__":
    main()
