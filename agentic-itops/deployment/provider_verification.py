"""Isolated, one-shot private SCM verification; no deployment or data-plane writes."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from uuid import UUID

from .bootstrap import BootstrapError, _auth, canonical, private_tls

VERSION = "private-scm-deployment-verification-v1"
MAX_AGE_SECONDS = 900
MAX_DURATION_SECONDS = 180
SERVICES = {"worker", "tools", "publisher"}


def require(condition, message):
    if not condition:
        raise BootstrapError(message)


def strict_json(raw):
    require(isinstance(raw, bytes) and len(raw) <= 2_000_000, "bounded complete provider JSON required")

    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "duplicate provider JSON key")
            result[key] = value
        return result

    def constant(_value):
        raise BootstrapError("non-finite provider JSON value")

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise BootstrapError("invalid complete provider JSON; no prefix accepted") from exc


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(result.tzinfo is not None, "provider timestamp requires timezone")
    return result


def validate_contract(value, suffix):
    require(isinstance(value, dict) and set(value) == {
        "version", "approval_id", "source_scope_sha256", "release_proof_sha256", "targets"
    } and value["version"] == VERSION, "exact provider verification contract required")
    require(isinstance(value["approval_id"], str) and re.fullmatch(r"[a-z0-9-]{1,100}", value["approval_id"]),
            "explicit provider approval identity required")
    for key in ("source_scope_sha256", "release_proof_sha256"):
        require(isinstance(value[key], str) and re.fullmatch("[a-f0-9]{64}", value[key]),
                "exact provider source/release digest required")
    require(isinstance(value["targets"], dict) and set(value["targets"]) == SERVICES,
            "exact worker/tools/publisher verification targets required")
    for service, target in value["targets"].items():
        require(isinstance(target, dict) and set(target) == {"deployment_id", "package_sha256", "scm_host"}
                and target["scm_host"] == f"func-{service}-{suffix}.scm.azurewebsites.net"
                and isinstance(target["deployment_id"], str)
                and re.fullmatch(r"[a-f0-9-]{36}", target["deployment_id"])
                and UUID(target["deployment_id"]).int != 0
                and isinstance(target["package_sha256"], str)
                and re.fullmatch("[a-f0-9]{64}", target["package_sha256"]),
                "provider target must be an exact owned deployment and frozen ZIP digest")
    return value


def selected(document, expected_id):
    require(isinstance(document, dict) and document.get("id") == expected_id
            and document.get("active") is True and document.get("complete") is True
            and type(document.get("status")) is int and document["status"] == 4,
            "expected SCM deployment is not uniquely active, complete and successful")
    return {key: document[key] for key in ("id", "active", "complete", "status")}


def inventory(document, expected_id):
    require(isinstance(document, list) and 0 < len(document) <= 1000
            and all(isinstance(item, dict) for item in document), "bounded complete SCM inventory required")
    active = [item for item in document if item.get("active") is True]
    require(len(active) == 1 and sum(item.get("id") == expected_id for item in document) == 1,
            "ambiguous or missing active SCM deployment")
    return selected(active[0], expected_id)


def verify(manifest, credential, client, journal, manifest_sha256, attempt_id):
    contract = validate_contract(manifest["provider_verification"],
                                 manifest["bootstrap_site"].removeprefix("app-bootstrap-"))
    require("verify-deployments" not in journal.data, "provider verification is one-shot; never refresh an old receipt")
    started = datetime.now(timezone.utc)
    journal.save("verify-deployments", {"state": "intent", "attempt_id": attempt_id,
                                      "manifest_sha256": manifest_sha256, "started_at_utc": started.isoformat()})
    services = {}
    for service in sorted(SERVICES):
        target = contract["targets"][service]
        host = target["scm_host"]
        private_tls(host)
        observations = []
        for kind in ("inventory_before", "exact", "inventory_after"):
            require((datetime.now(timezone.utc) - started).total_seconds() <= MAX_DURATION_SECONDS,
                    "private provider verification deadline expired")
            url = f"https://{host}/api/deployments" + (
                "/" + target["deployment_id"] if kind == "exact" else "")
            response = client.get(url, headers={
                **_auth(credential, "https://management.azure.com/.default"), "Cache-Control": "no-cache"})
            if response.status_code != 200:
                journal.save("verify-deployments", {
                    "state": "failed", "attempt_id": attempt_id, "manifest_sha256": manifest_sha256,
                    "service": service, "http_status": response.status_code,
                    "permission_changes_permitted": False,
                })
            require(response.status_code == 200,
                    f"private provider {service} GET HTTP {response.status_code}; no permissions are granted")
            require(len(response.content) <= 2_000_000, "SCM response exceeds verification bound")
            document = strict_json(response.content)
            chosen = (selected if kind == "exact" else inventory)(document, target["deployment_id"])
            observations.append({
                "kind": kind, "method": "GET", "url": url, "http_status": 200,
                "observed_at_utc": datetime.now(timezone.utc).isoformat(),
                "body_sha256": sha256(response.content).hexdigest(), "selected": chosen,
            })
        services[service] = {**target, "observations": observations}
    receipt = {
        "version": VERSION, "state": "verified", "source": "private_scm_authenticated_GET",
        "manifest_sha256": manifest_sha256, "bootstrap_deployment_id": manifest["deployment_id"],
        "attempt_id": attempt_id, "bootstrap_object_id": manifest["bootstrap_object_id"],
        "approval_id": contract["approval_id"], "source_scope_sha256": contract["source_scope_sha256"],
        "release_proof_sha256": contract["release_proof_sha256"],
        "started_at_utc": started.isoformat(), "completed_at_utc": datetime.now(timezone.utc).isoformat(),
        "max_age_seconds": MAX_AGE_SECONDS, "services": services,
        "package_digest_basis": "frozen_release_provenance_not_a_fresh_SCM_ZIP_download",
        "azure_writes": False, "inference_performed": False,
    }
    validate_receipt(receipt, manifest, manifest_sha256, attempt_id)
    return {"state": "complete", "receipt": receipt, "receipt_sha256": sha256(canonical(receipt)).hexdigest()}


def validate_receipt(receipt, manifest, manifest_sha256, attempt_id, *, now=None):
    now = now or datetime.now(timezone.utc)
    contract = validate_contract(manifest["provider_verification"],
                                 manifest["bootstrap_site"].removeprefix("app-bootstrap-"))
    require(isinstance(receipt, dict) and set(receipt) == {
        "version", "state", "source", "manifest_sha256", "bootstrap_deployment_id", "attempt_id",
        "bootstrap_object_id", "approval_id", "source_scope_sha256", "release_proof_sha256",
        "started_at_utc", "completed_at_utc", "max_age_seconds", "services", "package_digest_basis",
        "azure_writes", "inference_performed",
    }, "exact bounded private provider receipt required")
    expected = {
        "version": VERSION, "state": "verified", "source": "private_scm_authenticated_GET",
        "manifest_sha256": manifest_sha256, "bootstrap_deployment_id": manifest["deployment_id"],
        "attempt_id": attempt_id, "bootstrap_object_id": manifest["bootstrap_object_id"],
        **{key: contract[key] for key in ("approval_id", "source_scope_sha256", "release_proof_sha256")},
        "max_age_seconds": MAX_AGE_SECONDS,
        "package_digest_basis": "frozen_release_provenance_not_a_fresh_SCM_ZIP_download",
    }
    require(all(receipt[key] == value for key, value in expected.items())
            and receipt["azure_writes"] is False and receipt["inference_performed"] is False,
            "private provider receipt source/attempt/approval binding differs")
    require(str(UUID(attempt_id)) == attempt_id, "exact bootstrap attempt UUID required")
    start, end = timestamp(receipt["started_at_utc"]), timestamp(receipt["completed_at_utc"])
    require(0 <= (end - start).total_seconds() <= MAX_DURATION_SECONDS
            and -30 <= (now - start).total_seconds() <= MAX_AGE_SECONDS
            and -30 <= (now - end).total_seconds() <= MAX_AGE_SECONDS,
            "private provider receipt expired or inconsistent; never refresh timestamps")
    require(isinstance(receipt["services"], dict) and set(receipt["services"]) == SERVICES,
            "all three private services must be freshly verified")
    for service, target in contract["targets"].items():
        actual = receipt["services"][service]
        require(isinstance(actual, dict) and set(actual) == {*target, "observations"}
                and all(actual[key] == value for key, value in target.items())
                and isinstance(actual["observations"], list) and len(actual["observations"]) == 3,
                "private provider target/provenance differs")
        last = start
        for kind, observation in zip(("inventory_before", "exact", "inventory_after"), actual["observations"]):
            url = f"https://{target['scm_host']}/api/deployments" + (
                "/" + target["deployment_id"] if kind == "exact" else "")
            require(set(observation) == {"kind", "method", "url", "http_status", "observed_at_utc",
                                         "body_sha256", "selected"}
                    and observation["kind"] == kind and observation["method"] == "GET"
                    and observation["url"] == url and type(observation["http_status"]) is int
                    and observation["http_status"] == 200
                    and re.fullmatch("[a-f0-9]{64}", observation["body_sha256"]),
                    "provider receipt must describe exact authenticated GET observations")
            require(set(observation["selected"]) == {"id", "active", "complete", "status"},
                    "bounded SCM status fields required")
            selected(observation["selected"], target["deployment_id"])
            observed = timestamp(observation["observed_at_utc"])
            require(last <= observed <= end, "provider observation chronology differs")
            last = observed
    return receipt
