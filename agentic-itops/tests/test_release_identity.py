from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4
from zipfile import ZipFile

import pytest

from agentic_itops import release_identity as r
from agentic_itops.consumer.contracts import ContractError
from agentic_itops.investigations import approval
from deployment.package import stage, write_zip, sources, ROOT


def source_files(service="worker"):
    return {
        r.PACKAGE_PATH: r._canonical({"version": r.CONTENT_VERSION, "service": service}),
        r.ANCHOR_PATH: b'__version__ = "fixture"\n__all__ = ["value"]\nvalue = 42\n',
        "agentic_itops/release_identity.py": Path(r.__file__).read_bytes(),
        "agentic_itops/consumer/__init__.py": b"",
        "agentic_itops/consumer/contracts.py": b"class ContractError(ValueError): pass\n",
        "requirements.txt": b"jsonschema==4.26.0\n",
        "function_app.py": b"from agentic_itops import value\n",
        ".runtime/runtime.json": b"{}",
    }


def installed(tmp_path, service="worker"):
    files = source_files(service)
    finalized, content_hash = r.finalize_package(files)
    stage(tmp_path, files)
    return finalized, content_hash


def captured(tmp_path, monkeypatch):
    _, content_hash = installed(tmp_path)
    value = r._CapturedBuild(tmp_path.resolve(), "worker", content_hash, datetime.now(timezone.utc).isoformat())
    assert value.recheck()["state"] == "verified"
    monkeypatch.setattr(r, "_CAPTURED", value)
    return content_hash


def approval_document(content_hash):
    return {
        "approval_id": "approved-build-test", "actor_oid": str(uuid4()),
        "expires_at_utc": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
        "running_build": {"version": r.ADMISSION_VERSION, "service": "worker", "content_sha256": content_hash},
    }


