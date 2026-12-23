from __future__ import annotations

import copy
import json
import logging

import httpx
from starlette.responses import JSONResponse, StreamingResponse

from flexgate.config import ProviderConfig, RouteConfig, SchedulingConfig
from flexgate.upstream_proxy import get_upstream_client
from flexgate.scheduler import (
    PoolCandidate,
    QuotaScheduler,
    StreamUsageSniffer,
    UsageObservation,
    extract_json_usage,
)

logger = logging.getLogger("flexgate.proxy")

MULTIMODAL_MODELS = {
    "MiniMax-M3",
    "MiniMax-M3.1-Flash",
    "MiniMax-M4",
    "k3.1-pro",
    "k3.1-pro-highspeed",
    "k3",
    "k3-256k",
    "kimi-for-coding",
    "deepseek-flash",
    "glm-5.4",
    "glm-5.3-flash",
    "glm-4.6v",
}
# Upstreams differ in how they spell the same model (MiniMax lists DeepSeek as
# "DeepSeek-Flash", the official API answers to "deepseek-flash"), so every
# capability lookup goes through this casefolded view.
MULTIMODAL_MODELS_CASEFOLDED = frozenset(m.casefold() for m in MULTIMODAL_MODELS)
_IMAGE_NOT_SUPPORTED_NOTE = "[flexgate] image message is not handled because multimodal is not supported by the current model"

EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_EFFORT_RANK: dict[str, int] = {lvl: i for i, lvl in enumerate(EFFORT_LEVELS)}

# Actual thinking effort tiers supported by each upstream model (casefolded).
# Requests carrying any of the 5 standard levels (low/medium/high/xhigh/max)
# are mapped to the nearest supported tier (ties round upward so users don't
# get unexpectedly downgraded).
MODEL_SUPPORTED_EFFORTS: dict[str, tuple[str, ...]] = {
    "k3.1-pro": ("low", "high", "max"),
    "k3.1-pro-highspeed": ("low", "high", "max"),
    "k3": ("low", "high", "max"),
    "k3-256k": ("low", "high", "max"),
    "kimi-for-coding": ("low", "high", "max"),
    "glm-5.4": ("low", "high", "max"),
    "glm-5.3": ("low", "high", "max"),
    "glm-5.3-flash": ("low", "high", "max"),
    "deepseek-flash": ("low", "high", "max"),
    "minimax-m4": ("low", "medium", "high", "xhigh", "max"),
    "minimax-m3.1-flash": ("low", "medium", "high", "xhigh", "max"),
}


def map_effort_for_model(model: str, effort: str) -> str:
    """Map a 5-level thinking effort onto the tiers supported by ``model``."""
    norm = effort.strip().lower()
    if norm == "minimal":
        norm = "low"
    supported = MODEL_SUPPORTED_EFFORTS.get(model.casefold())
    if not supported or norm in supported:
        return norm
    rank = _EFFORT_RANK.get(norm)
    if rank is None:
        return effort
    # Choose nearest supported tier; on a tie (e.g. medium between low & high,
    # xhigh between high & max), pick the higher tier.
    return min(supported, key=lambda s: (abs(_EFFORT_RANK[s] - rank), -_EFFORT_RANK[s]))


def _normalize_effort_for_model(body_json: dict, model: str, wire: str = "anthropic") -> None:
    """Rewrite effort in-place to match what ``model`` actually supports."""
    if wire == "responses":
        reasoning = body_json.get("reasoning")
        if isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str):
            orig = reasoning["effort"]
            mapped = map_effort_for_model(model, orig)
            if mapped != orig:
                reasoning["effort"] = mapped
                logger.info("Mapped reasoning.effort %s -> %s for model %s", orig, mapped, model)
        return

    output_cfg = body_json.get("output_config")
    if isinstance(output_cfg, dict) and isinstance(output_cfg.get("effort"), str):
        orig = output_cfg["effort"]
        mapped = map_effort_for_model(model, orig)
        if mapped != orig:
            output_cfg["effort"] = mapped
            logger.info("Mapped output_config.effort %s -> %s for model %s", orig, mapped, model)

