"""Package this directory plus agentic_itops, agents, tools and runtime artifacts."""
from functools import lru_cache
import os
from threading import Lock

import azure.functions as func
from jsonschema import ValidationError

from agentic_itops.consumer.contracts import ContractError, canonical
from agentic_itops.consumer.storage_contract import IntegrityConflict, LostLease
from agentic_itops.review.contracts import ReviewError
from agentic_itops.service_auth import request_document
from agentic_itops.service_runtime import (
    create_worker_service, create_worker_budget_diagnostics, create_worker_dependency_readiness,
    create_worker_model_free_service, MODEL_FREE_WORK_KINDS, PAID_WORK_KINDS,
)
from agentic_itops.service_preflight import create_worker_access_preflight
from agentic_itops.access_probe import AccessProofError
from agentic_itops.consumer.logs import IncompleteQuery, WindowTooLarge
from agentic_itops.service_log_bridge import create_worker_log_bridge
from agentic_itops.service_watch import create_worker_watch, flag
from agentic_itops.service_watch_analysis import create_worker_analysis
from agentic_itops.service_watch_agent import create_worker_watch_agent
from agentic_itops.service_watch_recipes import create_worker_watch_recipes
from agentic_itops.service_watch_outputs import create_worker_watch_outputs
from agentic_itops.service_watch_notifications import create_worker_watch_notifications
from agentic_itops.service_watch_reactive import create_worker_watch_reactive
from agentic_itops.watch_scopes import PUMP, enabled_watch, query_watch_id, require_compressor_admission

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)
_watch_schedule_lock = Lock()
_previous_watch = {}


def next_watch(stage):
    with _watch_schedule_lock:
        selected = enabled_watch(os.environ, stage, previous=_previous_watch.get(stage))
        _previous_watch[stage] = selected
        return selected


@lru_cache(maxsize=1)
def service():
    return create_worker_service()


@lru_cache(maxsize=1)
def projection_service():
    return create_worker_model_free_service()


@lru_cache(maxsize=1)
def preflight_service():
    return create_worker_access_preflight()


@lru_cache(maxsize=1)
def budget_diagnostics():
    return create_worker_budget_diagnostics()


@lru_cache(maxsize=1)
def dependency_readiness():
    return create_worker_dependency_readiness()


@lru_cache(maxsize=1)
def log_bridge():
    return create_worker_log_bridge()


@lru_cache(maxsize=1)
def watch_service():
    return create_worker_watch()


@lru_cache(maxsize=2)
def analysis_service(watch_id=PUMP):
    return create_worker_analysis(watch_id=watch_id)


@lru_cache(maxsize=2)
def watch_agent_service(watch_id=PUMP):
    return create_worker_watch_agent(watch_id=watch_id)


@lru_cache(maxsize=1)
def watch_recipe_service():
    return create_worker_watch_recipes()


@lru_cache(maxsize=2)
def watch_output_service(watch_id=PUMP):
    return create_worker_watch_outputs(watch_id=watch_id)


@lru_cache(maxsize=2)
def watch_notification_service(watch_id=PUMP):
    return create_worker_watch_notifications(watch_id=watch_id)


@lru_cache(maxsize=2)
def watch_reactive_service(watch_id=PUMP):
    return create_worker_watch_reactive(watch_id=watch_id)


