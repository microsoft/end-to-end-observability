from copy import deepcopy

import pytest

from deployment.log_bridge_access import (
    AI_API, GRAPH, WEB_API, AccessError, BridgeAccess, Step,
    append_log_role, append_native_audience, gateway_auth, log_role,
)


def test_role_append_is_idempotent_and_preserves_existing_roles():
    old = {"id": "existing", "allowedMemberTypes": ["Application"], "description": "existing",
           "displayName": "Worker.Invoke", "isEnabled": True, "value": "Worker.Invoke"}
    role = log_role("unit-services")
    roles = [old]
    desired = append_log_role(roles, role)
    assert roles == [old]
    assert desired == sorted([old, role], key=lambda item: item["id"])
    assert append_log_role(desired, role) == desired
    assert role["allowedMemberTypes"] == ["Application"]
    with pytest.raises(AccessError):
        append_log_role([*roles, {**role, "allowedMemberTypes": ["User", "Application"]}], role)


def auth_config():
    return {"platform": {"enabled": True}, "globalValidation": {"requireAuthentication": True},
            "identityProviders": {"azureActiveDirectory": {
                "validation": {"allowedAudiences": ["service", "review"],
                               "defaultAuthorizationPolicy": {"allowedApplications": ["review", "worker"],
                                                               "allowedPrincipals": {}}}}}}


def test_easyauth_adds_exact_project_client_without_changing_other_controls():
    original = auth_config()
    desired = gateway_auth(original, "project", "service")
    assert original == auth_config()
    policy = desired["identityProviders"]["azureActiveDirectory"]["validation"]["defaultAuthorizationPolicy"]
    assert policy["allowedApplications"] == ["review", "worker", "project"]
    assert gateway_auth(desired, "project", "service") == desired
    restored = deepcopy(desired)
    restored["identityProviders"]["azureActiveDirectory"]["validation"]["defaultAuthorizationPolicy"][
        "allowedApplications"].remove("project")
    assert restored == original


@pytest.mark.parametrize("change", [
    lambda value: value["platform"].update(enabled=False),
    lambda value: value["globalValidation"].update(requireAuthentication=False),
    lambda value: value["globalValidation"].update(excludedPaths=["/"]),
    lambda value: value["identityProviders"]["azureActiveDirectory"]["validation"].update(allowedAudiences=["review"]),
    lambda value: value["identityProviders"]["azureActiveDirectory"]["validation"]["defaultAuthorizationPolicy"].update(
        allowedApplications=[]),
])
def test_unexpected_auth_state_is_not_broadened(change):
    value = auth_config()
    change(value)
    with pytest.raises(AccessError):
        gateway_auth(value, "project", "service")


class MemoryAccess(BridgeAccess):
    def __init__(self, *, uncertain=False):
        self.state = {"value": "old"}
        self.writes = 0
        self.uncertain = uncertain
        self.config = {}

    def prepare(self):
        before = deepcopy(self.state)
        after = {"value": "private-setting-value"}
        step = Step("settings", "https://management.azure.com/unit", "PUT", before, after,
                    lambda: deepcopy(self.state), {"properties": after})
        return {"steps": [step.proof()]}, [step]

    def request(self, method, url, body=None):
        self.writes += 1
        self.state = deepcopy(body["properties"])
        if self.uncertain:
            raise AccessError("response was lost")
        return {}


def test_controller_records_receipt_without_persisting_setting_values(tmp_path):
    controller = MemoryAccess()
    proof, _ = controller.prepare()
    assert controller.apply(proof, tmp_path)["state"] == "complete"
    assert controller.writes == 1
    for path in tmp_path.iterdir():
        assert "private-setting-value" not in path.read_text()
    assert (tmp_path / "step-0-intent.json").is_file()
    assert (tmp_path / "step-0-receipt.json").is_file()


def test_controller_does_not_replay_uncertain_write(tmp_path):
    controller = MemoryAccess(uncertain=True)
    proof, _ = controller.prepare()
    with pytest.raises(AccessError, match="lost"):
        controller.apply(proof, tmp_path)
    assert controller.writes == 1
    assert (tmp_path / "step-0-intent.json").is_file()
    assert not (tmp_path / "access-receipt.json").exists()
    with pytest.raises(AccessError, match="changed"):
        controller.apply(proof, tmp_path)
    assert controller.writes == 1


def test_explicit_caller_retirement_preserves_browser_and_worker():
    original = auth_config()
    policy = original["identityProviders"]["azureActiveDirectory"]["validation"]["defaultAuthorizationPolicy"]
    policy["allowedApplications"].append("project")
    desired = gateway_auth(original, "account", "service", retire_client_id="project")
    actual = desired["identityProviders"]["azureActiveDirectory"]["validation"]["defaultAuthorizationPolicy"]
    assert actual["allowedApplications"] == ["review", "worker", "account"]
    assert policy["allowedApplications"] == ["review", "worker", "project"]
    with pytest.raises(AccessError):
        gateway_auth(original, "account", "service", retire_client_id="account")


