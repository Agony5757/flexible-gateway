from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from collections.abc import AsyncGenerator

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from flexgate.config import GatewayConfig, load_config
from flexgate.configui import configui_routes
from flexgate.fallback import error_json, fallback
from flexgate.images import images_edits, images_generate
from flexgate.proxy import handle_pool_request, handle_request
from flexgate.responses import (
    TranslationError,
    responses_request_to_anthropic,
    translate_response,
)
from flexgate.router import NoRouteMatchError, resolve, resolve_pool_targets
from flexgate.scheduler import QuotaScheduler
from flexgate.upstream_proxy import close_upstream_proxy_clients

logger = logging.getLogger("flexgate")


def _error_json(error_type: str, message: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"type": "error", "error": {"type": error_type, "message": message}},
        status_code=status,
    )


async def messages(request: Request) -> JSONResponse:
    t0 = time.monotonic()
    config: GatewayConfig = request.app.state.config
    client: httpx.AsyncClient = request.app.state.client

    body_bytes = await request.body()
    try:
        body_json = json.loads(body_bytes)
    except json.JSONDecodeError:
        return _error_json("invalid_request_error", "Invalid JSON in request body", 400)

    model_name = body_json.get("model", "")

    try:
        provider, model_override, schedule_name, route = resolve(config, model_name)
    except NoRouteMatchError as exc:
        return _error_json("not_found_error", str(exc), 503)

    incoming_headers = dict(request.headers)
    scheduler: QuotaScheduler | None = getattr(request.app.state, "scheduler", None)
    if route.is_pool:
        targets = resolve_pool_targets(config, route)
        pool_label = f"pool({','.join(f'{p.name}/{m}' for p, m, _ in targets)})"
        logger.info("[%s] %s -> %s", schedule_name, model_name, pool_label)
        assert scheduler is not None
        resp = await handle_pool_request(
            client, body_json, incoming_headers, targets, route, scheduler, request=request,
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "[%s] %s -> %s | %s | %dms",
            schedule_name, model_name, pool_label, resp.status_code, elapsed_ms,
        )
        return resp

    display_model = model_override or model_name
    logger.info("[%s] %s -> %s (%s)", schedule_name, model_name, provider.name, display_model)

    resp = await handle_request(
        client, body_bytes, body_json, incoming_headers, provider, model_override, route,
        scheduler=scheduler, request=request,
    )

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        "[%s] %s -> %s (%s) | %s | %dms",
        schedule_name, model_name, provider.name, display_model, resp.status_code, elapsed_ms,
    )
    return resp


async def responses(request: Request) -> JSONResponse:
    """OpenAI Responses API endpoint (POST /v1/responses) — the wire Codex
    CLI speaks. The body's ``model`` field drives the same regex routing as
    /v1/messages. Providers declaring ``wire: responses`` are pure
    passthrough; every other (Anthropic-wire) provider is served through
    ``flexgate.responses``, which translates request and answer (JSON and
    SSE) between the Responses and Messages protocols."""
    t0 = time.monotonic()
    config: GatewayConfig = request.app.state.config
    client: httpx.AsyncClient = request.app.state.client

    body_bytes = await request.body()
    try:
        body_json = json.loads(body_bytes)
    except json.JSONDecodeError:
        return error_json("Invalid JSON in request body", 400, "invalid_request_error", "invalid_json")

    model_name = body_json.get("model", "")

    try:
        provider, model_override, schedule_name, route = resolve(config, model_name)
    except NoRouteMatchError as exc:
        return error_json(str(exc), 503, "not_found_error", "route_not_found")

    display_model = model_override or model_name
    native = provider.wire == "responses"
    wire_label = "responses" if native else "responses->anthropic"
    logger.info(
        "[%s] %s -> %s (%s) [%s]",
        schedule_name, model_name, provider.name, display_model, wire_label,
    )

    incoming_headers = dict(request.headers)
    scheduler: QuotaScheduler | None = getattr(request.app.state, "scheduler", None)
    if route.is_pool:
        targets = resolve_pool_targets(config, route)
        pool_label = f"pool({','.join(f'{p.name}/{m}' for p, m, _ in targets)})"
        logger.info("[%s] %s -> %s [responses->pool]", schedule_name, model_name, pool_label)
        try:
            anthropic_body, ctx = responses_request_to_anthropic(
                body_json, model=model_name or display_model, forward_effort=True,
            )
        except TranslationError as exc:
            return error_json(str(exc), 400, "invalid_request_error", "invalid_request")
        assert scheduler is not None
        upstream = await handle_pool_request(
            client, anthropic_body, incoming_headers, targets, route, scheduler, request=request,
        )
        resp = translate_response(upstream, ctx)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "[%s] %s -> %s [responses->pool] | %s | %dms",
            schedule_name, model_name, pool_label, resp.status_code, elapsed_ms,
        )
        return resp

    if native:
        resp = await handle_request(
            client, body_bytes, body_json, incoming_headers, provider, model_override, route,
            scheduler=scheduler, request=request,
        )
    else:
        try:
            anthropic_body, ctx = responses_request_to_anthropic(body_json, model=display_model)
        except TranslationError as exc:
            return error_json(str(exc), 400, "invalid_request_error", "invalid_request")
        upstream = await handle_request(
            client, b"", anthropic_body, incoming_headers, provider, model_override, route,
            scheduler=scheduler, request=request,
        )
        resp = translate_response(upstream, ctx)

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        "[%s] %s -> %s (%s) [%s] | %s | %dms",
        schedule_name, model_name, provider.name, display_model, wire_label,
        resp.status_code, elapsed_ms,
    )
    return resp


