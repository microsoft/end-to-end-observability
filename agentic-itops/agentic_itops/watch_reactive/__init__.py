"""Case-bound autonomous investigation; never remediation or publication."""


def create_backend(environment, *, root=None, watch_id=None):
    from .runtime import create_backend as create
    return create(environment, root=root, watch_id=watch_id)
