"""Deterministic cards with original evidence pins, never model-authored routing."""
from urllib.parse import urlencode

from ..consumer.contracts import canonical, digest, utc
from ..watch_outputs.contracts import SAFETY
from ..watch_outputs.reducer import validate_case_revision
from .config import require


def delivery_identity(config, revision):
    return digest(["watch-notification-v1", config.watch_id, revision["case_id"],
                   revision["revision_id"], config.authority.destination_id,
                   config.authority.policy_version])


def actionable(revision):
    observed = revision["projection"]["observed"]
    return (observed["coverage_ready"] is True and not observed["reasons"]
            and bool(observed["episodes"])
            and observed["condition"] in ("active", "recovery_observed"))


def content(config, revision):
    validate_case_revision(revision)
    projection = revision["projection"]
    require(projection["scope"] == config.output_config.scope.document(), "source_scope_differs")
    delivery_id = delivery_identity(config, revision)
    condition = projection["observed"]["condition"]
    assessment = projection["assessment"]
    category = assessment.get("category", "not_available")
    text = (
        f"Numerical condition: {condition}. AI assessment: {category}. "
        f"Evidence reference: {projection['source']['reference_time']}. "
        "Synthetic evidence only; operational use prohibited. "
        "Observed recovery is not verified equipment repair. "
        "Historical as-of evidence does not authorize current action. "
        "Delivery is separate from human case state."
    )
    card = {
        "type": "message", "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None,
            "content": {"type": "AdaptiveCard", "version": "1.2",
                        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                        "body": [
                            {"type": "TextBlock", "text": "Synthetic watch material update", "weight": "Bolder"},
                            {"type": "TextBlock", "text": text, "wrap": True},
                            {"type": "TextBlock", "text": f"Delivery correlation: {delivery_id}", "wrap": True},
                        ]},
        }],
    }
    require(len(canonical(card)) <= 24000, "card_too_large")
    return {
        "delivery_id": delivery_id, "watch_id": config.watch_id, "case_id": revision["case_id"],
        "material_revision_id": revision["revision_id"], "revision_sha256": digest(revision),
        "meaning_sha256": revision["meaning_sha256"], "source": projection["source"],
        "scope": projection["scope"], "destination_id": config.authority.destination_id,
        "endpoint_sha256": config.authority.endpoint_sha256,
        "auth_mode": config.authority.auth_mode, "auth_identity_sha256": config.authority.auth_identity,
        "policy_version": config.authority.policy_version,
        "card": card, "card_sha256": digest(card),
        "deep_link": "/watch?" + urlencode({"watch_id": config.watch_id, "case_id": revision["case_id"]}) + "#outputs",
        "historical_as_of_reference": True, "current_admission_authorized": False,
        "human_state_managed_separately": True, **SAFETY,
    }


def fresh(config, state, reference, material_created_at, now):
    if not config.authorized(now):
        return False
    watermark = utc(state["enrolled_at"])
    reference, material, now = utc(reference), utc(material_created_at), utc(now)
    start, end = utc(config.authority.not_before), utc(config.authority.expires_at)
    return (start <= watermark < reference <= material <= now < end
            and watermark < material
            and (now - reference).total_seconds() <= config.freshness_seconds
            and (now - material).total_seconds() <= config.freshness_seconds)
