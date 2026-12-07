"""Append-only meaningful revisions; human state remains separately persisted."""
from copy import deepcopy
from urllib.parse import urlencode

from ..consumer.contracts import digest, utc
from .contracts import SAFETY, is_hash, require, seal, verify_safety, verify_seal
from .projection import SOURCE_FIELDS, validate_projection


def _meaning(projection):
    observed = deepcopy(projection["observed"])
    for episode in observed["episodes"]:
        episode.pop("evidence_event_ids")
        episode.pop("recovery_evidence_event_ids")
    assessment = {key: value for key, value in projection["assessment"].items()
                  if key not in ("review_id", "assessment_sha256", "evidence_manifest_sha256")}
    return {"scope": projection["scope"], "entity": projection["entity"],
            "observed": observed, "assessment": assessment}


def validate_case_revision(value):
    verify_seal(value, "revision_id")
    verify_safety(value)
    require(set(value) == {
        "schema_version", "case_id", "sequence", "supersedes_revision_id", "meaning_sha256",
        "projection", "changes", "delivery", "human_state_managed_separately", "revision_id", *SAFETY,
    } and value["schema_version"] == "watch-output-case-revision-v1", "revision_schema_invalid")
    validate_projection(value["projection"])
    require(value["case_id"] == value["projection"]["case_id"]
            and value["meaning_sha256"] == digest(_meaning(value["projection"])), "revision_binding_differs")
    require(type(value["sequence"]) is int and value["sequence"] > 0
            and (value["supersedes_revision_id"] is None if value["sequence"] == 1
                 else is_hash(value["supersedes_revision_id"])), "revision_sequence_invalid")
    require(value["delivery"] == {"state": "preview_only", "sent": False}
            and value["human_state_managed_separately"] is True, "revision_workflow_invalid")


def reduce_case(previous_revision: dict | None, projection: dict) -> dict | None:
    """Return a revision, or None without an initial supported episode or new meaning.

    The store owns CAS/append transactions and its scan cursor, including advancement
    on a no-op. Normal or unknown evidence without a supported episode does not open
    cases. Existing cases retain normal, recovery and unknown transitions, including
    late-evidence supersession. Source hashes and audit IDs are not triggers.
    """
    validate_projection(projection)
    if previous_revision is None and not projection["observed"]["episodes"]:
        return None
    projection = deepcopy(projection)
    if previous_revision is not None:
        validate_case_revision(previous_revision)
        require(previous_revision["case_id"] == projection["case_id"], "case_identity_differs")
        old, new = previous_revision["projection"]["source"], projection["source"]
        require(old["baseline_start"] == new["baseline_start"], "baseline_changed")
        require(new["sequence"] >= old["sequence"]
                and utc(new["reference_time"]) >= utc(old["reference_time"]), "source_out_of_order")
        if new["sequence"] == old["sequence"]:
            require(all(new[key] == old[key] for key in SOURCE_FIELDS), "source_sequence_conflict")
            if (projection["assessment"]["status"] == "not_available"
                    and projection["scope"] == previous_revision["projection"]["scope"]
                    and previous_revision["projection"]["assessment"]["status"] == "validated"):
                projection["assessment"] = deepcopy(previous_revision["projection"]["assessment"])
                projection.pop("projection_sha256")
                projection = seal(projection, "projection_sha256")
    meaning_hash = digest(_meaning(projection))
    if previous_revision is not None and meaning_hash == previous_revision["meaning_sha256"]:
        return None
    previous = previous_revision["projection"] if previous_revision else None
    old_episodes = {item["episode_key"]: item for item in previous["observed"]["episodes"]} if previous else {}
    new_episodes = {item["episode_key"]: item for item in projection["observed"]["episodes"]}
    changes = {
        "kind": "opened" if previous is None else "superseding_revision",
        "condition_changed": previous is None or previous["observed"]["condition"] != projection["observed"]["condition"],
        "added_episode_keys": sorted(new_episodes.keys() - old_episodes.keys()),
        "removed_episode_keys": sorted(old_episodes.keys() - new_episodes.keys()),
        "updated_episode_keys": sorted(
            key for key in new_episodes.keys() & old_episodes.keys()
            if any(new_episodes[key][name] != old_episodes[key][name] for name in (
                "onset_at", "confirmed_at", "recovered_at", "observed_state"))),
    }
    result = seal({
        "schema_version": "watch-output-case-revision-v1", "case_id": projection["case_id"],
        "sequence": 1 if previous_revision is None else previous_revision["sequence"] + 1,
        "supersedes_revision_id": None if previous_revision is None else previous_revision["revision_id"],
        "meaning_sha256": meaning_hash, "projection": projection, "changes": changes,
        "delivery": {"state": "preview_only", "sent": False}, "human_state_managed_separately": True,
        **SAFETY,
    }, "revision_id")
    validate_case_revision(result)
    return result


def notification_preview(revision: dict) -> dict:
    """No destinations, model text, priority, credentials, or delivery capability."""
    validate_case_revision(revision)
    projection = revision["projection"]
    observed, assessment = projection["observed"], projection["assessment"]
    category = assessment.get("category", "not_available")
    return seal({
        "schema_version": "watch-output-notification-preview-v1",
        "case_id": revision["case_id"], "case_revision_id": revision["revision_id"],
        "subject": "Synthetic watch evidence update",
        "body": (
            f"Observed numerical condition: {observed['condition']}. "
            f"AI assessment: {category}. As of {projection['source']['reference_time']}. "
            "Observed recovery is not verified equipment repair. "
            "Historical evidence only; no current admission or execution authority."
        ),
        "deep_link": "/watch?" + urlencode({
            "watch_id": projection["scope"]["watch_id"], "case_id": revision["case_id"],
        }) + "#outputs",
        "deep_link_requires_authenticated_route": True,
        "delivery": {"state": "preview_only", "sent": False},
        "source": deepcopy(projection["source"]),
        "profile_sha256": projection["scope"]["profile_sha256"],
        "current_admission_authorized": False, **SAFETY,
    }, "preview_id")
