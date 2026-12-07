from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from deployment import provider_verification as p
from deployment.bootstrap import BootstrapError, Journal, canonical, load_manifest
from deployment.control_plane import execute
from tests.test_service_deployment import manifest as base_manifest, environment


def manifest():
    value = base_manifest()
    value["operations"] = ["verify-deployments"]
    value["provider_verification"] = {
        "version": p.VERSION, "approval_id": "approved-r3-fixture",
        "source_scope_sha256": "a" * 64, "release_proof_sha256": "b" * 64,
        "targets": {
            service: {"deployment_id": str(uuid4()), "package_sha256": "c" * 64,
                      "scm_host": f"func-{service}-gcjgvzpp44b4i.scm.azurewebsites.net"}
            for service in p.SERVICES},
    }
    return value


def provider_client(value, *, change=None):
    calls = []

    def handle(request):
        assert request.method == "GET"
        calls.append(str(request.url))
        target = next(t for t in value["provider_verification"]["targets"].values()
                      if t["scm_host"] == request.url.host)
        selected = {"id": target["deployment_id"], "active": True, "complete": True, "status": 4,
                    "author": "must-not-appear", "message": "private-provider-payload"}
        result = [selected] if request.url.path == "/api/deployments" else selected
        if change:
            return change(request, result, len(calls))
        return httpx.Response(200, json=result)

    return httpx.Client(transport=httpx.MockTransport(handle)), calls


def receipt(tmp_path, monkeypatch, *, change=None):
    value = manifest()
    monkeypatch.setattr(p, "private_tls", lambda host: ["10.1.2.3"])
    credential = Mock()
    credential.get_token.return_value.token = "offline-credential"
    client, calls = provider_client(value, change=change)
    journal = Journal(tmp_path / "journal.json")
    raw_hash, attempt = sha256(canonical(value)).hexdigest(), str(uuid4())
    with client:
        result = p.verify(value, credential, client, journal, raw_hash, attempt)
    return value, raw_hash, attempt, result, calls, journal


def test_isolated_manifest_and_nine_gets_prove_all_three_services(tmp_path, monkeypatch):
    value, raw_hash, attempt, result, calls, journal = receipt(tmp_path, monkeypatch)
    path = tmp_path / "manifest.json"
    path.write_bytes(canonical(value))
    assert load_manifest(path, environment(value, path.read_bytes())) == value
    assert len(calls) == 9 and all("/api/deployments" in url for url in calls)
    assert result["receipt"]["azure_writes"] is False
    assert result["receipt"]["source"] == "private_scm_authenticated_GET"
    assert "offline-credential" not in str(result)
    assert "private-provider-payload" not in str(result) and "must-not-appear" not in str(result)
    assert p.validate_receipt(result["receipt"], value, raw_hash, attempt) == result["receipt"]
    with pytest.raises(BootstrapError, match="one-shot"):
        p.verify(value, Mock(), Mock(), journal, raw_hash, attempt)


@pytest.mark.parametrize("operations", [
    ["verify-deployments", "deploy"], ["verify-deployments", "migrate"],
    ["verify-deployments", "grants"], ["verify-deployments", "probe-source"],
])
def test_verification_cannot_mix_mutating_operations(tmp_path, operations):
    value = manifest()
    value["operations"] = operations
    path = tmp_path / "manifest.json"
    path.write_bytes(canonical(value))
    with pytest.raises(BootstrapError):
        load_manifest(path, environment(value, path.read_bytes()))


@pytest.mark.parametrize("kind", ["host", "missing-service", "package", "deployment"])
def test_provider_targets_are_exact_and_owned(tmp_path, kind):
    value = manifest()
    targets = value["provider_verification"]["targets"]
    if kind == "host":
        targets["worker"]["scm_host"] = "other.example"
    elif kind == "missing-service":
        targets.pop("publisher")
    elif kind == "package":
        targets["worker"]["package_sha256"] = "not-a-digest"
    else:
        targets["worker"]["deployment_id"] = "latest"
    path = tmp_path / "manifest.json"
    path.write_bytes(canonical(value))
    with pytest.raises((BootstrapError, ValueError)):
        load_manifest(path, environment(value, path.read_bytes()))


