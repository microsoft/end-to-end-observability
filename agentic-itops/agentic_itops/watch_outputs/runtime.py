"""Lazy SQL-only output backend; no Foundry, Blob, budget, outbox sender or admission."""
from dataclasses import replace

from ..hosting import _required, verify_sql_native_runtime
from ..service_watch import flag
from ..watch_scopes import select_environment
from ..watch_analysis.runtime import WatchAnalysisBackend, load_configuration as analysis_configuration
from ..watch_analysis.store import SqlServerWatchAnalysisStore
from ..watch_agent.runtime import load_configuration as agent_configuration
from .config import WatchOutputsConfig
from .runner import WatchOutputsRunner
from .store import SqlServerWatchOutputsStore


class WatchOutputsBackend:
    def __init__(self, config, store, runner):
        self.config, self.store, self.runner = config, store, runner

    def tick(self):
        return self.runner.tick()

    def invoke(self, operation, body):
        from ..service_watch_analysis import MAX_RESPONSE_BYTES
        from ..service_watch_outputs import validate_request
        validate_request(operation, body)
        # Leave room for both build identities and the scoped service envelope.
        config = replace(self.config, max_response_bytes=min(
            self.config.max_response_bytes, MAX_RESPONSE_BYTES - 4096))
        if operation == "status":
            return self.store.status(config)
        if operation == "cases":
            return self.store.list_cases(config, body.get("run_id"),
                                         after=body.get("after"), limit=body.get("limit", 10))
        if operation == "read_case":
            return self.store.read_case(config, body["case_id"], limit=body.get("limit", 20),
                                        assessment_after=body.get("assessment_after"))
        return self.store.list_previews(config, body.get("case_id"),
                                        after=body.get("after"), limit=body.get("limit", 10))


def load_configuration(environment, *, root=None, watch_id=None):
    _, selected = select_environment(environment, watch_id, capability="agent")
    analysis = analysis_configuration(environment, root=root, watch_id=watch_id)
    agent = agent_configuration(selected, analysis)
    config = WatchOutputsConfig(analysis, enabled=flag(environment, "ITOPS_WATCH_OUTPUTS_ENABLED"),
                               agent_config=agent)
    config.scope
    return config


def create_backend(environment, *, root=None, watch_id=None):
    from ..consumer.sql_connect import managed_identity_sql_factory
    config = load_configuration(environment, root=root, watch_id=watch_id)
    verify_sql_native_runtime()
    connections = managed_identity_sql_factory(
        _required(environment, "ITOPS_SQL_SERVER"), _required(environment, "ITOPS_SQL_DATABASE"),
        _required(environment, "AZURE_CLIENT_ID"))
    store = SqlServerWatchOutputsStore(connections)
    analytical = WatchAnalysisBackend(config.analysis_config, SqlServerWatchAnalysisStore(connections), None)
    return WatchOutputsBackend(config, store, WatchOutputsRunner(config, store, analytical))
