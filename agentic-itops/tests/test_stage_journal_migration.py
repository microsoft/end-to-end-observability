"""Offline DDL-boundary and migration-execution regressions, not live SQL proof."""
from hashlib import sha256
import json
from pathlib import Path
import re
from unittest.mock import Mock

import pytest

from agentic_itops.consumer.contracts import ContractError
from deployment.migrate import MIGRATIONS, MigrationError, apply_migrations, split_batches
from tests.test_service_deployment import Cursor
from tests.test_stage_journal import fixture, identity, events


ROOT = Path(__file__).resolve().parents[1]
STAGE = next(item for item in MIGRATIONS if item.name == "application-stage/001")


def test_stage_first_batch_uses_legal_unicode_storage_without_relaxing_bound():
    payload = (ROOT / STAGE.path).read_bytes()
    batches = split_batches(payload.decode("utf-8-sig"))
    assert len(batches) == 2
    first = batches[0]
    assert "CREATE TABLE dbo.consumer_stage_events" in first
    assert "CREATE OR ALTER TRIGGER" not in first
    assert "metadata_json nvarchar(max) NOT NULL" in first
    assert "ISJSON(metadata_json)=1 AND DATALENGTH(metadata_json)<=16000" in first
    assert "\x00" not in first and "?" not in first
    assert split_batches(("\ufeff" + payload.decode()).encode().decode("utf-8-sig")) == batches


@pytest.mark.parametrize("migration", MIGRATIONS, ids=lambda item: item.name)
def test_all_migration_finite_unicode_type_lengths_fit_sql_server(migration):
    sql = (ROOT / migration.path).read_text(encoding="utf-8-sig")
    for match in re.finditer(r"\b(?:nvarchar|nchar)\s*\(\s*(\d+)\s*\)", sql, re.I):
        assert 1 <= int(match[1]) <= 4000, (
            f"{migration.name}: SQL Server Unicode finite lengths are byte-pairs limited to 4000")


def test_actual_stage_batches_execute_without_parameters_and_ledger_after_both():
    cursor = Cursor()
    connection = Mock(cursor=Mock(return_value=cursor))
    receipt = apply_migrations(connection, ROOT, [STAGE])
    payload = (ROOT / STAGE.path).read_bytes()
    batches = split_batches(payload.decode("utf-8-sig"))
    for batch in batches:
        assert (batch, ()) in cursor.commands
    commands = [sql for sql, _ in cursor.commands]
    ledger_index = next(index for index, sql in enumerate(commands)
                        if sql.startswith("INSERT INTO dbo.itops_deployment_migrations"))
    assert commands.index("BEGIN TRANSACTION") < commands.index(batches[0])
    assert commands.index(batches[0]) < commands.index(batches[1]) < ledger_index
    assert ledger_index < commands.index("COMMIT TRANSACTION")
    assert receipt == [{
        "migration": STAGE.name, "sha256": sha256(payload).hexdigest(), "status": "applied"}]


def test_actual_first_batch_failure_rolls_back_without_trigger_or_migration_receipt():
    batches = split_batches((ROOT / STAGE.path).read_bytes().decode("utf-8-sig"))

    class ProgrammingError(Exception):
        driver_error = "Syntax error or access violation"
        ddbc_error = "parameter type rejected; private-provider-content"

    class FailedCursor(Cursor):
        def execute(self, sql, *parameters):
            super().execute(sql, *parameters)
            if sql == batches[0]:
                assert parameters == ()
                raise ProgrammingError("must-not-be-reflected")
            return self

    cursor = FailedCursor()
    connection = Mock(cursor=Mock(return_value=cursor))
    with pytest.raises(MigrationError) as caught:
        apply_migrations(connection, ROOT, [STAGE])
    details = json.loads(str(caught.value))
    assert details["phase"] == "apply:application-stage/001:1"
    assert details["provider_error_type"] == "ProgrammingError"
    assert details["categories"] == ["syntax", "parameter"]
    assert "private-provider-content" not in str(caught.value)
    assert "must-not-be-reflected" not in str(caught.value)
    commands = [sql for sql, _ in cursor.commands]
    assert commands.index(batches[0]) < commands.index("IF @@TRANCOUNT>0 ROLLBACK TRANSACTION")
    assert batches[1] not in commands
    assert "COMMIT TRANSACTION" not in commands
    assert not any(sql.startswith("INSERT INTO dbo.itops_deployment_migrations") for sql in commands)
    assert "sp_releaseapplock" in commands[-1]


@pytest.mark.parametrize("fingerprint,allowed", [
    ("x" * 5000, True), ("x" * 9000, False),
    ("\U0001f600" * 2500, True), ("\U0001f600" * 4500, False),
], ids=["ascii-within", "ascii-over", "surrogate-within", "surrogate-over"])
def test_runtime_keeps_the_same_utf16_metadata_bound(tmp_path, fingerprint, allowed):
    candidate = {
        "incident_id": "incident-journal", "incident_fingerprint": fingerprint,
        "source": {"producer_key": "b" * 64, "run_id": "run-test", "domain": "energy",
                   "surfaces": ["upstream"]},
        "IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False,
    }
    value = fixture(tmp_path, candidate=candidate)
    if allowed:
        value.sink("stage_started", identity())
        metadata = events(value)[0]["metadata"]
        encoded = json.dumps(metadata, separators=(",", ":"), ensure_ascii=False).encode("utf-16-le")
        assert 8000 < len(encoded) <= 16000
    else:
        with pytest.raises(ContractError, match="metadata exceeds bound"):
            value.sink("stage_started", identity())
        assert events(value) == []
