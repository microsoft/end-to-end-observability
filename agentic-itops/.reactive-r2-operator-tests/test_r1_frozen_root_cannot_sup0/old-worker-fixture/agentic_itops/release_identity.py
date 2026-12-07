"""Deterministic packaged-source identity, captured before application imports.

This is authenticated application self-attestation, not hardware attestation or
a claim about the bytes of dependencies installed by the hosting platform.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import importlib.machinery
import importlib.util
from pathlib import Path, PurePosixPath
import re
import sys
from threading import RLock

_EXECUTED_CODE = sys._getframe().f_code

CONTENT_VERSION = "packaged-source-content-v1"
BUILD_VERSION = "running-build-v1"
ADMISSION_VERSION = "running-build-admission-v1"
MANIFEST_PATH = ".release/manifest.json"
PACKAGE_PATH = ".release/package.json"
ANCHOR_PATH = "agentic_itops/__init__.py"
ORIGINAL_INIT_PATH = "agentic_itops/_release_package_init.py"
SERVICES = frozenset({"worker", "worker-preflight", "tools", "publisher", "review", "bootstrap"})
MAX_FILES = 4096
MAX_FILE_BYTES = 8_000_000
MAX_TOTAL_BYTES = 64_000_000
MAX_MANIFEST_BYTES = 1_000_000
REASONS = frozenset({
    "startup_not_captured", "late_initialization", "manifest_missing", "invalid_manifest",
    "manifest_changed", "unsafe_path", "source_missing", "source_changed", "unexpected_source",
    "anchor_changed", "service_mismatch", "root_mismatch", "initialization_conflict", "io_failure",
    "loaded_code_mismatch", "preloaded_application_modules",
})


class BuildProofError(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise BuildProofError(reason)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _hash(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) is not None


def _path(value):
    _require(isinstance(value, str) and 0 < len(value) <= 256
             and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", value)
             and str(PurePosixPath(value)) == value
             and not any(part in (".", "..", "__pycache__") for part in value.split("/"))
             and all(not part.endswith(".") for part in value.split("/")), "unsafe_path")
    reserved = {"CON", "PRN", "AUX", "NUL"} | {f"{name}{index}" for name in ("COM", "LPT") for index in range(1, 10)}
    _require(not any(part.split(".")[0].upper() in reserved for part in value.split("/")), "unsafe_path")
    return value


def _decode(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            _require(key not in value, "invalid_manifest")
            value[key] = item
        return value
    def constant(_value):
        raise BuildProofError("invalid_manifest")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
        _require(_canonical(value) == raw, "invalid_manifest")
        return value
    except (UnicodeError, ValueError, TypeError, RecursionError) as exc:
        raise BuildProofError("invalid_manifest") from exc


def anchor_source(service, content_sha256):
    _require(service in SERVICES - {"bootstrap"} and _hash(content_sha256), "invalid_manifest")
    return (
        '"""Generated package startup anchor; capture before application imports."""\n'
        f"# Content manifest: {content_sha256}\n"
        "import importlib.util as _itops_util\n"
        "import os as _itops_os\n"
        "import sys as _itops_sys\n"
        "_itops_name = __name__ + '.release_identity'\n"
        "if _itops_name not in _itops_sys.modules:\n"
        "    _itops_file = _itops_os.path.join(_itops_os.path.dirname(__file__), 'release_identity.py')\n"
        "    _itops_spec = _itops_util.spec_from_file_location(_itops_name, _itops_file)\n"
        "    _itops_module = _itops_util.module_from_spec(_itops_spec)\n"
        "    _itops_sys.modules[_itops_name] = _itops_module\n"
        "    with open(_itops_file, 'rb') as _itops_stream:\n"
        "        exec(compile(_itops_stream.read(), _itops_file, 'exec', dont_inherit=True), _itops_module.__dict__)\n"
        "globals()['release_identity'] = _itops_sys.modules[_itops_name]\n"
        f"_itops_sys.modules[_itops_name].bootstrap_package(__file__, service={service!r})\n"
        "from ._release_package_init import *\n"
        "from ._release_package_init import __all__, __version__\n"
    ).encode("utf-8")


def validate_manifest(value):
    _require(isinstance(value, dict) and set(value) == {"version", "service", "files"}
             and value["version"] == CONTENT_VERSION and isinstance(value["service"], str)
             and value["service"] in SERVICES
             and isinstance(value["files"], list) and 1 <= len(value["files"]) <= MAX_FILES,
             "invalid_manifest")
    seen, total, previous = set(), 0, ""
    for item in value["files"]:
        _require(isinstance(item, dict) and set(item) == {"path", "sha256", "bytes"}, "invalid_manifest")
        name = _path(item["path"])
        _require(name > previous and name.casefold() not in seen
                 and name != MANIFEST_PATH
                 and (value["service"] == "bootstrap" or name != ANCHOR_PATH)
                 and type(item["bytes"]) is int and 0 <= item["bytes"] <= MAX_FILE_BYTES
                 and _hash(item["sha256"]), "invalid_manifest")
        seen.add(name.casefold())
        previous = name
        total += item["bytes"]
    _require(total <= MAX_TOTAL_BYTES and PACKAGE_PATH in seen, "invalid_manifest")
    if value["service"] != "bootstrap":
        _require({ORIGINAL_INIT_PATH, "agentic_itops/release_identity.py", "requirements.txt"} <= seen,
                 "invalid_manifest")
    return value


def finalize_package(files):
    """Finalize a source map, without mutating the caller or accepting stale proof."""
    if PACKAGE_PATH not in files:
        return dict(files), None
    marker = _decode(files[PACKAGE_PATH])
    _require(isinstance(marker, dict) and set(marker) == {"version", "service"}
             and marker["version"] == CONTENT_VERSION and isinstance(marker["service"], str)
             and marker["service"] in SERVICES, "invalid_manifest")
    if MANIFEST_PATH in files:
        manifest = validate_package_files(files)
        return dict(files), sha256(_canonical(manifest)).hexdigest()
    service = marker["service"]
    material = dict(files)
    if service != "bootstrap":
        _require(ANCHOR_PATH in material and ORIGINAL_INIT_PATH not in material, "invalid_manifest")
        material[ORIGINAL_INIT_PATH] = material.pop(ANCHOR_PATH)
    manifest = validate_manifest({
        "version": CONTENT_VERSION, "service": service,
        "files": [{"path": name, "sha256": sha256(data).hexdigest(), "bytes": len(data)}
                  for name, data in sorted(material.items())],
    })
    raw = _canonical(manifest)
    _require(len(raw) <= MAX_MANIFEST_BYTES, "invalid_manifest")
    content_sha256 = sha256(raw).hexdigest()
    material[MANIFEST_PATH] = raw
    if service != "bootstrap":
        material[ANCHOR_PATH] = anchor_source(service, content_sha256)
    validate_package_files(material)
    return material, content_sha256


def validate_package_files(files):
    _require(MANIFEST_PATH in files, "manifest_missing")
    _require(isinstance(files[MANIFEST_PATH], bytes)
             and len(files[MANIFEST_PATH]) <= MAX_MANIFEST_BYTES, "invalid_manifest")
    manifest = validate_manifest(_decode(files[MANIFEST_PATH]))
    expected = {item["path"] for item in manifest["files"]} | {MANIFEST_PATH}
    content_sha256 = sha256(files[MANIFEST_PATH]).hexdigest()
    if manifest["service"] != "bootstrap":
        expected.add(ANCHOR_PATH)
        _require(files.get(ANCHOR_PATH) == anchor_source(manifest["service"], content_sha256), "anchor_changed")
    _require(set(files) == expected, "unexpected_source")
    for item in manifest["files"]:
        data = files[item["path"]]
        _require(isinstance(data, bytes) and len(data) == item["bytes"]
                 and sha256(data).hexdigest() == item["sha256"], "source_changed")
    marker = _decode(files[PACKAGE_PATH])
    _require(marker == {"version": CONTENT_VERSION, "service": manifest["service"]}, "invalid_manifest")
    return manifest


def _owned_file(root, name):
    _path(name)
    path = root
    for part in name.split("/"):
        path = path / part
        _require(not path.is_symlink(), "unsafe_path")
    _require(path.resolve().is_relative_to(root), "unsafe_path")
    _require(path.is_file(), "source_missing")
    return path


def _installed(root, service, expected_sha256):
    manifest_path = root / MANIFEST_PATH
    _require(manifest_path.exists(), "manifest_missing")
    path = _owned_file(root, MANIFEST_PATH)
    _require(path.stat().st_size <= MAX_MANIFEST_BYTES, "invalid_manifest")
    raw = path.read_bytes()
    _require(sha256(raw).hexdigest() == expected_sha256, "manifest_changed")
    manifest = validate_manifest(_decode(raw))
    _require(manifest["service"] == service and service != "bootstrap", "service_mismatch")
    anchor = _owned_file(root, ANCHOR_PATH)
    _require(anchor.stat().st_size <= 8192
             and anchor.read_bytes() == anchor_source(service, expected_sha256), "anchor_changed")
    expected = {item["path"] for item in manifest["files"]} | {ANCHOR_PATH, MANIFEST_PATH}
    for item in manifest["files"]:
        path = _owned_file(root, item["path"])
        before = path.stat()
        _require(before.st_size == item["bytes"], "source_changed")
        _require(sha256(path.read_bytes()).hexdigest() == item["sha256"], "source_changed")
        after = path.stat()
        _require((before.st_size, before.st_mtime_ns, before.st_ino)
                 == (after.st_size, after.st_mtime_ns, after.st_ino), "source_changed")
    marker = _decode(_owned_file(root, PACKAGE_PATH).read_bytes())
    _require(marker == {"version": CONTENT_VERSION, "service": service}, "invalid_manifest")
    # Hosting dependencies/build output are outside these owned source roots.
    for owned in ("agentic_itops", "agents", "tools", ".runtime", ".release"):
        directory = root / owned
        if not directory.exists():
            continue
        _require(not directory.is_symlink(), "unsafe_path")
        for path in directory.rglob("*"):
            _require(not path.is_symlink() and path.resolve().is_relative_to(root), "unsafe_path")
            if "__pycache__" in path.parts:
                continue
            if path.is_file():
                _require(path.relative_to(root).as_posix() in expected, "unexpected_source")
    for path in root.glob("*.py"):
        _require(not path.is_symlink() and path.name in expected, "unexpected_source")
    _require(sha256(manifest_path.read_bytes()).hexdigest() == expected_sha256, "manifest_changed")
    return manifest


@dataclass
class _CapturedBuild:
    root: Path
    service: str
    expected_sha256: str
    captured_at_utc: str
    content_sha256: str | None = None
    reason: str | None = None

    def recheck(self):
        if self.reason is None:
            try:
                _installed(self.root, self.service, self.expected_sha256)
                self.content_sha256 = self.expected_sha256
            except BuildProofError as exc:
                self.reason = str(exc)
            except OSError:
                self.reason = "io_failure"
        return {
            "version": BUILD_VERSION, "state": "verified" if self.reason is None else "unverified",
            "service": self.service, "content_sha256": self.content_sha256,
            "captured_at_utc": self.captured_at_utc, "reason": self.reason,
        }


_LOCK = RLock()
_CAPTURED = None
_SOURCE_FINDER = None


class _ApplicationSourceLoader(importlib.machinery.SourceFileLoader):
    def get_code(self, fullname):
        # Ignore timestamp/size-valid stale .pyc after a deterministic ZIP update.
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


class _ApplicationSourceFinder:
    def __init__(self, root):
        self.root = root

    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith("agentic_itops.") or fullname == "agentic_itops.release_identity":
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is not None and spec.origin is not None:
            origin = Path(spec.origin)
            _require(origin.resolve().is_relative_to(self.root) and not origin.is_symlink()
                     and origin.suffix == ".py", "unsafe_path")
            spec.loader = _ApplicationSourceLoader(fullname, str(origin))
        return spec


def _check_loaded_startup(root):
    source = _owned_file(root, "agentic_itops/release_identity.py").read_bytes()
    _require(_EXECUTED_CODE == compile(source, _EXECUTED_CODE.co_filename, "exec", dont_inherit=True),
             "loaded_code_mismatch")
    frame = sys._getframe(1)
    while frame is not None:
        filename = frame.f_globals.get("__file__")
        if frame.f_code.co_name == "<module>" and isinstance(filename, str):
            path = Path(filename).resolve()
            relative = path.relative_to(root).as_posix() if path.is_relative_to(root) else ""
            if path.suffix == ".py" and (relative == "function_app.py" or relative.startswith("agentic_itops/")):
                raw = path.read_bytes()
                _require(frame.f_code == compile(raw, frame.f_code.co_filename, "exec", dont_inherit=True),
                         "loaded_code_mismatch")
        frame = frame.f_back


def bootstrap_package(anchor_file, *, service, expected_sha256=None):
    """Called only by the generated package __init__, never lazily by a request."""
    global _CAPTURED, _SOURCE_FINDER
    _require(service in SERVICES - {"bootstrap"}
             and (expected_sha256 is None or _hash(expected_sha256)), "invalid_manifest")
    root = Path(anchor_file).resolve().parents[1]
    with _LOCK:
        initial_error = None
        if expected_sha256 is None:
            try:
                path = _owned_file(root, MANIFEST_PATH)
                _require(path.stat().st_size <= MAX_MANIFEST_BYTES, "invalid_manifest")
                expected_sha256 = sha256(path.read_bytes()).hexdigest()
            except BuildProofError as exc:
                expected_sha256, initial_error = "", "manifest_missing" if str(exc) == "source_missing" else str(exc)
            except OSError:
                expected_sha256, initial_error = "", "io_failure"
        if _CAPTURED is not None:
            if (_CAPTURED.root, _CAPTURED.service, _CAPTURED.expected_sha256) != (root, service, expected_sha256):
                _CAPTURED.reason = "initialization_conflict"
            return _CAPTURED.recheck()
        package = sys.modules.get("agentic_itops")
        starting = getattr(getattr(package, "__spec__", None), "_initializing", False)
        _CAPTURED = _CapturedBuild(root, service, expected_sha256, datetime.now(timezone.utc).isoformat())
        _CAPTURED.reason = initial_error
        if not starting or Path(getattr(package, "__file__", "")).resolve() != Path(anchor_file).resolve():
            _CAPTURED.reason = "late_initialization"
        elif any(name.startswith("agentic_itops.") and name != "agentic_itops.release_identity"
                 for name in sys.modules):
            _CAPTURED.reason = "preloaded_application_modules"
        else:
            try:
                _check_loaded_startup(root)
            except BuildProofError as exc:
                _CAPTURED.reason = str(exc)
            except OSError:
                _CAPTURED.reason = "io_failure"
        if starting and _SOURCE_FINDER is None:
            _SOURCE_FINDER = _ApplicationSourceFinder(root)
            sys.meta_path.insert(0, _SOURCE_FINDER)
        return _CAPTURED.recheck()


def running_build_diagnostic(*, service="worker", root=None):
    _require(service in SERVICES, "service_mismatch")
    with _LOCK:
        if _CAPTURED is None:
            return {"version": BUILD_VERSION, "state": "unverified", "service": service,
                    "content_sha256": None, "captured_at_utc": None, "reason": "startup_not_captured"}
        value = _CAPTURED.recheck()
        if service != _CAPTURED.service:
            return {**value, "state": "unverified", "reason": "service_mismatch"}
        if root is not None and Path(root).resolve() != _CAPTURED.root:
            return {**value, "state": "unverified", "reason": "root_mismatch"}
        return value


def validate_running_build(value):
    _require(isinstance(value, dict) and set(value) == {
        "version", "state", "service", "content_sha256", "captured_at_utc", "reason"}
        and value["version"] == BUILD_VERSION and isinstance(value["service"], str)
        and value["service"] in SERVICES and isinstance(value["state"], str)
        and value["state"] in ("verified", "unverified"), "invalid_manifest")
    if value["state"] == "verified":
        _require(_hash(value["content_sha256"]) and value["reason"] is None
                 and isinstance(value["captured_at_utc"], str), "invalid_manifest")
    else:
        _require(isinstance(value["reason"], str) and value["reason"] in REASONS
                 and (value["content_sha256"] is None or _hash(value["content_sha256"])), "invalid_manifest")
    if value["captured_at_utc"] is not None:
        try:
            _require(isinstance(value["captured_at_utc"], str) and len(value["captured_at_utc"]) <= 40,
                     "invalid_manifest")
            stamp = datetime.fromisoformat(value["captured_at_utc"].replace("Z", "+00:00"))
            _require(stamp.tzinfo is not None, "invalid_manifest")
        except ValueError as exc:
            raise BuildProofError("invalid_manifest") from exc
    return value


def validate_build_approval(value):
    _require(isinstance(value, dict) and set(value) == {"version", "service", "content_sha256"}
             and value["version"] == ADMISSION_VERSION and value["service"] == "worker"
             and _hash(value["content_sha256"]), "invalid_manifest")
    return dict(value)


def require_running_build(expected_sha256, *, service="worker", root=None):
    from .consumer.contracts import ContractError
    if not _hash(expected_sha256) or service != "worker":
        raise ContractError("paid running-build approval is invalid")
    value = running_build_diagnostic(service=service, root=root)
    if value["state"] != "verified" or value["content_sha256"] != expected_sha256:
        raise ContractError("paid running-build admission denied: " + (value["reason"] or "release_mismatch"))
    return value


def build_admission_guard(configured_approval, *, root=None, required=True):
    """No bootstrap/SCM calls; callers invoke this before reservation and every paid request."""
    from .consumer.contracts import ContractError
    if type(required) is not bool:
        raise ContractError("explicit running-build enforcement mode required")
    # Freeze the caller's document so later mutation cannot replace the approved release.
    configured = json.loads(_canonical(configured_approval)) if configured_approval is not None else None
    def guard():
        if configured is None or "running_build" not in configured:
            if required:
                raise ContractError("new paid admission requires an approved running build")
            return None
        from .investigations import approval, require_approval
        approved = approval(configured)
        require_approval(approved, approved["actor_oid"])
        try:
            identity = validate_build_approval(approved["running_build"])
        except BuildProofError as exc:
            raise ContractError("invalid running-build admission protocol") from exc
        return require_running_build(identity["content_sha256"], service=identity["service"], root=root)
    return guard