# Upstream statuses that mean "this key can't serve the request right now"
# (dead key, quota/balance exhausted, rate limited, overloaded) — retry the
# same request with the provider's next fallback key, if any.
FALLBACK_STATUSES = {401, 402, 403, 429, 500, 502, 503, 529}

# Claude Code encodes "use the 1M context window" as a ``[1m]`` suffix on
# the model name, strips it before sending, and adds this beta header.  Apply
# the same convention when a route's ``model`` override carries the suffix
# (the web UI offers ``<model>[1M]`` variants from "Fetch models"): upstream
# providers that reject the literal suffix (MiniMax, Xiaomi) then work too.
CONTEXT_1M_BETA = "context-1m-2025-08-07"


def _strip_1m_suffix(model: str) -> tuple[str, bool]:
    if isinstance(model, str) and model.lower().endswith("[1m]"):
        return model[:-4], True
    return model, False


def _with_1m_beta(incoming_headers: dict[str, str]) -> dict[str, str]:
    headers = dict(incoming_headers)
    parts = [p.strip() for p in (headers.get("anthropic-beta") or "").split(",") if p.strip()]
    if CONTEXT_1M_BETA not in parts:
        parts.append(CONTEXT_1M_BETA)
    headers["anthropic-beta"] = ",".join(parts)
    return headers


def _mask_key(key: str) -> str:
    if len(key) <= 8:
        return "***"
    return key[:4] + "***" + key[-4:]


def _model_supports_multimodal(model: str) -> bool:
    return model.casefold() in MULTIMODAL_MODELS_CASEFOLDED


def _has_image_content(body_json: dict) -> bool:
    for msg in body_json.get("messages", []):
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") in ("image", "image_url"):
                    return True
    return False


def _strip_images_from_request(body_json: dict) -> None:
    for msg in body_json.get("messages", []):
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        remaining = [b for b in content if not (isinstance(b, dict) and b.get("type") in ("image", "image_url"))]
        if not remaining:
            remaining = [{"type": "text", "text": _IMAGE_NOT_SUPPORTED_NOTE}]
        else:
            remaining.append({"type": "text", "text": _IMAGE_NOT_SUPPORTED_NOTE})
        msg["content"] = remaining


def _add_note_to_response(data: dict) -> None:
    for block in data.get("content", []):
        if isinstance(block, dict) and block.get("type") == "text":
            block["text"] += "\n" + _IMAGE_NOT_SUPPORTED_NOTE
            return
    data.setdefault("content", []).append({"type": "text", "text": _IMAGE_NOT_SUPPORTED_NOTE})


def _error_json(error_type: str, message: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"type": "error", "error": {"type": error_type, "message": message}},
        status_code=status,
    )


def _build_upstream_headers(
    incoming_headers: dict[str, str], api_key: str, wire: str = "anthropic"
) -> dict[str, str]:
    if wire == "responses":
        return {
            "content-type": "application/json",
            "authorization": f"Bearer {api_key}",
        }
    return {
        "content-type": "application/json",
        "x-api-key": api_key,
        "anthropic-version": incoming_headers.get("anthropic-version", "2023-06-01"),
        "anthropic-beta": incoming_headers.get("anthropic-beta", ""),
    }


