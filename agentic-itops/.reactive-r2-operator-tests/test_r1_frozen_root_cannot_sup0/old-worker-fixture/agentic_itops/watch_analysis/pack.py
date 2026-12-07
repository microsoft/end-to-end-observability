"""Versioned software screening rules, not engineering operating limits."""
from dataclasses import asdict, dataclass
import re

from ..consumer.contracts import ContractError, digest
from ..consumer.detectors import DetectorPolicy


@dataclass(frozen=True)
class SignalSpec:
    measurement: str
    unit: str
    absolute_floor: float


@dataclass(frozen=True)
class WatchPack:
    pack_id: str = "midstream-pump-screening"
    version: str = "1"
    entity_id: str = "fictional-gulf-transfer-001-pump-001"
    location_id: str = "fictional-gulf-transfer-001"
    profile: str = "domain-details-v1"
    signals: tuple[SignalSpec, ...] = (
        SignalSpec("active_power", "kW", 5.0),
        SignalSpec("bearing_temperature", "Cel", 1.0),
        SignalSpec("speed", "rpm", 20.0),
        SignalSpec("vibration_velocity_rms", "mm/s", 0.2),
    )
    relative_floor: float = 0.1
    trend_samples: int = 6
    maximum_rows: int = 2000
    maximum_output_bytes: int = 2_000_000

    def __post_init__(self):
        for value in (self.pack_id, self.version, self.entity_id, self.location_id, self.profile):
            if not isinstance(value, str) or not value or len(value) > 256:
                raise ContractError("watch_pack_identity_invalid")
        if (type(self.signals) is not tuple or not self.signals
                or len(self.signals) > 16
                or any(not isinstance(item, SignalSpec) for item in self.signals)
                or len({item.measurement for item in self.signals}) != len(self.signals)):
            raise ContractError("watch_pack_signals_invalid")
        if (type(self.maximum_rows) is not int or not 1 <= self.maximum_rows <= 2000
                or type(self.maximum_output_bytes) is not int
                or not 1024 <= self.maximum_output_bytes <= 2_000_000
                or type(self.trend_samples) is not int or self.trend_samples != 6):
            raise ContractError("watch_pack_bounds_invalid")
        for item in self.signals:
            self.policy(item)

    def policy(self, signal: SignalSpec) -> DetectorPolicy:
        return DetectorPolicy(
            policy_id=f"{self.pack_id}:{signal.measurement}", version=self.version,
            surface="midstream", record_type="telemetry", measurement=signal.measurement,
            unit=signal.unit, minimum_absolute_change=signal.absolute_floor,
            relative_change=self.relative_floor,
            approval_reference="Story93/M2:synthetic-analytical-screening-only",
            enabled=True, entity_id=self.entity_id, location_id=self.location_id,
        )

    @property
    def sha256(self) -> str:
        return digest(self.identity())

    def identity(self) -> dict:
        result = asdict(self)
        result["signals"] = [asdict(item) for item in self.signals]
        result["detector_policies"] = [self.policy(item).sha256 for item in self.signals]
        result["calibration_basis"] = (
            "domainsV2/support/domains/midstream/src/iot_midstream_simulator/simulation.py: "
            "literal source units; nominal vibration 1.4 mm/s, rated speed 1780 rpm, "
            "synthetic measurement uncertainty max(abs(latent)*0.0005,0.00001). "
            "Conservative software absolute floors 0.2 mm/s,1 Cel,20 rpm,5 kW; "
            "10% relative floor and 6*MAD for deviation. Trend uses absolute movement "
            "floor with six consecutive valid points. Not fitted to acceptance outcomes."
        )
        result["limitations"] = [
            "Fictional exact pump/location/profile only; no physical-health or causal claims.",
            "Software screening calibration is not an engineering limit or validated fault model.",
            "Fixed ten-minute baseline needs at least ten valid samples with no >90s gaps.",
            "Source-age uses SimulatedAt minus source_time_utc; delivery age is not source age.",
            "Observed cadence estimates cannot establish a producer delivery schedule.",
            "Comparisons require exact observation timestamps; no interpolation or causation.",
        ]
        return result


def default_pack() -> WatchPack:
    return WatchPack()


