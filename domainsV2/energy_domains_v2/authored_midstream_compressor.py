"""Offline-only Midstream gas-compressor authoring, independent of liquid physics.

These fictional readings are not a process simulation, engineering design,
operating limits, or a causal diagnosis. No Upstream observations are reused.
Hosted sampling reads compiled fixtures and never imports this module.
"""

from copy import deepcopy
import json

ENTITY_ID = "MS-COMP-001"
LOCATION_ID = "MS-GAS-01"
SOURCE = "authored_midstream_compressor_v1"
SCENARIO = {
    "id": "compressor_degradation",
    "label": "Compressor Degradation",
    "description": "Newly authored fictional standalone Midstream gas-compressor "
                   "readings; no asserted liquid-pump connection or causal diagnosis.",
}

# Fixed append order is part of the event-index contract.
CHANNELS = (
    ("compressor_suction_pressure_kpa", "kPa", (4500, 4520, 4480), (4500, 4520, 4480)),
    ("compressor_discharge_pressure_kpa", "kPa", (6500, 6530, 6470), (5800, 5820, 5780)),
    ("compressor_power_kw", "kW", (800, 808, 792), (1040, 1050, 1030)),
    ("compressor_vibration_index", "index", (1.0, 1.04, 0.96), (2.4, 2.5, 2.3)),
)

# Accepted predecessor 0e32099460b440ee80c1e9da039420febb47cfc05e8776948532fa1cb620ea65.
# Never rerank these identities when extending the authored gas source.
LEGACY_IDENTITIES = tuple(
    json.dumps(["telemetry", f"fictional-gulf-transfer-001-{asset}",
                "fictional-gulf-transfer-001", measurement, None, None],
               separators=(",", ":"))
    for asset, measurement in (
        ("meter-001", "mass_flow"),
        ("pipe-001", "inlet_volume_flow"),
        ("pipe-001", "outlet_volume_flow"),
        ("pump-001", "active_power"),
        ("pump-001", "bearing_temperature"),
        ("pump-001", "speed"),
        ("pump-001", "vibration_velocity_rms"),
        ("tank-001", "liquid_level"),
        ("valve-001", "command_position"),
        ("valve-001", "feedback_position"),
    )
)
LEGACY_OBSERVATIONS_SHA256 = "9d87a1138c28b0435932e9ba41316d41270ca050ad84e4fdc686f45a863d06b2"


def observations(phase: int, at: str, *, degraded: bool = False) -> list[dict]:
    if type(phase) is not int or not 0 <= phase < 3:
        raise ValueError("Compressor authoring requires phase 0, 1 or 2")
    rows = []
    for measurement, unit, normal, changed in CHANNELS:
        rows.append({
            "record_type": "telemetry",
            "entity_id": ENTITY_ID,
            "location_id": LOCATION_ID,
            "simulated_at": at,
            "payload": {
                "measurement": measurement, "unit": unit,
                "value": (changed if degraded else normal)[phase],
                "quality": "good", "source_time_utc": at,
            },
            "context": {
                "details_profile": "domain-details-v1",
                "asset_type": "gas_compressor",
                "site_id": LOCATION_ID,
                "is_synthetic": True,
                "location_is_fictional": True,
                "operational_use": "prohibited",
                "asset": {
                    "asset_type": "gas_compressor",
                    "site_id": LOCATION_ID,
                    "generic_model": "fictional-standalone-gas-compressor",
                    "authoring_source": SOURCE,
                    "semantics": "newly_authored_fictional_asset_not_legacy_liquid_simulator",
                    "engineering_authority": "none",
                },
                "measurement": {
                    "measurement": measurement, "unit": unit,
                    "quantity_kind": ("synthetic_model_index_not_physical_measurement"
                                      if unit == "index" else "synthetic_quantity_in_literal_source_unit"),
                    "cadence_seconds": 60,
                    "cadence_source": "authored_replay_publication_interval",
                    "cadence_semantics": "scheduled_source_interval_not_delivery_freshness",
                    **({"pressure_basis": "absolute",
                        "pressure_basis_semantics": "fictional_authoring_convention_not_sensor_calibration"}
                       if unit == "kPa" else {}),
                },
                "topology": {
                    "semantics": "standalone_fictional_gas_asset_no_asserted_liquid_pump_connection",
                    "source": SOURCE,
                    "links": [], "available_link_count": 0, "omitted_link_count": 0,
                },
            },
        })
    return rows


def snapshot(rows: list[dict]) -> dict:
    return {
        "source": SOURCE,
        "semantics": "newly_authored_standalone_gas_asset_not_legacy_liquid_simulator",
        "engineering_design_or_operational_authority": "none",
        "entity_id": ENTITY_ID,
        "location_id": LOCATION_ID,
        "asset_type": "gas_compressor",
        "observations": deepcopy(rows),
    }