@pytest.mark.parametrize(("retire", "grant_kind"), [
    (False, "bridge"), (True, "bridge"), (True, "unrelated"), (True, "duplicate"),
])
@pytest.mark.parametrize("audience", [None, "https://unit-review.azurewebsites.net"])
def test_access_plan_uses_native_account_identity_and_only_explicitly_retires_project(retire, grant_kind, audience):
    ids = {str(index): str(index) * 8 + "-" + str(index) * 4 + "-" + str(index) * 4
           + "-" + str(index) * 4 + "-" + str(index) * 12 for index in range(1, 10)}
    config = {
        "tenant_id": ids["1"], "subscription_id": ids["2"], "resource_group": "unit-rg",
        "foundry_account": "unit-ai", "foundry_project": "unit-project",
        "review_site": "unit-review", "worker_site": "unit-worker",
        "service_application_client_id": ids["3"], "retire_project_caller": retire,
    }
    if audience is not None:
        config["native_tool_audience"] = audience
    for invalid_audience in ("https://other.azurewebsites.net", "https://unit-review.azurewebsites.net/",
                             "https://unit-review.azurewebsites.net/path", "http://unit-review.azurewebsites.net"):
        with pytest.raises(AccessError, match="exact review HTTPS origin"):
            BridgeAccess({**config, "native_tool_audience": invalid_audience}, None, None)
    role = log_role("unit-services")
    grant = {"id": "owned-project-grant", "principalId": ids["5"],
             "resourceId": ids["8"], "appRoleId": role["id"]}
    auth = auth_config()
    validation = auth["identityProviders"]["azureActiveDirectory"]["validation"]
    validation["allowedAudiences"] = [ids["3"], "review"]
    validation["defaultAuthorizationPolicy"]["allowedApplications"] = ["review", "worker", ids["6"]]

    class PreparedAccess(BridgeAccess):
        def request(self, method, url, body=None):
            assert body is None
            if "/projects/" in url:
                return {"identity": {"principalId": ids["5"]}}
            if url.endswith("/accounts/unit-ai" + AI_API):
                return {"identity": {"type": "SystemAssigned", "tenantId": ids["1"], "principalId": ids["4"]},
                        "properties": {"restrictOutboundNetworkAccess": True, "allowedFqdnList": []}}
            if url == GRAPH + "/servicePrincipals/" + ids["5"]:
                return {"appId": ids["6"], "servicePrincipalType": "ManagedIdentity"}
            if url == GRAPH + "/servicePrincipals/" + ids["4"]:
                return {"appId": ids["7"], "servicePrincipalType": "ManagedIdentity"}
            if "/servicePrincipals(appId=" in url:
                return {"id": ids["8"]}
            if "/applications(appId=" in url:
                return {"id": ids["9"], "displayName": "unit-services", "appRoles": [role],
                        "identifierUris": ["api://" + ids["3"]],
                        "api": {"requestedAccessTokenVersion": 2},
                        "optionalClaims": {"accessToken": [{"name": "idtyp"}]}}
            if url.endswith("/appRoleAssignedTo"):
                if grant_kind == "unrelated":
                    return {"value": [{**grant, "appRoleId": ids["1"]}]}
                if grant_kind == "duplicate":
                    return {"value": [grant, {**grant, "id": "different-grant"}]}
                return {"value": [grant]}
            if url.endswith("/config/authsettingsV2" + WEB_API):
                return {"properties": deepcopy(auth)}
            if url.endswith("/config/appsettings/list" + WEB_API):
                return {"properties": {"ITOPS_LOG_BRIDGE_ENABLED": "true", "PRESERVE": "unchanged"}}
            raise AssertionError((method, url))

    controller = PreparedAccess(config, None, None)
    if grant_kind != "bridge":
        with pytest.raises(AccessError, match="unrelated grants"):
            controller.prepare()
        return
    proof, steps = controller.prepare()
    assert proof["version"] == "log-bridge-access-v3"
    aliases = [step for step in steps if step.name == "application-native-audience"]
    assert len(aliases) == int(audience is not None)
    if aliases:
        assert aliases[0].body == {"identifierUris": ["api://" + ids["3"], audience]}
    assert proof["foundry_principal_id"] == ids["4"]
    assert proof["foundry_client_id"] == ids["7"]
    assert next(step for step in steps if step.name == "foundry-log-role").body["principalId"] == ids["4"]
    deletes = [step for step in steps if step.method == "DELETE"]
    assert len(deletes) == int(retire)
    if retire:
        assert deletes[0].url == GRAPH + "/servicePrincipals/" + ids["8"] + "/appRoleAssignedTo/owned-project-grant"
        assert deletes[0].before == [grant] and deletes[0].after == []
    settings = next(step for step in steps if step.name == "settings-unit-review").after
    assert settings["PRESERVE"] == "unchanged"
    assert ids["4"] in settings["ITOPS_LOG_BRIDGE_CALLERS_JSON"]
    assert ids["5"] not in settings["ITOPS_LOG_BRIDGE_CALLERS_JSON"]


def test_native_audience_alias_is_additive_idempotent_and_rejects_malformed_state():
    original = ["api://existing"]
    assert append_native_audience(original, "https://review.azurewebsites.net") == [
        "api://existing", "https://review.azurewebsites.net"]
    assert original == ["api://existing"]
    assert append_native_audience(original, "api://existing") == original
    assert append_native_audience(
        ["https://review.azurewebsites.net", "api://existing"], "https://review.azurewebsites.net"
    ) == ["api://existing", "https://review.azurewebsites.net"]
    for invalid in (None, {}, [None], [""]):
        with pytest.raises(AccessError):
            append_native_audience(invalid, "https://review.azurewebsites.net")