@dataclass(frozen=True)
class CompressorPack(WatchPack):
    pack_id: str = "midstream-compressor-screening"
    entity_id: str = "MS-COMP-001"
    location_id: str = "MS-GAS-01"
    signals: tuple[SignalSpec, ...] = (
        SignalSpec("compressor_suction_pressure_kpa", "kPa", 41.0),
        SignalSpec("compressor_discharge_pressure_kpa", "kPa", 61.0),
        SignalSpec("compressor_power_kw", "kW", 17.0),
        SignalSpec("compressor_vibration_index", "index", 0.09),
    )
    comparison_pairs: tuple[tuple[str, str], ...] = (
        ("compressor_discharge_pressure_kpa", "compressor_suction_pressure_kpa"),
        ("compressor_vibration_index", "compressor_power_kw"),
    )

    def __post_init__(self):
        super().__post_init__()
        measurements = {signal.measurement for signal in self.signals}
        if (type(self.comparison_pairs) is not tuple or len(self.comparison_pairs) != 2
                or any(type(pair) is not tuple or len(pair) != 2 or pair[0] == pair[1]
                       or any(name not in measurements for name in pair) for pair in self.comparison_pairs)):
            raise ContractError("watch_pack_comparison_invalid")

    def policy(self, signal: SignalSpec) -> DetectorPolicy:
        return DetectorPolicy(
            policy_id=f"{self.pack_id}:{signal.measurement}", version=self.version,
            surface="midstream", record_type="telemetry", measurement=signal.measurement,
            unit=signal.unit, minimum_absolute_change=signal.absolute_floor,
            relative_change=self.relative_floor,
            approval_reference="Story93/M6:synthetic-compressor-screening-only",
            enabled=True, entity_id=self.entity_id, location_id=self.location_id,
        )

    def identity(self) -> dict:
        result = asdict(self)
        result["signals"] = [asdict(item) for item in self.signals]
        result["detector_policies"] = [self.policy(item).sha256 for item in self.signals]
        result["comparison_pairs"] = [list(pair) for pair in self.comparison_pairs]
        result["calibration_basis"] = {
            "source": "domainsV2/docs/midstream-compressor.md#normal-only-screening-calibration-evidence",
            "authoring_source": "authored_midstream_compressor_v1",
            "normal_cycle": {
                "compressor_suction_pressure_kpa": [4500, 4520, 4480],
                "compressor_discharge_pressure_kpa": [6500, 6530, 6470],
                "compressor_power_kw": [800, 808, 792],
                "compressor_vibration_index": [1.0, 1.04, 0.96],
            },
            "authored_granularity": [1.0, 1.0, 1.0, 0.01],
            "absolute_floor_rule": "full_normal_cycle_range_plus_one_authored_numeric_grid_step",
            "deviation_rule": "maximum_of_absolute_floor_10_percent_baseline_magnitude_and_6_MAD",
            "trend_rule": "six_consecutive_valid_points_robust_slope_and_absolute_movement_floor",
            "cadence_seconds": 60,
            "calibration_exclusions": "No intervention amplitudes, acceptance outcomes, sensor accuracy or physical limits.",
        }
        result["limitations"] = [
            "Fictional exact gas_compressor MS-COMP-001 at MS-GAS-01 only; no pump topology link.",
            "Pressure is fictional absolute kPa; power literal synthetic kW; vibration dimensionless index, not mm/s.",
            "Authored numeric granularity is not sensor resolution, accuracy or calibration.",
            "Software screening is not an equipment-health, safety, engineering-limit or causal assessment.",
            "Fixed ten-minute baseline needs ten good samples; 90s gaps and 180s source-age guards remain.",
            "Three valid samples confirm deviation and observed recovery; missing/bad/stale never establish recovery.",
            "Exact-time comparisons do not interpolate, subtract unlike units or establish causation.",
            "Complete accepted source evidence is retained, including unrelated assets.",
        ]
        return result


ApprovedWatchPack = WatchPack | CompressorPack


def resolve_pack(pack_id: str, version: str, expected_sha256: str) -> ApprovedWatchPack:
    for pack in (WatchPack(), CompressorPack()):
        if (type(pack_id) is str and type(version) is str and type(expected_sha256) is str
                and (pack_id, version, expected_sha256) == (pack.pack_id, pack.version, pack.sha256)):
            return pack
    raise ContractError("watch_pack_not_approved")


def validate_watch_pack(*, watch_id: str, source_watch_id: str, pack: ApprovedWatchPack) -> None:
    if any(type(value) is not str or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", value)
           for value in (watch_id, source_watch_id)):
        raise ContractError("watch_pack_watch_binding_invalid")
    if type(pack) not in (WatchPack, CompressorPack):
        raise ContractError("watch_pack_not_approved")
    approved = resolve_pack(pack.pack_id, pack.version, pack.sha256)
    if type(pack) is not type(approved) or pack != approved:
        raise ContractError("watch_pack_not_approved")
    if ((type(pack) is WatchPack and watch_id != source_watch_id)
            or (type(pack) is CompressorPack and (watch_id, source_watch_id) !=
                ("midstream-compressor-v1", "midstream-observations-v1"))):
        raise ContractError("watch_pack_watch_binding_invalid")