async def handle_request(
    client: httpx.AsyncClient,
    body: bytes,
    body_json: dict,
    incoming_headers: dict[str, str],
    provider: ProviderConfig,
    model_override: str | None,
    route: RouteConfig,
    scheduler: QuotaScheduler | None = None,
    request=None,
) -> JSONResponse | StreamingResponse:
    if model_override:
        body_json["model"] = model_override

    model = body_json.get("model", "")
    if provider.wire == "anthropic":
        model, wants_1m = _strip_1m_suffix(model)
        if wants_1m:
            body_json["model"] = model
            incoming_headers = _with_1m_beta(incoming_headers)
            logger.info("Model %s uses the 1M context suffix: sending %s + beta %s",
                        model_override or model, model, CONTEXT_1M_BETA)
    _normalize_effort_for_model(body_json, model, provider.wire)
    if provider.wire == "responses":
        # Responses wire: passthrough of the OpenAI Responses body; image
        # items (input_image) are left as-is — an honest upstream 4xx beats
        # silent degradation until per-wire multimodal handling is needed.
        url = f"{provider.base_url}/responses"
        strip_images = False
    else:
        url = f"{provider.base_url}/v1/messages"
        strip_images = not _model_supports_multimodal(model) and _has_image_content(body_json)
        if strip_images:
            _strip_images_from_request(body_json)
            logger.info("Stripped image content for non-multimodal model: %s", model)

    body = json.dumps(body_json, ensure_ascii=False).encode()
    is_stream = body_json.get("stream", False)

    keys = provider.api_keys
    n = len(keys)
    client = await get_upstream_client(client, provider)
    use_scheduler = (
        scheduler is not None
        and provider.scheduling is not None
        and provider.scheduling.enabled
    )

    if use_scheduler:
        assert scheduler is not None
        await scheduler.ensure_quotas(client, provider)
        plan = scheduler.plan_candidates(provider, body_json, route)
        if not plan.candidate_indices:
            pairs = [(provider, k) for k in keys]
            if scheduler.should_recheck_exhausted(pairs):
                await scheduler.ensure_quotas(client, provider, force_sync=True)
                plan = scheduler.plan_candidates(provider, body_json, route)
        if not plan.candidate_indices:
            msg = scheduler.exhaustion_message(f"Provider '{provider.name}'", [(provider, k) for k in keys])
            logger.warning("%s — failing fast with HTTP 429", msg)
            return _error_json("rate_limit_error", msg, 429)
        candidate_indices = plan.candidate_indices
        logger.info(
            "Provider %s: dispatch plan %s -> order %s",
            provider.name,
            plan.reason,
            [f"#{i + 1}" + (f"[{keys[i].note}]" if keys[i].note else "") for i in candidate_indices],
        )
        pacing_budget: float | None = provider.scheduling.max_delay_seconds if provider.scheduling else None
    else:
        plan = None
        start = route.key_index % n
        candidate_indices = [(start + step) % n for step in range(n)]
        pacing_budget = None

    last_error: JSONResponse | None = None
    for step, index in enumerate(candidate_indices):
        entry = keys[index]
        if step > 0:
            logger.warning(
                "Provider %s: falling back to key #%d (%s%s)",
                provider.name, index + 1, _mask_key(entry.key),
                f" [{entry.note}]" if entry.note else "",
            )

        if use_scheduler and scheduler is not None:
            slept, disconnected = await scheduler.acquire_pacing_slot(
                provider, entry, index, request=request, max_budget=pacing_budget,
            )
            if pacing_budget is not None:
                pacing_budget = max(0.0, pacing_budget - slept)
            if disconnected:
                logger.info("Client disconnected while pacing %s key #%d", provider.name, index + 1)
                return _error_json("api_error", "Client disconnected while waiting for pacing slot", 499)
            assert plan is not None
            scheduler.mark_inflight_start(provider, entry, is_new_prefix=(plan.is_new_prefix and step == 0))

        headers = _build_upstream_headers(incoming_headers, entry.key, provider.wire)
        if is_stream:
            def _make_stream_done(idx: int, ent):
                def _on_done(obs: UsageObservation) -> None:
                    if use_scheduler and scheduler is not None and plan is not None:
                        scheduler.mark_inflight_end(provider, ent)
                        scheduler.record_success(provider, plan, idx, obs)
                return _on_done

            resp, retryable = await _stream_proxy(
                client,
                url,
                headers,
                body,
                provider.name,
                on_stream_done=_make_stream_done(index, entry) if use_scheduler else None,
            )
            if not retryable:
                if not isinstance(resp, StreamingResponse) and use_scheduler and scheduler is not None:
                    scheduler.mark_inflight_end(provider, entry)
                logger.info(
                    "Provider %s: served by key #%d (%s%s)",
                    provider.name, index + 1, _mask_key(entry.key),
                    f" [{entry.note}]" if entry.note else "",
                )
                return resp
            if use_scheduler and scheduler is not None:
                scheduler.mark_inflight_end(provider, entry)
                scheduler.record_failure(client, provider, entry, index, resp.status_code)
        else:
            try:
                resp, retryable, usage_obs = await _regular_proxy(
                    client, url, headers, body, provider.name, strip_images,
                )
            finally:
                if use_scheduler and scheduler is not None:
                    scheduler.mark_inflight_end(provider, entry)
            if not retryable:
                if use_scheduler and scheduler is not None and plan is not None and resp.status_code == 200:
                    scheduler.record_success(provider, plan, index, usage_obs)
                logger.info(
                    "Provider %s: served by key #%d (%s%s)",
                    provider.name, index + 1, _mask_key(entry.key),
                    f" [{entry.note}]" if entry.note else "",
                )
                return resp
            if use_scheduler and scheduler is not None:
                scheduler.record_failure(client, provider, entry, index, resp.status_code)

        last_error = resp if isinstance(resp, JSONResponse) else last_error
        if not use_scheduler:
            route.key_index = (index + 1) % n
            if step < len(candidate_indices) - 1:
                logger.warning(
                    "Provider %s key #%d (%s%s) failed; switching active key to #%d",
                    provider.name, index + 1, _mask_key(entry.key),
                    f" [{entry.note}]" if entry.note else "",
                    (index + 1) % n + 1,
                )

    logger.error("Provider %s: all %d key(s) failed", provider.name, n)
    assert last_error is not None
    return last_error