@pytest.mark.parametrize("kind", ["forbidden", "html-tail", "duplicate-active", "wrong-id", "incomplete", "redirect"])
def test_failed_private_reads_never_become_provider_success(tmp_path, monkeypatch, kind):
    def change(request, result, count):
        if kind == "forbidden":
            return httpx.Response(403, text="private provider body")
        if kind == "redirect":
            return httpx.Response(302, headers={"Location": "https://unowned.example"})
        if kind == "html-tail":
            return httpx.Response(200, content=canonical(result) + b"<html>Runtime Error</html>")
        selected = result[0] if isinstance(result, list) else result
        if kind == "duplicate-active" and isinstance(result, list):
            result.append(deepcopy(selected))
        elif kind == "wrong-id":
            selected["id"] = str(uuid4())
        elif kind == "incomplete":
            selected["complete"] = False
        return httpx.Response(200, json=result)

    with pytest.raises(BootstrapError):
        receipt(tmp_path, monkeypatch, change=change)
    state = Journal(tmp_path / "journal.json").data["verify-deployments"]
    assert state["state"] == ("failed" if kind in ("forbidden", "redirect") else "intent")
    if kind == "forbidden":
        assert state["http_status"] == 403 and state["permission_changes_permitted"] is False


def test_changed_active_deployment_after_exact_read_fails(tmp_path, monkeypatch):
    def change(request, result, count):
        if count == 3:
            result[0]["active"] = False
        return httpx.Response(200, json=result)

    with pytest.raises(BootstrapError):
        receipt(tmp_path, monkeypatch, change=change)


@pytest.mark.parametrize("kind", ["expired", "future", "attempt", "source", "sha", "missing", "write"])
def test_receipt_binding_and_freshness_are_fail_closed(tmp_path, monkeypatch, kind):
    value, raw_hash, attempt, result, _, _ = receipt(tmp_path, monkeypatch)
    actual = result["receipt"]
    now = datetime.now(timezone.utc)
    if kind == "expired":
        now += timedelta(seconds=p.MAX_AGE_SECONDS + 1)
    elif kind == "future":
        now -= timedelta(seconds=60)
    elif kind == "attempt":
        attempt = str(uuid4())
    elif kind == "source":
        actual["source"] = "historical_ARM"
    elif kind == "sha":
        actual["services"]["worker"]["package_sha256"] = "d" * 64
    elif kind == "missing":
        actual["services"].pop("tools")
    else:
        actual["azure_writes"] = True
    with pytest.raises(BootstrapError):
        p.validate_receipt(actual, value, raw_hash, attempt, now=now)


def test_control_plane_does_not_reactivate_an_existing_verification_intent(tmp_path):
    value = manifest()
    operator = Mock()
    journal = Journal(tmp_path / "control.json")
    journal.save("provider-verification-intent", {"state": "intent"})
    with pytest.raises(BootstrapError, match="no automatic reactivation"):
        execute({"bootstrap_site_id": "owned", "sql_admin_id": "unused"}, value,
                tmp_path / "unused.zip", operator, journal)
    operator.request.assert_not_called()


def test_strict_complete_provider_json_rejects_duplicates_and_nonfinite():
    for raw in (b'{"active":false,"active":true}', b'{"status":NaN}', b'{}<html>error</html>'):
        with pytest.raises(BootstrapError):
            p.strict_json(raw)


def test_worker_executes_only_private_verification_and_cannot_replay(tmp_path, monkeypatch):
    from deployment import bootstrap
    import azure.identity
    value = manifest()
    path = tmp_path / "bootstrap-manifest.json"
    path.write_bytes(canonical(value))
    for key, item in environment(value, path.read_bytes()).items():
        monkeypatch.setenv(key, item)
    monkeypatch.setenv("ITOPS_BOOTSTRAP_ATTEMPT_ID", str(uuid4()))
    hosts = []
    monkeypatch.setattr(bootstrap, "private_tls", lambda host: hosts.append(host) or ["10.1.2.3"])
    monkeypatch.setattr(p, "private_tls", lambda host: ["10.1.2.3"])
    def forbidden(*args, **kwargs):
        raise AssertionError("no SQL, secrets, Search writes or Function deployments permitted")
    for name in ("_sql_connection", "deploy_function", "initialize_secrets", "initialize_search"):
        monkeypatch.setattr(bootstrap, name, forbidden)
    client, calls = provider_client(value)
    credential = Mock()
    credential.get_token.return_value.token = "fixture-only"
    class Credential:
        def __enter__(self):
            return credential
        def __exit__(self, *args):
            pass
    monkeypatch.setattr(azure.identity, "ManagedIdentityCredential", lambda **kwargs: Credential())
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    assert bootstrap._run_locked(tmp_path, tmp_path / "state")["state"] == "complete"
    assert len(calls) == 9 and set(hosts) == {
        target["scm_host"] for target in value["provider_verification"]["targets"].values()}
    monkeypatch.setenv("ITOPS_BOOTSTRAP_ATTEMPT_ID", str(uuid4()))
    with pytest.raises(BootstrapError, match="cannot rerun"):
        bootstrap._run_locked(tmp_path, tmp_path / "state")
    assert len(calls) == 9


