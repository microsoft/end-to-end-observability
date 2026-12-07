"""Protected recipe evaluation views; reads never submit, approve or execute work."""
from __future__ import annotations

import os

import httpx
from jsonschema import Draft202012Validator

from .consumer.contracts import ContractError, canonical, strict_json
from .hosting import _required
from .service_auth import ServiceAuthenticator
from .service_watch import flag
from .service_watch_analysis import (
    HASH, RemoteWatchAnalysis, WorkerAnalysisService, _schema, register_analysis_routes,
)

VERSION = "watch-recipe-views-v1"
REQUEST_SCHEMAS = {
    "status": _schema({}),
    "plans": _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 20}}),
    "plan": _schema({"plan_id": HASH}, ("plan_id",)),
    "job": _schema({"job_id": HASH}, ("job_id",)),
    "comparison": _schema({"plan_id": HASH}, ("plan_id",)),
}
VALIDATORS = {name: Draft202012Validator(schema) for name, schema in REQUEST_SCHEMAS.items()}


def validate_request(operation, body):
    if (operation not in VALIDATORS or type(body) is not dict
            or len(canonical(body)) > 4096 or not VALIDATORS[operation].is_valid(body)):
        raise ContractError("invalid_watch_recipe_request")
    return body


class WorkerWatchRecipeService(WorkerAnalysisService):
    version = VERSION
    version_field = "recipe_service_version"
    validate = staticmethod(validate_request)
    error_prefix = "watch_recipe"


class RemoteWatchRecipe(RemoteWatchAnalysis):
    version = VERSION
    version_field = "recipe_service_version"
    validate = staticmethod(validate_request)
    worker_path = "/api/watch/recipes/"
    error_prefix = "watch_recipe"


def configure_review_watch_recipes(app, environment):
    if not flag(environment, "ITOPS_WATCH_RECIPE_UI_ENABLED"):
        return
    if not app.config.get("WATCH_UI_ENABLED"):
        raise ContractError("recipe view requires the authorized watch page")
    from .service_runtime import _identity

    remote = RemoteWatchRecipe(
        _required(environment, "ITOPS_WORKER_ORIGIN"),
        _required(environment, "ITOPS_WORKER_TOKEN_SCOPE"),
        _identity(environment, read_timeout=30),
        httpx.Client(transport=httpx.HTTPTransport(retries=0)),
    )
    register_analysis_routes(
        app, remote, strict_json(_required(environment, "ITOPS_WATCH_VIEWERS_JSON")),
        validate=validate_request, prefix="/api/watch/recipes",
        endpoint_prefix="watch_recipe", ui_flag="WATCH_RECIPE_UI_ENABLED",
    )


def create_worker_watch_recipes(environment=None, *, root=None, watch_id=None):
    from .watch_recipes.runtime import create_backend

    environment = os.environ if environment is None else environment
    from .watch_scopes import select_environment
    select_environment(environment, watch_id, capability="recipe")
    auth = ServiceAuthenticator(
        _required(environment, "ENTRA_TENANT_ID"), _required(environment, "ENTRA_AUDIENCE"),
        strict_json(_required(environment, "ITOPS_SERVICE_CALLERS_JSON")),
    )
    return WorkerWatchRecipeService(auth, create_backend(environment, root=root))
