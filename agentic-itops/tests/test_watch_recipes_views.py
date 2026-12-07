import pytest

from tests.watch_recipe_view_fixtures import recipe_view_fixtures, positive_recipe_view_fixtures


@pytest.mark.parametrize("state", ["available", "failed", "uncertain", "pending"])
def test_recipe_facade_projection_fixture_includes_exact_public_shapes(state):
    views = recipe_view_fixtures(state=state)
    assert views["plans"]["plans"][0]["kind"] == "evaluation"
    assert views["plan"]["jobs"][0]["state"] == state
    assert views["job"]["state"] == state
    assert views["plans"]["plans"][0]["authority"]["approved_model"] == "gpt-5-6-luna"
    if state == "pending":
        assert views["job"]["historical_context"] is None
    else:
        assert views["job"]["historical_context"]["split"] == "development"
    assert views["job"]["budget"]["status"] == ("not_admitted" if state == "pending" else "admitted")
    assert views["comparison"]["available"] == (state != "pending")


def test_recipe_proposal_and_empty_projection_fixtures_are_read_only():
    proposal = recipe_view_fixtures(kind="proposal")
    assert proposal["job"]["artifact"]["schema_version"] == "watch-recipe-proposal-result-v1"
    assert proposal["comparison"]["comparison"] is None
    empty = recipe_view_fixtures(seeded=False)
    assert empty["plans"]["plans"] == [] and not empty["status"]["seeded"]
    assert empty["plan"] is empty["job"] is empty["comparison"] is None


def test_positive_views_have_exact_resolvable_strategy_reasons_and_candidate_facts():
    from agentic_itops.consumer.contracts import digest
    from agentic_itops.watch_recipes.proposal import validate_proposal_envelope
    views = positive_recipe_view_fixtures()
    assert views["fixture_provenance"] == "offline_generated_synthetic_capture_fake_provider_no_azure"
    proposal = views["proposal"]["job"]["artifact"]
    validate_proposal_envelope(proposal)
    assert digest(proposal) == views["proposal"]["job"]["result"]["sha256"]
    options = {item["reason_ref"]: item for entry in proposal["catalogue"] for item in entry["fact_options"]}
    assert proposal["model_proposal"]["reason_refs"]
    assert all(reference in options for reference in proposal["model_proposal"]["reason_refs"])
    candidate = views["evaluation"]["job"]["artifact"]
    assert candidate["assessment"]["facts"] and candidate["assessment"]["gaps"]
    assert candidate["evidence_manifest"] and candidate["assessment"]["scope_signal_keys"]
    assert digest(candidate) == views["evaluation"]["job"]["result"]["sha256"]
    context = views["evaluation"]["job"]["historical_context"]
    assert context["snapshot_id"] == candidate["snapshot_id"]
    assert context["revision_id"] == candidate["revision_id"]
    assert context["run_id"] == candidate["run_id"]
    assert context["reference_time"] == candidate["reference_time"]
    assert views["evaluation"]["comparison"]["comparison"]["cases"][0]["comparison"]["candidate"]["passed"]