def subprocess_read(root, script):
    result = subprocess.run([sys.executable, "-B", "-c", script], cwd=root,
                            env={**os.environ, "PYTHONPATH": str(root)},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_manifest_zip_and_stage_are_deterministic_and_no_self_referential_zip_hash(tmp_path):
    files = source_files()
    before = dict(files)
    left = write_zip(tmp_path / "first.zip", files)
    right = write_zip(tmp_path / "second.zip", dict(reversed(list(files.items()))))
    assert left["sha256"] == right["sha256"] and left["content_sha256"] == right["content_sha256"]
    assert files == before
    stage(tmp_path / "stage", files)
    with ZipFile(tmp_path / "first.zip") as archive:
        raw = archive.read(r.MANIFEST_PATH)
        manifest = r.validate_package_files({name: archive.read(name) for name in archive.namelist()})
        assert sha256(raw).hexdigest() == left["content_sha256"]
        assert r.ANCHOR_PATH not in {item["path"] for item in manifest["files"]}
        assert r.MANIFEST_PATH not in {item["path"] for item in manifest["files"]}
        assert r.ORIGINAL_INIT_PATH in {item["path"] for item in manifest["files"]}
        for name in archive.namelist():
            assert archive.read(name) == (tmp_path / "stage" / name).read_bytes()


def test_generated_init_captures_before_application_imports(tmp_path):
    _, content_hash = installed(tmp_path)
    value = subprocess_read(tmp_path, """
import json
import agentic_itops
from agentic_itops.release_identity import running_build_diagnostic, require_running_build
proof = running_build_diagnostic()
require_running_build(proof['content_sha256'])
print(json.dumps({'proof': proof, 'value': agentic_itops.value, 'version': agentic_itops.__version__}))
""")
    assert value["proof"]["state"] == "verified"
    assert value["proof"]["content_sha256"] == content_hash
    assert value["value"] == 42 and value["version"] == "fixture"


def test_stale_timestamp_valid_bytecode_cannot_substitute_application_source(tmp_path):
    import py_compile
    files = source_files()
    files["agentic_itops/payload.py"] = b"value = 'new'\n"
    files[r.ANCHOR_PATH] = (
        b'from .payload import value\n__version__ = "fixture"\n__all__ = ["value"]\n')
    stage(tmp_path, files)
    path = tmp_path / "agentic_itops" / "payload.py"
    stamp = path.stat().st_mtime
    path.write_bytes(b"value = 'old'\n")
    os.utime(path, (stamp, stamp))
    py_compile.compile(str(path), doraise=True)
    path.write_bytes(files["agentic_itops/payload.py"])
    os.utime(path, (stamp, stamp))
    result = subprocess_read(tmp_path, """
import json, agentic_itops
from agentic_itops.release_identity import running_build_diagnostic
print(json.dumps({'value': agentic_itops.value, 'proof': running_build_diagnostic()}))
""")
    assert result["value"] == "new" and result["proof"]["state"] == "verified"


def test_stale_root_entrypoint_code_cannot_claim_fresh_build(tmp_path):
    import py_compile
    files = source_files()
    files["function_app.py"] = (
        b"import agentic_itops\nvalue = 'new'\n"
        b"from agentic_itops.release_identity import running_build_diagnostic\n")
    stage(tmp_path, files)
    path = tmp_path / "function_app.py"
    stamp = path.stat().st_mtime
    path.write_bytes(files["function_app.py"].replace(b"'new'", b"'old'"))
    os.utime(path, (stamp, stamp))
    py_compile.compile(str(path), doraise=True)
    path.write_bytes(files["function_app.py"])
    os.utime(path, (stamp, stamp))
    result = subprocess_read(tmp_path, """
import json, function_app
print(json.dumps({'value': function_app.value, 'proof': function_app.running_build_diagnostic()}))
""")
    assert result["value"] == "old"
    assert result["proof"]["state"] == "unverified" and result["proof"]["reason"] == "loaded_code_mismatch"


@pytest.mark.parametrize("change", [
    lambda files: files.update({"function_app.py": b"# altered executable\n"}),
    lambda files: files.update({".runtime/runtime.json": b'{"changed":true}'}),
    lambda files: files.update({"requirements.txt": b"jsonschema==99.0.0\n"}),
    lambda files: files.update({"agentic_itops/extra.py": b"unexpected=1\n"}),
])
def test_every_packaged_executable_config_dependency_or_extra_file_changes_identity(change):
    original = source_files()
    changed = dict(original)
    change(changed)
    assert r.finalize_package(original)[1] != r.finalize_package(changed)[1]


@pytest.mark.parametrize("name", [
    "../outside.py", "/outside.py", "C:/outside.py", "C:\\outside.py",
    "agentic_itops//extra.py", "agentic_itops/./extra.py", "agentic_itops/../extra.py",
    "agentic_itops/extra.py.", "agentic_itops/__pycache__/extra.py",
    "agentic_itops/CON.py", "AUX", "agentic_itops/lpt1.txt",
])
def test_manifest_rejects_unsafe_or_noncanonical_paths(name):
    files = source_files()
    files[name] = b"not permitted"
    with pytest.raises(r.BuildProofError):
        r.finalize_package(files)


def test_case_ambiguous_members_are_rejected():
    files = source_files()
    files["Agentic_itops/release_identity.py"] = b"case collision"
    with pytest.raises(r.BuildProofError):
        r.finalize_package(files)


@pytest.mark.parametrize("kind", ["version", "duplicate", "bytes-bool", "service-type"])
def test_malformed_and_unknown_content_protocol_fails(kind):
    files, _ = r.finalize_package(source_files())
    manifest = json.loads(files[r.MANIFEST_PATH])
    if kind == "version":
        manifest["version"] = "future-unsupported"
    elif kind == "duplicate":
        manifest["files"].append(manifest["files"][0])
    elif kind == "bytes-bool":
        manifest["files"][0]["bytes"] = True
    else:
        manifest["service"] = []
    with pytest.raises(r.BuildProofError):
        r.validate_manifest(manifest)


def test_finalized_package_tampering_cannot_be_silently_restamped():
    files, _ = r.finalize_package(source_files())
    files["function_app.py"] = b"altered after finalization"
    with pytest.raises(r.BuildProofError, match="source_changed"):
        r.finalize_package(files)


@pytest.mark.parametrize("target", ["function_app.py", ".runtime/runtime.json", "agentic_itops/release_identity.py"])
def test_file_tamper_latches_denial_even_if_restored(tmp_path, monkeypatch, target):
    content_hash = captured(tmp_path, monkeypatch)
    original = (tmp_path / target).read_bytes()
    (tmp_path / target).write_bytes(original + b" ")
    with pytest.raises(ContractError, match="running-build admission denied"):
        r.require_running_build(content_hash, root=tmp_path)
    (tmp_path / target).write_bytes(original)
    assert r.running_build_diagnostic()["state"] == "unverified"
    with pytest.raises(ContractError):
        r.require_running_build(content_hash)


def test_unlisted_executable_is_not_ignored(tmp_path, monkeypatch):
    content_hash = captured(tmp_path, monkeypatch)
    (tmp_path / "agentic_itops" / "injected.py").write_text("unexpected=1")
    with pytest.raises(ContractError, match="unexpected_source"):
        r.require_running_build(content_hash)


def test_symlink_in_owned_source_is_rejected_without_following_it(tmp_path, monkeypatch):
    content_hash = captured(tmp_path, monkeypatch)
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: path.name == "runtime.json" or original(path))
    with pytest.raises(ContractError, match="unsafe_path"):
        r.require_running_build(content_hash)


def test_uninitialized_process_cannot_echo_environment_or_lazily_capture(tmp_path, monkeypatch):
    _, content_hash = installed(tmp_path)
    monkeypatch.setattr(r, "_CAPTURED", None)
    monkeypatch.setenv("ITOPS_RUNNING_BUILD_SHA256", content_hash)
    assert r.running_build_diagnostic(root=tmp_path)["reason"] == "startup_not_captured"
    with pytest.raises(ContractError):
        r.require_running_build(content_hash, root=tmp_path)
    result = r.bootstrap_package(tmp_path / r.ANCHOR_PATH, service="worker", expected_sha256=content_hash)
    assert result["state"] == "unverified" and result["reason"] == "late_initialization"