async def handle_pool_request(
    client: httpx.AsyncClient,
    body_json: dict,
    incoming_headers: dict[str, str],
    targets: list[tuple[ProviderConfig, str, float]],
    route: RouteConfig,
    scheduler: QuotaScheduler,
    request=None,
) -> JSONResponse | StreamingResponse:
    """Proxy a request across a multi-target virtual model pool (e.g. ``pro-model``).

    All ``(provider, model, key)`` entries across ``targets`` are ranked under
    one unified quota-aware scheduler with prefix stickiness (same target ->
    same model other keys -> cross-model fallback) and 5h GCRA pacing.
    """
    sched_cfg = route.scheduling or SchedulingConfig(enabled=True)
    scope = f"pool:{route.pattern.pattern}"
    await scheduler.ensure_pool_quotas(client, targets, sched_cfg)

    has_images = _has_image_content(body_json)
    plan = scheduler.plan_pool_candidates(
        scope,
        targets,
        body_json,
        sched_cfg,
        wire="anthropic",
        prefer_multimodal_models=MULTIMODAL_MODELS_CASEFOLDED if has_images else None,
    )
    if not plan.candidates:
        all_pairs = [(p, k) for p, _, _ in targets for k in p.api_keys]
        if scheduler.should_recheck_exhausted(all_pairs):
            await scheduler.ensure_pool_quotas(client, targets, sched_cfg, force_sync=True)
            plan = scheduler.plan_pool_candidates(
                scope,
                targets,
                body_json,
                sched_cfg,
                wire="anthropic",
                prefer_multimodal_models=MULTIMODAL_MODELS_CASEFOLDED if has_images else None,
            )
    if not plan.candidates:
        all_pairs = [(p, k) for p, _, _ in targets for k in p.api_keys]
        msg = scheduler.exhaustion_message(f"Pool '{route.pattern.pattern}'", all_pairs)
        logger.warning("%s — failing fast with HTTP 429", msg)
        return _error_json("rate_limit_error", msg, 429)

    logger.info(
        "Pool %s: dispatch plan %s -> order %s",
        route.pattern.pattern,
        plan.reason,
        [c.label for c in plan.candidates[:6]] + (["..."] if len(plan.candidates) > 6 else []),
    )

    is_stream = body_json.get("stream", False)
    last_error: JSONResponse | None = None
    pacing_budget = sched_cfg.max_delay_seconds

    for step, cand in enumerate(plan.candidates):
        provider = cand.provider
        entry = cand.entry
        upstream_client = await get_upstream_client(client, provider)
        if step > 0:
            logger.warning(
                "Pool %s: falling back to %s (%s)",
                route.pattern.pattern, cand.label, _mask_key(entry.key),
            )

        slept, disconnected = await scheduler.acquire_pacing_slot(
            provider, entry, cand.key_index, request=request, sched_cfg=sched_cfg, max_budget=pacing_budget,
        )
        pacing_budget = max(0.0, pacing_budget - slept)
        if disconnected:
            logger.info("Client disconnected while pacing pool target %s", cand.label)
            return _error_json("api_error", "Client disconnected while waiting for pacing slot", 499)

        scheduler.mark_inflight_start(provider, entry, is_new_prefix=(plan.is_new_prefix and step == 0))

        # Per-candidate body copy so model rewrite, effort mapping, and image
        # stripping don't leak across fallbacks.
        cand_body_json = copy.deepcopy(body_json)
        effective_model = cand.model
        cand_headers = incoming_headers
        if provider.wire == "anthropic":
            effective_model, wants_1m = _strip_1m_suffix(cand.model)
            if wants_1m:
                cand_headers = _with_1m_beta(incoming_headers)
        cand_body_json["model"] = effective_model
        _normalize_effort_for_model(cand_body_json, effective_model, provider.wire)
        if provider.wire == "responses":
            url = f"{provider.base_url}/responses"
            strip_images = False
        else:
            url = f"{provider.base_url}/v1/messages"
            strip_images = has_images and not _model_supports_multimodal(effective_model)
            if strip_images:
                _strip_images_from_request(cand_body_json)
                logger.info("Pool %s: stripped image content for non-multimodal target %s", route.pattern.pattern, effective_model)

        payload = json.dumps(cand_body_json, ensure_ascii=False).encode()
        headers = _build_upstream_headers(cand_headers, entry.key, provider.wire)

        if is_stream:
            def _make_done(c: PoolCandidate):
                def _on_done(obs: UsageObservation) -> None:
                    scheduler.mark_inflight_end(c.provider, c.entry)
                    scheduler.record_pool_success(sched_cfg, plan, c, obs)
                return _on_done

            resp, retryable = await _stream_proxy(
                upstream_client, url, headers, payload, provider.name, on_stream_done=_make_done(cand),
            )
            if not retryable:
                if not isinstance(resp, StreamingResponse):
                    scheduler.mark_inflight_end(provider, entry)
                logger.info(
                    "Pool %s: served by %s (%s)",
                    route.pattern.pattern, cand.label, _mask_key(entry.key),
                )
                return resp
            scheduler.mark_inflight_end(provider, entry)
            scheduler.record_failure(client, provider, entry, cand.key_index, resp.status_code, sched_cfg=sched_cfg)
        else:
            try:
                resp, retryable, usage_obs = await _regular_proxy(
                    upstream_client, url, headers, payload, provider.name, strip_images,
                )
            finally:
                scheduler.mark_inflight_end(provider, entry)
            if not retryable:
                if resp.status_code == 200:
                    scheduler.record_pool_success(sched_cfg, plan, cand, usage_obs)
                logger.info(
                    "Pool %s: served by %s (%s)",
                    route.pattern.pattern, cand.label, _mask_key(entry.key),
                )
                return resp
            scheduler.record_failure(client, provider, entry, cand.key_index, resp.status_code, sched_cfg=sched_cfg)

        last_error = resp if isinstance(resp, JSONResponse) else last_error

    logger.error("Pool %s: all %d candidate(s) failed", route.pattern.pattern, len(plan.candidates))
    assert last_error is not None
    return last_error


