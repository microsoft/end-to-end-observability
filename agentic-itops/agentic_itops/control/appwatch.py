"""Read-only Story 94 provider: app-watch investigation results from the app-watch blob container.

Results are immutable per candidate, so each blob is read once and cached.
"""
from __future__ import annotations

import json
import logging

LOGGER = logging.getLogger(__name__)


class AppWatchResults:
    def __init__(self, container_client):
        self.container = container_client
        self.cache: dict[str, dict] = {}

    @classmethod
    def from_environment(cls, environment):
        endpoint, name = environment.get("ITOPS_APPWATCH_BLOB_ENDPOINT"), environment.get("ITOPS_APPWATCH_CONTAINER")
        if not endpoint or not name:
            return None
        from azure.identity import ManagedIdentityCredential
        from azure.storage.blob import ContainerClient
        return cls(ContainerClient(endpoint, name, credential=ManagedIdentityCredential(
            client_id=environment["AZURE_CLIENT_ID"])))

    def items(self) -> list[dict]:
        try:
            names = [blob.name for blob in self.container.list_blobs(name_starts_with="results/")]
            for name in names:
                if name not in self.cache:
                    self.cache[name] = json.loads(self.container.download_blob(name).readall())
        except Exception as exc:  # the pump/compressor views must still render
            LOGGER.warning("appwatch results unavailable: %s", type(exc).__name__)
        return [{"result": result, "review_state": "pending", "current": True, "eligible": False,
                 "source": "appwatch", "IsSynthetic": False, "DataClass": "real-nonprod",
                 "execution_allowed": False}
                for result in self.cache.values()]