@app.timer_trigger(schedule="35 * * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def watch_investigate_reactive(timer: func.TimerRequest):
    if flag(os.environ, "ITOPS_WATCH_REACTIVE_ENABLED"):
        selected = next_watch("reactive")
        if selected is not None:
            watch_reactive_service(selected).tick()


@app.route(route="watch/reactive/{operation}", methods=["POST"])
def watch_reactive(req: func.HttpRequest):
    return response(lambda: watch_reactive_service(query_watch_id(req.params, url=req.url)).invoke(
        req.headers, req.route_params["operation"], request_document(req.get_body(), maximum=4096)))


@app.timer_trigger(schedule="25 * * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def watch_deliver_notifications(timer: func.TimerRequest):
    if flag(os.environ, "ITOPS_WATCH_NOTIFICATIONS_ENABLED"):
        selected = next_watch("notifications")
        if selected is not None:
            watch_notification_service(selected).tick()


@app.route(route="watch/notifications/{operation}", methods=["POST"])
def watch_notifications(req: func.HttpRequest):
    return response(lambda: watch_notification_service(query_watch_id(req.params, url=req.url)).invoke(
        req.headers, req.route_params["operation"], request_document(req.get_body(), maximum=4096)))


@app.timer_trigger(schedule="20 * * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def watch_project_outputs(timer: func.TimerRequest):
    if flag(os.environ, "ITOPS_WATCH_OUTPUTS_ENABLED"):
        selected = next_watch("outputs")
        if selected is not None:
            watch_output_service(selected).tick()


@app.route(route="watch/outputs/{operation}", methods=["POST"])
def watch_outputs(req: func.HttpRequest):
    return response(lambda: watch_output_service(query_watch_id(req.params, url=req.url)).invoke(
        req.headers, req.route_params["operation"], request_document(req.get_body(), maximum=4096)))


@app.timer_trigger(schedule="15 * * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def watch_recipe_evaluate(timer: func.TimerRequest):
    if flag(os.environ, "ITOPS_WATCH_RECIPE_ENABLED"):
        watch_recipe_service().tick()


@app.route(route="watch/recipes/{operation}", methods=["POST"])
def watch_recipes(req: func.HttpRequest):
    def invoke():
        if query_watch_id(req.params, url=req.url) != PUMP:
            raise KeyError("unconfigured_watch_recipes")
        return watch_recipe_service().invoke(
            req.headers, req.route_params["operation"], request_document(req.get_body(), maximum=4096))
    return response(invoke)


@app.timer_trigger(schedule="45 * * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def watch_assess(timer: func.TimerRequest):
    selected = next_watch("agent")
    if selected is not None:
        require_compressor_admission(os.environ, selected)
        (watch_agent_service() if selected == PUMP else watch_agent_service(selected)).tick()


@app.route(route="watch/agent/{operation}", methods=["POST"])
def watch_agent(req: func.HttpRequest):
    return response(lambda: watch_agent_service(query_watch_id(req.params, url=req.url)).invoke(
        req.headers, req.route_params["operation"], request_document(req.get_body(), maximum=4096)))


@app.timer_trigger(schedule="30 * * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def watch_analyze(timer: func.TimerRequest):
    selected = next_watch("analysis")
    if selected is not None:
        (analysis_service() if selected == PUMP else analysis_service(selected)).tick()


@app.route(route="watch/analysis/{operation}", methods=["POST"])
def watch_analysis(req: func.HttpRequest):
    return response(lambda: analysis_service(query_watch_id(req.params, url=req.url)).invoke(
        req.headers, req.route_params["operation"], request_document(req.get_body(), maximum=4096)))


@app.timer_trigger(schedule="0 * * * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def watch_observe(timer: func.TimerRequest):
    if flag(os.environ, "ITOPS_WATCH_ENABLED"):
        watch_service().tick()


@app.route(route="watch/status", methods=["GET"])
def watch_status(req: func.HttpRequest):
    return response(lambda: watch_service().read(req.headers))


def response(operation):
    try:
        return func.HttpResponse(canonical(operation()), status_code=200, mimetype="application/json")
    except ReviewError as exc:
        return func.HttpResponse(canonical({"error": str(exc)}), status_code=exc.status, mimetype="application/json")
    except (ContractError, ValidationError, ValueError) as exc:
        return func.HttpResponse(canonical({"error": type(exc).__name__}), status_code=422, mimetype="application/json")
    except (IntegrityConflict, LostLease) as exc:
        return func.HttpResponse(canonical({"error": type(exc).__name__}), status_code=409, mimetype="application/json")
    except KeyError:
        return func.HttpResponse('{"error":"unknown_job_or_result"}', status_code=404, mimetype="application/json")
    except AccessProofError as exc:
        return func.HttpResponse(canonical({"error": "source_isolation_not_verified", "reason": str(exc)}),
                                 status_code=412, mimetype="application/json")


@app.route(route="work/{kind}", methods=["POST"])
def work(req: func.HttpRequest):
    def operation():
        kind = req.route_params["kind"]
        body = request_document(req.get_body())
        if body != {} or kind not in MODEL_FREE_WORK_KINDS | PAID_WORK_KINDS:
            raise ContractError("work calls only select a bounded preconfigured job kind")
        selected = projection_service() if kind in MODEL_FREE_WORK_KINDS else service()
        return selected.invoke(req.headers, kind, body)
    return response(operation)


@app.route(route="lifecycle/postmortem", methods=["POST"])
def postmortem(req: func.HttpRequest):
    return response(lambda: service().postmortem(req.headers, request_document(req.get_body())))


@app.route(route="jobs/{job_id}", methods=["GET"])
def job(req: func.HttpRequest):
    return response(lambda: projection_service().job(req.headers, req.route_params["job_id"]))


@app.route(route="jobs/{job_id}/advance", methods=["POST"])
def advance(req: func.HttpRequest):
    def operation():
        body = request_document(req.get_body())
        if body != {}:
            raise ContractError("exact job advancement accepts only an empty body")
        job_id = req.route_params["job_id"]
        model_free = projection_service()
        kind = model_free.advance_kind(req.headers, job_id)
        selected = model_free if kind in MODEL_FREE_WORK_KINDS else service()
        return selected.advance(req.headers, job_id, body)
    return response(operation)


@app.route(route="jobs/{job_id}/budget", methods=["GET"])
def budget(req: func.HttpRequest):
    return response(lambda: budget_diagnostics().read(req.headers, req.route_params["job_id"]))


@app.route(route="jobs/{job_id}/readiness", methods=["GET"])
def readiness(req: func.HttpRequest):
    return response(lambda: dependency_readiness().read(req.headers, req.route_params["job_id"]))


@app.route(route="results/project", methods=["POST"])
def projection(req: func.HttpRequest):
    return response(lambda: projection_service().projection(req.headers, request_document(req.get_body())))


@app.route(route="results/replacement", methods=["POST"])
def replacement(req: func.HttpRequest):
    return response(lambda: projection_service().replacement(req.headers, request_document(req.get_body())))


@app.route(route="preflight/source-access", methods=["POST"])
def source_access(req: func.HttpRequest):
    return response(lambda: preflight_service().verify(req.headers, request_document(req.get_body(), maximum=8192)))


@app.route(route="log-evidence/{operation}", methods=["POST"])
def log_evidence(req: func.HttpRequest):
    def operation():
        try:
            return log_bridge().invoke(
                req.headers, req.route_params["operation"], request_document(req.get_body(), maximum=4096))
        except WindowTooLarge as exc:
            raise ReviewError("log_query_too_large_narrow_window_or_entity", 413) from exc
        except IncompleteQuery as exc:
            raise ReviewError("log_source_incomplete_or_unavailable", 502) from exc
    return response(operation)