async def _regular_proxy(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    body: bytes,
    provider_name: str,
    images_stripped: bool = False,
) -> tuple[JSONResponse, bool, UsageObservation | None]:
    """POST one attempt. Returns (response, retryable_with_next_key, usage_obs)."""
    try:
        resp = await client.post(url, headers=headers, content=body)
    except httpx.ConnectError as exc:
        logger.error("Provider %s unreachable: %s", provider_name, exc)
        return _error_json("api_error", f"Provider unreachable: {provider_name}", 502), True, None
    except httpx.TimeoutException as exc:
        logger.error("Provider %s timed out: %s", provider_name, exc)
        return _error_json("api_error", f"Provider timed out: {provider_name}", 504), True, None

    if resp.status_code in FALLBACK_STATUSES:
        return _upstream_error(resp), True, None

    if resp.status_code >= 400:
        logger.warning("Provider %s returned HTTP %s: %s", provider_name, resp.status_code, resp.text[:500])

    try:
        data = resp.json()
    except Exception:
        return _error_json("api_error", resp.text[:500], resp.status_code), False, None

    if images_stripped and resp.status_code == 200:
        _add_note_to_response(data)

    usage_obs = extract_json_usage(data) if resp.status_code == 200 else None
    return JSONResponse(data, status_code=resp.status_code), False, usage_obs


