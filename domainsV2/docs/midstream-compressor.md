# Newly authored Midstream compressor telemetry

Story 93 M6 adds a **new**, standalone fictional gas compressor, not renamed
Upstream telemetry and not equipment claimed to exist in the legacy liquid
simulator. All data are synthetic examples with no engineering, design,
calibration, diagnostic or operational authority. No causal failure mechanism
or safe/unsafe operating limit is asserted.

## Exact source contract

- Surface and domain: `midstream`; record type: `telemetry`.
- Entity: `MS-COMP-001`; location: `MS-GAS-01`; asset type: `gas_compressor`.
- SchemaVersion remains `1`; Context profile remains `domain-details-v1`.
- Identity append order is the table order below, with no tag or phase identity.
- Pressure is fictional absolute pressure in kPa; the vibration channel is a
  dimensionless synthetic index, **not** mm/s or a vibration safety limit.
- Source and publication interval: 60 seconds. The deterministic three-phase
  cycle repeats; time rebasing does not perform live process calculations.

| Measurement | Unit | Normal phases 0, 1, 2 | `compressor_degradation` phases 0, 1, 2 |
| --- | --- | --- | --- |
| `compressor_suction_pressure_kpa` | kPa | 4500, 4520, 4480 | 4500, 4520, 4480 |
| `compressor_discharge_pressure_kpa` | kPa | 6500, 6530, 6470 | 5800, 5820, 5780 |
| `compressor_power_kw` | kW | 800, 808, 792 | 1040, 1050, 1030 |
| `compressor_vibration_index` | index | 1.00, 1.04, 0.96 | 2.4, 2.5, 2.3 |

These illustrative values describe pressure increase across a fictional gas
compressor and electrical demand. The intervention has lower discharge pressure,
higher power and higher index at unchanged suction in every phase. This describes
co-occurrence, not a diagnosis or a thermodynamic model. There are no additional
observations or hidden detector outcomes in Context.

### Normal-only screening calibration evidence

The following decimal grids describe **authored numeric granularity**, not
sensor resolution, accuracy, uncertainty or engineering calibration. Pressure
and power literals use integer units; the dimensionless vibration literals use
hundredths. No precision/resolution field is emitted in the observation schema.

| Measurement | Normal center | Maximum normal departure from center | Full normal range | Authored numeric grid |
| --- | --- | --- | --- | --- |
| `compressor_suction_pressure_kpa` | 4500 kPa | 20 kPa | 40 kPa | 1 kPa |
| `compressor_discharge_pressure_kpa` | 6500 kPa | 30 kPa | 60 kPa | 1 kPa |
| `compressor_power_kw` | 800 kW | 8 kW | 16 kW | 1 kW |
| `compressor_vibration_index` | 1.00 index | 0.04 index | 0.08 index | 0.01 index |

Consumers can derive strictly positive synthetic absolute-change screening
floors from normal variability and this grid alone. One conservative option is
full normal range plus one grid increment: 41 kPa, 61 kPa, 17 kW and 0.09 index,
respectively. This is a demo screening policy, not an equipment operating,
safety or engineering limit. It does not use intervention amplitudes.

For a neutral normal-only input, call `replay.initial_model("midstream")` and
`replay.sample("midstream", model, phase, at)` for phases 0, 1, 2 with an explicit
UTC `at`; filter the returned observations to entity `MS-COMP-001`, location
`MS-GAS-01`. Do not inject a scenario or consult audit rows during calibration.
The full fourteen-row source frame remains unchanged; consumer pack partitioning
is separate. `Payload.tag_id` and `Payload.phase` are absent (null identity
components), not cycle-position fields. Quality is authored `good`; cadence is
60 seconds with semantics `scheduled_source_interval_not_delivery_freshness`,
not a delivery or equipment-health guarantee.

## Isolation and preservation

The original ten Midstream records remain at indices 0–9, preserving their
identities, order, values, timestamps, context and resulting EventIds for the
same run and sequence. Four compressor records are appended at indices 10–13
in **every** frame. No generic identity reselection runs for Midstream.
Only Midstream's cap changes to fourteen; the other eight surfaces remain ten.

All seven original interventions, including `pump_degradation`, leave the gas
compressor at normal. `compressor_degradation` leaves all ten legacy liquid/pump
records at normal. Recovery/reset returns exactly to the normal phase values.
Topology has zero links and explicitly asserts no liquid-pump connection.

Portal snapshot JSON exposes a separate `standalone_compressor` block; it does
not alter the liquid simulator's catalog or topology. **Inspect selected log
details** shows all fourteen neutral observations. Scenario selection uses the
existing shared controls. Labels and outcomes remain in control/audit paths,
never neutral observation Payload/Context.

## Reproducible authoring and validation

`energy_domains_v2\authored_midstream_compressor.py` is the domain-owned source.
Only the offline builder imports it. Hosted ticks continue reading bounded,
checksummed fixtures, without importing any simulator or authoring module.
Copied `support` sources and their provenance are unchanged.

From the kit root with declared dependencies installed:

```powershell
python scripts\build_replay_fixtures.py
python scripts\export_signal_examples.py --write
python -m unittest discover -s tests -v
```

The builder pins the accepted legacy identity matrix and rejects legacy
observation drift. Tests freeze predecessor digests from fixture version
`0e32099460b440ee80c1e9da039420febb47cfc05e8776948532fa1cb620ea65`,
including complete original Midstream frames/snapshots and all eight other
surfaces. Expected digests are not regenerated by the builder. Manifest
provenance hashes the new source and builder. Golden examples include all four
channels and are exported, never hand-edited.

The maximum two-hour all-surface run becomes 11,280 observations (94 per tick).
Package/file, dynamic-field, batch, outbox, daily-byte, cadence and transport
bounds are unchanged. See [serialization estimates](rich-observations.md).
The changed fixture version requires the existing stopped/drained maintenance
barrier, verified archive and conditional state transition before any approved
deployment. This source change does not authorize deployment, reset state or
establish M6 live acceptance.