def control_run(tmp_path, monkeypatch, *, value=None, plan=None, cleanup_failure=False, provider_denied=False,
                initial_enabled=True):
    from deployment import control_plane as cp
    value = value or manifest()
    raw_hash = sha256(canonical(value)).hexdigest()
    site = "/subscriptions/fixture/resourceGroups/fixture/providers/Microsoft.Web/sites/" + value["bootstrap_site"]
    plan = plan or {
        "bootstrap_site_id": site, "sql_admin_id": "must-not-access",
        "manifest_sha256": raw_hash, "package_sha256": "f" * 64,
        "temporary_sql_admin_object_id": value["bootstrap_object_id"],
        "restore_sql_admin_object_id": str(uuid4()),
    }
    site = plan["bootstrap_site_id"]
    monkeypatch.setattr(p, "private_tls", lambda host: ["10.1.2.3"])
    monkeypatch.setattr(cp, "upload_bootstrap", lambda *args, **kwargs: {"state": "complete"})
    journal = Journal(tmp_path / "control.json")
    journal.save("upload", {"state": "complete", "sha256": plan["package_sha256"]})
    class Operator:
        state = "Stopped"
        result = None
        def __init__(self):
            self.enabled = initial_enabled
            self.state = "Stopped" if initial_enabled else "Disabled"
            self.calls = []
            self.values = {
                "AZURE_CLIENT_ID": value["bootstrap_client_id"],
                "ITOPS_SQL_SERVER": value["sql_server"], "ITOPS_SQL_DATABASE": value["sql_database"],
                "ITOPS_KEY_VAULT_URL": value["vault_url"], "ITOPS_SEARCH_ENDPOINT": value["search_endpoint"],
                "WEBSITES_ENABLE_APP_SERVICE_STORAGE": "true", "ITOPS_BOOTSTRAP_AUTHORIZED": "false",
            }
        def settings(self, target, values, remove=()):
            assert target == site
            self.calls.append(("SETTINGS", target))
            self.values.update(values)
            for key in remove:
                self.values.pop(key, None)
        def request(self, method, url, **kwargs):
            self.calls.append((method, url))
            assert "/administrators/" not in url
            if "/api/vfs/data/itops-bootstrap/" in url:
                if self.result is None:
                    attempt = self.values["ITOPS_BOOTSTRAP_ATTEMPT_ID"]
                    credential = Mock()
                    credential.get_token.return_value.token = "fixture"
                    def denied(request, result, count):
                        return httpx.Response(403, json={"error": "fixture"})
                    client, _ = provider_client(value, change=denied if provider_denied else None)
                    remote = Journal(tmp_path / "remote.json")
                    try:
                        with client:
                            verified = p.verify(value, credential, client, remote, raw_hash, attempt)
                        bootstrap = {"state": "complete", "deployment_id": value["deployment_id"]}
                    except BootstrapError:
                        verified = remote.data["verify-deployments"]
                        bootstrap = {"state": "failed"}
                    self.result = {"manifest": {"sha256": raw_hash}, "attempt": {"id": attempt},
                                   "bootstrap": bootstrap, "verify-deployments": verified}
                return httpx.Response(200, json=self.result)
            if url.endswith("/api/deployments"):
                return httpx.Response(200, json=[])
            assert url.startswith(cp.ARM + site)
            if method == "PATCH":
                assert kwargs["json"] == {"properties": {"enabled": kwargs["json"]["properties"]["enabled"]}}
                self.enabled = kwargs["json"]["properties"]["enabled"]
                self.state = "Stopped" if self.enabled else "Disabled"
                return httpx.Response(200)
            if "/stop?" in url:
                if not cleanup_failure:
                    self.state = "Stopped" if self.enabled else "Disabled"
                return httpx.Response(200)
            if "/start?" in url:
                self.state = "Running" if self.enabled else "Disabled"
                return httpx.Response(200)
            if "/config/appsettings/list?" in url:
                return httpx.Response(200, json={"properties": deepcopy(self.values)})
            if "/config/web?" in url:
                return httpx.Response(200, json={"properties": {
                    "alwaysOn": True, "ipSecurityRestrictionsDefaultAction": "Deny",
                    "ipSecurityRestrictions": [], "scmIpSecurityRestrictionsUseMain": False}})
            if "/basicPublishingCredentialsPolicies/" in url:
                return httpx.Response(200, json={"properties": {"allow": False}})
            return httpx.Response(200, json={
                "identity": {"userAssignedIdentities": {"owned": {
                    "principalId": value["bootstrap_object_id"], "clientId": value["bootstrap_client_id"]}}},
                "properties": {"state": self.state, "enabled": self.enabled,
                               "virtualNetworkSubnetId": "owned/subnets/web-integration"}})
    operator = Operator()
    return value, plan, operator, journal