def test_in_place_new_release_cannot_refresh_cached_running_identity(tmp_path, monkeypatch):
    old_hash = captured(tmp_path, monkeypatch)
    files = source_files()
    files["function_app.py"] += b"# approved future release\n"
    _, new_hash = r.finalize_package(files)
    stage(tmp_path, files)
    assert old_hash != new_hash
    with pytest.raises(ContractError, match="manifest_changed"):
        r.require_running_build(new_hash)
    r.bootstrap_package(tmp_path / r.ANCHOR_PATH, service="worker", expected_sha256=new_hash)
    assert r.running_build_diagnostic()["state"] == "unverified"


@pytest.mark.parametrize("kind", ["missing", "changed", "protocol"])
def test_missing_or_invalid_manifest_preserves_read_only_import_but_blocks_paid(tmp_path, kind):
    _, content_hash = installed(tmp_path)
    path = tmp_path / r.MANIFEST_PATH
    if kind == "missing":
        path.unlink()
    elif kind == "changed":
        path.write_bytes(path.read_bytes() + b" ")
    else:
        path.write_bytes(b'{"version":"unknown"}')
    result = subprocess_read(tmp_path, f"""
import json
import agentic_itops
from agentic_itops.release_identity import running_build_diagnostic, require_running_build
try:
    require_running_build({content_hash!r})
except ValueError:
    blocked = True
else:
    blocked = False
print(json.dumps({{'diagnostic': running_build_diagnostic(), 'legacy_read': agentic_itops.value, 'blocked': blocked}}))
""")
    assert result["diagnostic"]["state"] == "unverified"
    assert result["legacy_read"] == 42 and result["blocked"] is True


def test_guard_freezes_approval_and_denies_wrong_build_before_any_paid_callback(tmp_path, monkeypatch):
    content_hash = captured(tmp_path, monkeypatch)
    approved = approval_document(content_hash)
    guard = r.build_admission_guard(approved, root=tmp_path)
    assert guard()["content_sha256"] == content_hash
    approved["running_build"]["content_sha256"] = "0" * 64
    assert guard()["content_sha256"] == content_hash
    bad = r.build_admission_guard(approved, root=tmp_path)
    paid = []
    with pytest.raises(ContractError, match="release_mismatch"):
        bad()
        paid.append("provider call")
    assert paid == []


def test_guard_requires_explicit_build_for_new_contract_but_legacy_read_policy_parses():
    value = approval_document("a" * 64)
    value.pop("running_build")
    assert approval(value)["approval_id"] == value["approval_id"]
    with pytest.raises(ContractError, match="requires an approved running build"):
        r.build_admission_guard(value)()
    assert r.build_admission_guard(value, required=False)() is None


def test_real_runtime_rejects_wrong_release_before_provider_call(tmp_path, monkeypatch):
    from tests.test_portfolio_runtime import setup, analyze
    app = tmp_path / "app"
    captured(app, monkeypatch)
    work = tmp_path / "work"
    work.mkdir()
    runtime, transport, reference, scope, _ = setup(work)
    runtime.before_paid_call = r.build_admission_guard(approval_document("0" * 64), root=app)
    with pytest.raises(ContractError, match="release_mismatch"):
        analyze(runtime, reference, scope)
    assert transport.calls == []


def test_real_runtime_rechecks_build_before_next_paid_request(tmp_path, monkeypatch):
    from tests.test_portfolio_runtime import setup, analyze
    app = tmp_path / "app"
    content_hash = captured(app, monkeypatch)
    work = tmp_path / "work"
    work.mkdir()
    runtime, transport, reference, scope, _ = setup(work)
    runtime.before_paid_call = r.build_admission_guard(approval_document(content_hash), root=app)
    respond = transport.respond
    def first_then_drift(*args, **kwargs):
        result = respond(*args, **kwargs)
        (app / "function_app.py").write_bytes(b"changed after first provider response")
        return result
    transport.respond = first_then_drift
    with pytest.raises(ContractError, match="source_changed"):
        analyze(runtime, reference, scope)
    assert len(transport.calls) == 1


def test_approval_protocol_and_expiry_are_not_weakened(tmp_path, monkeypatch):
    content_hash = captured(tmp_path, monkeypatch)
    value = approval_document(content_hash)
    value["running_build"]["version"] = "unknown"
    with pytest.raises(ContractError):
        approval(value)
    value = approval_document(content_hash)
    value["expires_at_utc"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with pytest.raises(ContractError):
        r.build_admission_guard(value)()


@pytest.mark.parametrize("service", ["worker", "review", "tools", "publisher", "worker-preflight", "bootstrap"])
def test_each_source_profile_declares_content_manifest_service(service):
    files = sources(ROOT, service)
    finalized, content_hash = r.finalize_package(files)
    manifest = r.validate_package_files(finalized)
    assert manifest["service"] == service and content_hash == sha256(finalized[r.MANIFEST_PATH]).hexdigest()