def _load_new_config(config_path: str) -> GatewayConfig | None:
    try:
        return load_config(config_path)
    except Exception as e:
        logger.error("Failed to reload config: %s", e)
        return None


# The gateway watches its config file so edits take effect within seconds no
# matter how the file was changed (flexgate config, an editor, sync). The
# CLI-side SIGUSR1 reload depends on the editing process reaching the systemd
# user bus, which is not always available (SSH sessions, agent shells).
CONFIG_WATCH_INTERVAL = 2.0


async def _watch_config(app, config_path: str | None) -> None:
    last_mtime: float | None = None
    if config_path:
        try:
            last_mtime = os.path.getmtime(config_path)
        except OSError:
            pass
    while True:
        await asyncio.sleep(CONFIG_WATCH_INTERVAL)
        try:
            if not config_path:
                continue
            try:
                mtime = os.path.getmtime(config_path)
            except OSError:
                continue
            if last_mtime is None:
                last_mtime = mtime
                continue
            if mtime == last_mtime:
                continue
            new_config = _load_new_config(config_path)
            if new_config is not None:
                app.state.config = new_config
                logger.info("Config auto-reloaded (file changed)")
            # Advance the marker even on failure so a broken file logs once,
            # not every poll; the corrected save rewrites the file (new mtime)
            # and reloads again.
            last_mtime = mtime
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Config watcher error")


def create_app(config: GatewayConfig, config_path: str | None = None) -> Starlette:
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10, read=3600, write=10, pool=10),
    )
    scheduler = QuotaScheduler()

    routes = [
        Route("/v1/messages", messages, methods=["POST"]),
        Route("/v1/responses", responses, methods=["POST"]),
        Route("/v1/images/generations", images_generate, methods=["POST"]),
        Route("/v1/images/edits", images_edits, methods=["POST"]),
        *configui_routes(config_path),
        # Catch-all last: structured, reasoned errors for anything unsupported.
        Route(
            "/{path:path}",
            fallback,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        ),
    ]

    async def lifespan(app: Starlette) -> AsyncGenerator[None, None]:
        app.state.config = config
        app.state.client = client
        app.state.scheduler = scheduler
        watcher = asyncio.create_task(_watch_config(app, config_path))

        def _handle_sigusr1(signum, frame):
            new_config = _load_new_config(config_path)
            if new_config is not None:
                app.state.config = new_config
                logger.info("Config reloaded via SIGUSR1")

        # SIGUSR1 does not exist on Windows; the config file watcher handles
        # reloads there instead.
        if hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, _handle_sigusr1)
        try:
            yield
        finally:
            watcher.cancel()
        await close_upstream_proxy_clients()
        await client.aclose()

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.scheduler = scheduler
    return app