def test_actual_control_plane_collects_bound_receipt_and_verifies_cleanup(tmp_path, monkeypatch):
    value, plan, operator, journal = control_run(tmp_path, monkeypatch)
    result = execute(plan, value, tmp_path / "unused.zip", operator, journal)
    assert result["state"] == "complete" and result["sql_operator_restored"] is False
    assert journal.data["provider-verification-cleanup"]["state"] == "verified"
    assert journal.data["provider-verification-readback"]["manifest_sha256"] == plan["manifest_sha256"]
    assert operator.state == "Stopped" and operator.values["ITOPS_BOOTSTRAP_AUTHORIZED"] == "false"
    assert "ITOPS_BOOTSTRAP_ATTEMPT_ID" not in operator.values
    assert not any("/deployments" in url for method, url in operator.calls if method == "POST")


@pytest.mark.parametrize("cleanup_failure,provider_denied", [(True, False), (False, True)])
def test_failed_provider_or_cleanup_never_reports_verified_execution(tmp_path, monkeypatch, cleanup_failure, provider_denied):
    value, plan, operator, journal = control_run(
        tmp_path, monkeypatch, cleanup_failure=cleanup_failure, provider_denied=provider_denied)
    with pytest.raises(BootstrapError):
        execute(plan, value, tmp_path / "unused.zip", operator, journal)
    if provider_denied:
        assert journal.data["provider-verification-failure"]["operation"]["http_status"] == 403
        assert operator.state == "Stopped" and operator.values["ITOPS_BOOTSTRAP_AUTHORIZED"] == "false"
    else:
        assert "provider-verification-cleanup" not in journal.data


def test_disabled_site_is_enabled_disarmed_then_restored_disabled(tmp_path, monkeypatch):
    value, plan, operator, journal = control_run(tmp_path, monkeypatch, initial_enabled=False)
    result = execute(plan, value, tmp_path / "unused.zip", operator, journal)
    assert result["state"] == "complete"
    assert operator.state == "Disabled" and operator.enabled is False
    assert operator.values["ITOPS_BOOTSTRAP_AUTHORIZED"] == "false"
    assert journal.data["enabled-window"]["state"] == "restored"
    assert journal.data["provider-verification-cleanup"]["state"] == "verified"
    patches = [index for index, call in enumerate(operator.calls) if call[0] == "PATCH"]
    starts = [index for index, call in enumerate(operator.calls) if "/start?" in call[1]]
    assert len(patches) == 2 and patches[0] < starts[0] < patches[1]


def test_disarmed_enable_and_scm_readiness_precede_upload_intent(tmp_path, monkeypatch):
    from deployment import control_plane as cp
    value, plan, operator, journal = control_run(tmp_path, monkeypatch, initial_enabled=False)
    journal.data.pop("upload")
    def upload(*args, **kwargs):
        assert operator.enabled is True
        assert operator.values["ITOPS_BOOTSTRAP_AUTHORIZED"] == "false"
        assert any(url.endswith("/api/deployments") for method, url in operator.calls if method == "GET")
        assert "upload" not in journal.data
        raise BootstrapError("fixture original upload HTTP 403")
    monkeypatch.setattr(cp, "upload_bootstrap", upload)
    with pytest.raises(BootstrapError, match="original upload HTTP 403"):
        execute(plan, value, tmp_path / "unused.zip", operator, journal)
    assert journal.data["execution-failure"] == {
        "stage": "bootstrap-upload", "error_type": "BootstrapError", "reason": "fixture original upload HTTP 403"}
    assert journal.data["provider-verification-cleanup"]["state"] == "verified"
    assert operator.enabled is False and operator.state == "Disabled"
    assert "provider-verification-intent" not in journal.data


