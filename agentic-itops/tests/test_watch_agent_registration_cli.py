import pytest

from agentic_itops.consumer.contracts import ContractError, strict_json
from agentic_itops.watch_agent.contracts import COMPRESSOR_PROFILE_NAME, PROFILE_NAME, profile_definition, profile_identity
from agentic_itops.watch_agent.registration import MODEL_DEPLOYMENT, prepare_watch_registration
from scripts.register_watch_agent import ROOT, main
from tests.test_service_deployment import workspace

ENDPOINT = "https://test.services.ai.azure.com/api/projects/test"


@pytest.mark.parametrize("name,version", [
    (PROFILE_NAME, "1"), (PROFILE_NAME, "2"), (PROFILE_NAME, "3"), (COMPRESSOR_PROFILE_NAME, "1"),
])
def test_named_profile_prepare_is_exact_immutable_and_model_free(workspace, monkeypatch, name, version):
    monkeypatch.setattr("scripts.register_watch_agent.FoundryVersionService",
                        lambda *args: pytest.fail("offline preparation constructed provider"))
    argv = ["prepare", "--project-endpoint", ENDPOINT, "--output-dir", str(workspace),
            "--profile-name", name, "--profile-version", version]
    main(argv)
    expected = prepare_watch_registration(
        ENDPOINT, profile_definition(MODEL_DEPLOYMENT, profile_version=version, profile_name=name),
        profile_identity(version, profile_name=name)["sha256"], profile_name=name)
    assert strict_json((workspace / "watch-agent-registration-plan.json").read_bytes()) == expected.document
    assert expected.document["agents"][0]["name"] == name
    assert not (workspace / "watch-agent-registration-receipt.json").exists()
    with pytest.raises(FileExistsError):
        main(argv)


def test_compressor_default_is_compiler_one_not_remote_version(workspace):
    main(["prepare", "--project-endpoint", ENDPOINT, "--output-dir", str(workspace),
          "--profile-name", COMPRESSOR_PROFILE_NAME])
    plan = strict_json((workspace / "watch-agent-registration-plan.json").read_bytes())
    assert plan["portfolio_sha256"] == profile_identity("1", profile_name=COMPRESSOR_PROFILE_NAME)["sha256"]
    assert plan["execution_allowed"] is False


@pytest.mark.parametrize("version", ["2", "3"])
def test_unapproved_compressor_compiler_version_is_rejected(workspace, version):
    with pytest.raises(ContractError):
        main(["prepare", "--project-endpoint", ENDPOINT, "--output-dir", str(workspace),
              "--profile-name", COMPRESSOR_PROFILE_NAME, "--profile-version", version])
    assert not list(workspace.iterdir())


def test_registration_requires_exact_named_plan_before_provider(workspace, monkeypatch):
    monkeypatch.setattr("scripts.register_watch_agent.FoundryVersionService",
                        lambda *args: pytest.fail("unapproved registration constructed provider"))
    with pytest.raises(ValueError, match="exact plan approval"):
        main(["register", "--project-endpoint", ENDPOINT, "--output-dir", str(workspace),
              "--profile-name", COMPRESSOR_PROFILE_NAME, "--tenant-id", "test", "--approved-sha256", "0" * 64])


def test_prepare_rejects_execution_credentials(workspace):
    with pytest.raises(ValueError, match="credentials"):
        main(["prepare", "--project-endpoint", ENDPOINT, "--output-dir", str(workspace), "--tenant-id", "test"])


def test_registration_outputs_stay_inside_ignored_build():
    with pytest.raises(ValueError, match="ignored project"):
        main(["prepare", "--project-endpoint", ENDPOINT, "--output-dir", str(ROOT / "scripts")])
