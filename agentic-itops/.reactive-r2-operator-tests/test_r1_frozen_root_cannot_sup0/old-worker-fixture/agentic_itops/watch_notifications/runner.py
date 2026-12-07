"""Bounded admission and dispatch with authority reloaded before each submission."""
from .config import WatchNotificationsConfig, require


class WatchNotificationsRunner:
    def __init__(self, config, store, adapter, *, configuration=None, build_guard=None):
        self.config, self.store, self.adapter = config, store, adapter
        self.configuration = configuration or (lambda: config)
        self.build_guard = build_guard or (lambda _: None)

    def current(self):
        config = self.configuration()
        require(isinstance(config, WatchNotificationsConfig) and config.watch_id == self.config.watch_id,
                "runtime_scope_changed")
        if config.enabled:
            self.build_guard(config)
        return config

    def tick(self):
        config = self.current()
        if not config.enabled:
            return {"watch_id": config.watch_id, "status": "disabled", "admitted": 0, "attempted": 0}
        require(self.store is not None, "store_unavailable")
        status = self.store.status(config)["status"]
        if status != "ready":
            return {"watch_id": config.watch_id, "status": status, "admitted": 0, "attempted": 0}
        decisions = self.store.sweep(config)
        result = {"watch_id": config.watch_id, "status": "sender_disabled" if not config.sender_enabled else "checked",
                  "admitted": sum(item["decision"] == "admitted" for item in decisions), "attempted": 0}
        for _ in range(config.max_per_tick):
            config = self.current()
            if not config.enabled or not config.sender_enabled:
                break
            claim = self.store.claim(config)
            if claim is None:
                break
            config = self.current()
            document = self.store.start_submission(config, claim)
            if document is None:
                continue
            # A crash from this point is uncertain. Neither exception nor lease expiry
            # schedules a resend; only a durable, correlated non-delivery receipt can.
            response = self.adapter.submit(
                config, document,
                before_post=lambda: self.store.check_submission(self.current(), claim))
            self.store.finish(config, claim, response)
            result["attempted"] += 1
        return result