def _upstream_error(resp: httpx.Response) -> JSONResponse:
    try:
        data = resp.json()
    except Exception:
        data = {"type": "error", "error": {"type": "api_error", "message": resp.text[:500]}}
    return JSONResponse(data, status_code=resp.status_code)


async def _stream_proxy(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    body: bytes,
    provider_name: str,
    on_stream_done=None,
) -> tuple[JSONResponse | StreamingResponse, bool]:
    """Open one streaming attempt. Returns (response, retryable_with_next_key)."""
    try:
        req = client.build_request("POST", url, headers=headers, content=body)
        upstream = await client.send(req, stream=True)
    except httpx.ConnectError as exc:
        logger.error("Provider %s unreachable: %s", provider_name, exc)
        return _error_json("api_error", f"Provider unreachable: {provider_name}", 502), True
    except httpx.TimeoutException as exc:
        logger.error("Provider %s timed out: %s", provider_name, exc)
        return _error_json("api_error", f"Provider timed out: {provider_name}", 504), True

    if upstream.status_code != 200:
        error_body = await upstream.aread()
        logger.warning("Provider %s returned HTTP %s: %s", provider_name, upstream.status_code, error_body.decode(errors="replace")[:500])
        await upstream.aclose()
        try:
            data = json.loads(error_body)
        except Exception:
            data = {"type": "error", "error": {"type": "api_error", "message": error_body.decode(errors="replace")[:500]}}
        return JSONResponse(data, status_code=upstream.status_code), upstream.status_code in FALLBACK_STATUSES

    sniffer = StreamUsageSniffer() if on_stream_done is not None else None

    async def generate():
        try:
            async for chunk in upstream.aiter_bytes():
                if sniffer is not None:
                    sniffer.feed(chunk)
                yield chunk
        except httpx.ReadError:
            logger.error("Upstream %s connection lost during streaming", provider_name)
        finally:
            await upstream.aclose()
            if on_stream_done is not None and sniffer is not None:
                try:
                    on_stream_done(sniffer.obs)
                except Exception:
                    logger.debug("Stream completion callback error", exc_info=True)

    return StreamingResponse(
        generate(),
        status_code=200,
        headers={
            "content-type": "text/event-stream",
            "cache-control": "no-cache",
            "connection": "keep-alive",
        },
    ), False
