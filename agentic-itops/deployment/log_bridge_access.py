"""Plan and apply only the native Foundry account identity's read-only bridge access."""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re
import time
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx

from agentic_itops.consumer.contracts import canonical, digest, strict_json


ARM = "https://management.azure.com"
GRAPH = "https://graph.microsoft.com/v1.0"
WEB_API = "?api-version=2024-04-01"
AI_API = "?api-version=2025-06-01"
ROLE_KEYS = ("id", "allowedMemberTypes", "description", "displayName", "isEnabled", "value")


class AccessError(RuntimeError):
    pass


def log_role(application_name):
    return {
        "id": str(uuid5(NAMESPACE_URL, f"agentic-itops/us93/{application_name}/Logs.Read")),
        "allowedMemberTypes": ["Application"],
        "description": "Read scoped synthetic log evidence through the Foundry bridge",
        "displayName": "Logs.Read", "isEnabled": True, "value": "Logs.Read",
    }


def append_log_role(roles, role):
    if not isinstance(roles, list):
        raise AccessError("application roles must be an explicit array")
    normalized = [{key: item[key] for key in ROLE_KEYS} for item in roles]
    matches = [item for item in normalized if item["id"] == role["id"] or item["value"] == "Logs.Read"]
    if matches and matches != [role]:
        raise AccessError("existing log role differs from its read-only contract")
    return sorted(normalized if matches else [*normalized, role], key=lambda item: item["id"])


def normalize_identifier_uris(uris):
    if not isinstance(uris, list) or any(not isinstance(uri, str) or not uri for uri in uris):
        raise AccessError("existing application identifier URIs must be an explicit string array")
    return sorted(uris)


def append_native_audience(uris, audience):
    normalized = normalize_identifier_uris(uris)
    return normalized if audience in normalized else sorted([*normalized, audience])


def gateway_auth(properties, foundry_client_id, service_client_id, *, retire_client_id=None):
    result = deepcopy(properties)
    if (result.get("platform", {}).get("enabled") is not True
            or result.get("globalValidation", {}).get("requireAuthentication") is not True
            or result["globalValidation"].get("excludedPaths")):
        raise AccessError("review gateway must remain authenticated without excluded paths")
    validation = result["identityProviders"]["azureActiveDirectory"]["validation"]
    if service_client_id not in validation.get("allowedAudiences", []):
        raise AccessError("existing service audience must already be accepted")
    policy = validation.get("defaultAuthorizationPolicy", {})
    callers = policy.get("allowedApplications")
    if not isinstance(callers, list) or not callers or policy.get("allowedPrincipals"):
        raise AccessError("unexpected gateway caller restrictions require explicit reconciliation")
    if retire_client_id is not None:
        if retire_client_id == foundry_client_id:
            raise AccessError("cannot retire the native Foundry caller")
        callers[:] = [client for client in callers if client != retire_client_id]
    if foundry_client_id not in callers:
        callers.append(foundry_client_id)
    return result


@dataclass
class Step:
    name: str
    url: str
    method: str
    before: object
    after: object
    read: object
    body: object

    def proof(self):
        return {"name": self.name, "url": self.url, "method": self.method,
                "before_sha256": digest(self.before), "after_sha256": digest(self.after),
                "change_required": self.before != self.after}