def test_original_error_is_preserved_even_when_cleanup_also_fails(tmp_path, monkeypatch):
    from deployment import control_plane as cp
    value, plan, operator, journal = control_run(
        tmp_path, monkeypatch, provider_denied=True, cleanup_failure=True)
    with pytest.raises(BootstrapError, match="bootstrap failed") as caught:
        execute(plan, value, tmp_path / "unused.zip", operator, journal)
    assert isinstance(caught.value.__cause__, BootstrapError)
    assert "cleanup not confirmed" in str(caught.value.__cause__)
    assert journal.data["execution-failure"]["stage"] == "bootstrap-private-journal"
    assert journal.data["cleanup-failure"]["stage"] == "bootstrap-cleanup"
    assert journal.data["provider-verification-failure"]["operation"]["http_status"] == 403


def test_unresolved_enable_intent_blocks_before_any_network(tmp_path):
    journal = Journal(tmp_path / "enable.json")
    journal.save("enabled-window", {"state": "intent", "original_enabled": False})
    operator = Mock()
    with pytest.raises(BootstrapError, match="enabled-state window is unresolved"):
        execute({"bootstrap_site_id": "owned", "sql_admin_id": "unused"},
                manifest(), tmp_path / "unused.zip", operator, journal)
    operator.request.assert_not_called()


@pytest.mark.parametrize("state,enabled,expected", [
    ("Disabled", False, True), ("Disabled", True, False), ("Disabled", None, False),
    ("Stopped", True, True), ("Stopped", False, True), ("Running", False, False),
])
def test_inactive_state_does_not_equate_enabled_disabled_or_running(state, enabled, expected):
    from deployment.control_plane import inactive_bootstrap
    assert inactive_bootstrap({"state": state, "enabled": enabled}) is expected


def test_scm_readiness_only_retries_transient_reads_never_submissions():
    from deployment.control_plane import wait_bootstrap_scm
    operator = Mock()
    operator.request.side_effect = [
        httpx.Response(403, text="This web app is stopped"),
        httpx.Response(200, json=[]),
    ]
    wait_bootstrap_scm("https://owned.scm.azurewebsites.net", operator, wait=lambda seconds: None, attempts=2)
    assert operator.request.call_count == 2
    assert all(call.args[0] == "GET" for call in operator.request.call_args_list)
    operator.request.side_effect = [httpx.Response(403, text="Forbidden: role missing")]
    with pytest.raises(BootstrapError, match="access denied"):
        wait_bootstrap_scm("https://owned.scm.azurewebsites.net", operator, wait=lambda seconds: None, attempts=2)


@pytest.mark.parametrize("status", [502, 504])
def test_scm_gateway_readiness_failure_retries_through_real_operator(status):
    from deployment.control_plane import Operator, wait_bootstrap_scm
    responses = iter([httpx.Response(status), httpx.Response(200, json=[])])
    requests = []
    def respond(request):
        requests.append(request)
        return next(responses)
    credential = Mock()
    credential.get_token.return_value.token = "test-token"
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        wait_bootstrap_scm(
            "https://app-bootstrap-gcjgvzpp44b4i.scm.azurewebsites.net",
            Operator(credential, client), wait=lambda seconds: None, attempts=2,
        )
    assert len(requests) == 2
    assert all(request.method == "GET" and request.url.path == "/api/deployments" for request in requests)


def test_scm_gateway_readiness_failure_exhausts_without_submission():
    from deployment.control_plane import Operator, wait_bootstrap_scm
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(504)
    credential = Mock()
    credential.get_token.return_value.token = "test-token"
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(BootstrapError, match="no new ZIP submitted"):
            wait_bootstrap_scm(
                "https://app-bootstrap-gcjgvzpp44b4i.scm.azurewebsites.net",
                Operator(credential, client), wait=lambda seconds: None, attempts=2,
            )
    assert len(requests) == 2
    assert all(request.method == "GET" for request in requests)
