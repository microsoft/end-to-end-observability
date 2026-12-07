"""Phase A output contracts. Hashes provide consistency, not source authentication."""
from dataclasses import asdict, dataclass
import re

from ..consumer.contracts import ContractError, canonical, digest
from ..watch_agent.binding import validate_profile_binding
from ..watch_analysis import resolve_pack, validate_watch_pack


SAFETY = {
    "IsSynthetic": True, "OperationalUse": "prohibited", "execution_allowed": False,
}
MAX_DOCUMENT_BYTES = 2_000_000
OBSERVED_STATES = ("active", "unknown", "recovery_observed", "no_current_concern")
RECOVERY_SEMANTICS = "observed_return_to_reference_not_verified_equipment_repair"


def require(condition, code):
    if not condition:
        raise ContractError("watch_output_" + code)


def is_hash(value):
    return type(value) is str and re.fullmatch("[a-f0-9]{64}", value) is not None


def bounded_document(value):
    require(type(value) is dict and len(canonical(value)) <= MAX_DOCUMENT_BYTES, "document_invalid")
    return value


def bounded_list(value):
    require(type(value) is list and len(value) <= 2000, "list_invalid")
    return value


def verify_safety(value):
    require(all(type(value.get(key)) is type(expected) and value[key] == expected
                for key, expected in SAFETY.items()), "safety_invalid")


@dataclass(frozen=True)
class OutputScope:
    watch_id: str
    source_watch_id: str
    producer_key: str
    pack_id: str
    pack_version: str
    pack_sha256: str
    agent_name: str
    agent_version: str
    profile_sha256: str
    agent_contract_sha256: str

    def __post_init__(self):
        require(all(type(value) is str and 0 < len(value) <= 256
                    for value in asdict(self).values()), "scope_invalid")
        require(all(is_hash(value) for value in (
            self.producer_key, self.pack_sha256, self.profile_sha256, self.agent_contract_sha256,
        )), "scope_hash_invalid")
        require(re.fullmatch("[1-9][0-9]{0,127}", self.agent_version), "agent_version_invalid")
        pack = self.pack()
        validate_watch_pack(watch_id=self.watch_id, source_watch_id=self.source_watch_id, pack=pack)
        validate_profile_binding(profile_name=self.agent_name, profile_sha256=self.profile_sha256,
                                 watch_id=self.watch_id, pack_sha256=self.pack_sha256)

    def pack(self):
        return resolve_pack(self.pack_id, self.pack_version, self.pack_sha256)

    def document(self):
        return asdict(self)

    @classmethod
    def from_document(cls, value):
        require(type(value) is dict and set(value) == set(cls.__dataclass_fields__), "scope_invalid")
        return cls(**value)


def case_identity(scope, run_id):
    pack = scope.pack()
    return digest(["watch-output-case-v1", scope.watch_id, scope.source_watch_id,
                   scope.producer_key, run_id, scope.pack_sha256,
                   pack.entity_id, pack.location_id, pack.profile])


def seal(document, key):
    require(key not in document, "already_sealed")
    result = {**document, key: digest(document)}
    bounded_document(result)
    return result


def verify_seal(document, key):
    bounded_document(document)
    require(is_hash(document.get(key)) and document[key] == digest(
        {name: value for name, value in document.items() if name != key}), "hash_differs")