class BridgeAccess:
    def __init__(self, config, credential, client):
        expected = {"tenant_id", "subscription_id", "resource_group", "foundry_account",
                    "foundry_project", "review_site", "worker_site", "service_application_client_id"}
        optional = {"retire_project_caller", "native_tool_audience"}
        if (not isinstance(config, dict) or not expected.issubset(config)
                or set(config) - expected - optional):
            raise AccessError("exact bridge deployment context fields required")
        if type(config.get("retire_project_caller", False)) is not bool:
            raise AccessError("explicit boolean project-caller retirement required")
        for key in ("tenant_id", "subscription_id", "service_application_client_id"):
            if str(UUID(config[key])) != config[key] or UUID(config[key]).int == 0:
                raise AccessError("canonical nonzero deployment UUID required")
        for key in expected - {"tenant_id", "subscription_id", "service_application_client_id"}:
            if not isinstance(config[key], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,89}", config[key]):
                raise AccessError("invalid deployment resource name")
        if ("native_tool_audience" in config
                and config["native_tool_audience"] != "https://" + config["review_site"] + ".azurewebsites.net"):
            raise AccessError("native audience alias must be the exact review HTTPS origin")
        self.config, self.credential, self.client = config, credential, client
        self.scope = (f"/subscriptions/{config['subscription_id']}"
                      f"/resourceGroups/{config['resource_group']}")

    def request(self, method, url, body=None):
        if url.startswith(GRAPH + "/"):
            token_scope = "https://graph.microsoft.com/.default"
        elif url.startswith(ARM + self.scope + "/providers/"):
            token_scope = ARM + "/.default"
        else:
            raise AccessError("unexpected authenticated bridge control-plane target")
        response = self.client.request(
            method, url, headers={"Authorization": "Bearer " + self.credential.get_token(token_scope).token},
            **({"json": body} if body is not None else {}), timeout=90, follow_redirects=False)
        if response.status_code not in (200, 201, 202, 204):
            raise AccessError(f"bridge access operation returned HTTP{response.status_code}")
        return strict_json(response.content) if response.content else {}

    def prepare(self):
        config = self.config
        account = ARM + self.scope + "/providers/Microsoft.CognitiveServices/accounts/" + config["foundry_account"]
        project = self.request("GET", account + "/projects/" + config["foundry_project"] + AI_API)
        project_oid = str(UUID(project["identity"]["principalId"]))
        project_principal = self.request("GET", GRAPH + "/servicePrincipals/" + project_oid)
        project_client_id = str(UUID(project_principal["appId"]))
        identity = self.request("GET", account + AI_API)["identity"]
        if identity.get("type") != "SystemAssigned" or identity.get("tenantId") != config["tenant_id"]:
            raise AccessError("expected existing Foundry account system identity in the approved tenant")
        oid = str(UUID(identity["principalId"]))
        principal = self.request("GET", GRAPH + "/servicePrincipals/" + oid)
        if principal.get("servicePrincipalType") != "ManagedIdentity":
            raise AccessError("native Foundry caller is not a managed identity")
        foundry_client_id = str(UUID(principal["appId"]))
        if oid == project_oid or foundry_client_id == project_client_id:
            raise AccessError("account and project identities must be distinct")
        services = self.request(
            "GET", GRAPH + f"/servicePrincipals(appId='{config['service_application_client_id']}')")
        application = self.request(
            "GET", GRAPH + f"/applications(appId='{config['service_application_client_id']}')")
        if (application.get("api", {}).get("requestedAccessTokenVersion") != 2
                or not any(item.get("name") == "idtyp"
                           for item in (application.get("optionalClaims") or {}).get("accessToken", []))):
            raise AccessError("existing services application must issue app-only v2 identity claims")
        role = log_role(application["displayName"])
        app_url = GRAPH + "/applications/" + application["id"]

        def read_roles():
            return sorted([{key: value[key] for key in ROLE_KEYS}
                           for value in self.request("GET", app_url)["appRoles"]], key=lambda item: item["id"])

        before = sorted([{key: value[key] for key in ROLE_KEYS} for value in application["appRoles"]],
                        key=lambda item: item["id"])
        after = append_log_role(before, role)
        steps = [Step("application-log-role", app_url, "PATCH", before, after, read_roles, {"appRoles": after})]
        if "native_tool_audience" in config:
            def read_audiences():
                return normalize_identifier_uris(self.request("GET", app_url)["identifierUris"])

            before = normalize_identifier_uris(application["identifierUris"])
            after = append_native_audience(before, config["native_tool_audience"])
            steps.append(Step("application-native-audience", app_url, "PATCH", before, after,
                              read_audiences, {"identifierUris": after}))
        assignments_url = GRAPH + "/servicePrincipals/" + services["id"] + "/appRoleAssignedTo"
        grant = {"principalId": oid, "resourceId": services["id"], "appRoleId": role["id"]}

        def read_assignment():
            response = self.request("GET", assignments_url)
            if response.get("@odata.nextLink"):
                raise AccessError("unexpected assignment pagination requires reconciliation")
            matches = [value for value in response["value"] if value.get("principalId") == oid]
            if any(value.get("appRoleId") != role["id"] for value in matches) or len(matches) > 1:
                raise AccessError("Foundry account has unexpected or duplicate service grants")
            return [{key: value.get(key) for key in grant} for value in matches]

        steps.append(Step("foundry-log-role", assignments_url, "POST",
                          read_assignment(), [grant], read_assignment, grant))
        retirement = None
        if config.get("retire_project_caller", False):
            def read_project_assignments():
                response = self.request("GET", assignments_url)
                if response.get("@odata.nextLink"):
                    raise AccessError("unexpected assignment pagination requires reconciliation")
                matches = [value for value in response["value"] if value.get("principalId") == project_oid]
                if len(matches) > 1 or any(value.get("appRoleId") != role["id"] for value in matches):
                    raise AccessError("project has unrelated grants; do not retire its access automatically")
                return matches

            existing = read_project_assignments()
            if existing:
                assignment_id = existing[0]["id"]
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", assignment_id):
                    raise AccessError("unexpected project assignment identity")

                def read_retirement():
                    return [{key: item[key] for key in ("id", "principalId", "resourceId", "appRoleId")}
                            for item in read_project_assignments()]

                retirement = Step(
                    "retire-project-log-role", assignments_url + "/" + assignment_id, "DELETE",
                    read_retirement(), [], read_retirement, None)
        site_base = ARM + self.scope + "/providers/Microsoft.Web/sites/"
        auth_url = site_base + config["review_site"] + "/config/authsettingsV2" + WEB_API

        def read_auth():
            return self.request("GET", auth_url)["properties"]

        before = read_auth()
        after = gateway_auth(
            before, foundry_client_id, config["service_application_client_id"],
            retire_client_id=project_client_id if config.get("retire_project_caller", False) else None)
        steps.append(Step("review-auth-caller", auth_url, "PUT", before, after, read_auth, {"properties": after}))
        for site, additions in (
            (config["review_site"], {
                "ITOPS_LOG_BRIDGE_ENABLED": "true",
                "ITOPS_LOG_BRIDGE_CALLERS_JSON": canonical(
                    [{"oid": oid, "client_id": foundry_client_id, "roles": ["Logs.Read"]}]).decode()}),
            (config["worker_site"], {"ITOPS_LOG_BRIDGE_ENABLED": "true"}),
        ):
            settings_url = site_base + site + "/config/appsettings"

            def read_settings(url=settings_url):
                return self.request("POST", url + "/list" + WEB_API)["properties"]

            before = read_settings()
            after = {**before, **additions}
            steps.append(Step("settings-" + site, settings_url + WEB_API, "PUT",
                              before, after, read_settings, {"properties": after}))
            if site == config["review_site"] and retirement is not None:
                steps.append(retirement)
        account_url = account + AI_API

        def read_egress():
            properties = self.request("GET", account_url)["properties"]
            return {"restrictOutboundNetworkAccess": properties.get("restrictOutboundNetworkAccess"),
                    "allowedFqdnList": properties.get("allowedFqdnList") or []}

        before = read_egress()
        if before["restrictOutboundNetworkAccess"] is not True:
            raise AccessError("existing restricted Foundry egress must remain enabled")
        if not isinstance(before["allowedFqdnList"], list) or any(
                not isinstance(item, str) for item in before["allowedFqdnList"]):
            raise AccessError("unexpected existing outbound hostname contract")
        hostname = config["review_site"] + ".azurewebsites.net"
        after = {**before, "allowedFqdnList": list(dict.fromkeys([*before["allowedFqdnList"], hostname]))}
        steps.append(Step("foundry-review-egress", account_url, "PATCH",
                          before, after, read_egress, {"properties": {"allowedFqdnList": after["allowedFqdnList"]}}))
        proof = {
            "version": "log-bridge-access-v3", "context": config,
            "foundry_principal_id": oid, "foundry_client_id": foundry_client_id,
            "project_principal_id": project_oid, "project_client_id": project_client_id,
            "role": role, "steps": [step.proof() for step in steps],
        }
        return proof, steps

    def apply(self, approved, directory):
        proof, steps = self.prepare()
        if proof != approved:
            raise AccessError("access state changed after planning; inspect before authorizing another plan")
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        intent = directory / "access-intent.json"
        with intent.open("xb") as stream:
            stream.write(canonical({"plan_sha256": digest(proof), "created_at_utc": datetime.now(timezone.utc).isoformat()}))
        for index, step in enumerate(steps):
            current = step.read()
            if current != step.before:
                raise AccessError("concurrent change before " + step.name)
            if current != step.after:
                if step.name == "foundry-log-role":
                    principal_url = GRAPH + f"/servicePrincipals(appId='{self.config['service_application_client_id']}')"
                    for attempt in range(25):
                        roles = self.request("GET", principal_url).get("appRoles", [])
                        if any(role.get("id") == step.body["appRoleId"] for role in roles):
                            break
                        if attempt == 24:
                            raise AccessError("application role has not propagated; no assignment submitted")
                        time.sleep(5)
                with (directory / f"step-{index}-intent.json").open("xb") as stream:
                    stream.write(canonical(step.proof()))
                self.request(step.method, step.url, step.body)
                for attempt in range(25):
                    if step.read() == step.after:
                        break
                    if attempt == 24:
                        raise AccessError("write did not converge; reconcile without replay: " + step.name)
                    time.sleep(5)
            with (directory / f"step-{index}-receipt.json").open("xb") as stream:
                stream.write(canonical({"name": step.name, "state": "verified", "after_sha256": digest(step.after)}))
        receipt = {"state": "complete", "plan_sha256": digest(proof),
                   "completed_at_utc": datetime.now(timezone.utc).isoformat()}
        with (directory / "access-receipt.json").open("xb") as stream:
            stream.write(canonical(receipt))
        return receipt


def main():
    from azure.identity import AzureCliCredential

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--plan-sha256")
    args = parser.parse_args()
    config = strict_json(args.config.read_bytes())
    with AzureCliCredential(tenant_id=config["tenant_id"]) as credential, httpx.Client() as client:
        controller = BridgeAccess(config, credential, client)
        if args.execute:
            if args.journal is None or args.plan_sha256 is None:
                parser.error("--execute requires a new --journal directory and --plan-sha256")
            plan = Path(".azure") / "deployment-plan.md"
            if "\nStatus: Validated\n" not in plan.read_text("utf-8"):
                raise AccessError("bridge deployment plan must be Validated")
            raw = args.plan.read_bytes()
            if sha256(raw).hexdigest() != args.plan_sha256:
                raise AccessError("access plan differs from the validated digest")
            result = controller.apply(strict_json(raw), args.journal)
        else:
            result, _ = controller.prepare()
            with args.plan.open("xb") as stream:
                stream.write(canonical(result))
        print(canonical(result).decode())


if __name__ == "__main__":
    main()
