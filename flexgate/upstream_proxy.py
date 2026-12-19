from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import httpx

from flexgate.config import ProviderConfig

logger = logging.getLogger("flexgate.upstream_proxy")

_LOCAL_PROXY_CANDIDATES = (
    "http://127.0.0.1:7890",
    "http://127.0.0.1:7897",
    "http://127.0.0.1:10808",
    "socks5h://127.0.0.1:10808",
    "http://127.0.0.1:10809",
    "socks5h://127.0.0.1:1080",
    "http://127.0.0.1:8118",
)
_PROXY_DETECTION_TIMEOUT = 4.0
_PROXY_SELECTION_TTL = 300.0
_PROXY_FAILURE_TTL = 30.0


@dataclass
class _ProxySelection:
    proxy_url: str | None
    expires_at: float


_selections: dict[str, _ProxySelection] = {}
_clients: dict[tuple[asyncio.AbstractEventLoop, str], httpx.AsyncClient] = {}
_locks: dict[tuple[asyncio.AbstractEventLoop, str], asyncio.Lock] = {}


def _display_proxy(proxy_url: str) -> str:
    parts = urlsplit(proxy_url)
    if parts.username is None and parts.password is None:
        return proxy_url
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def _candidate_proxies() -> list[str]:
    candidates = [
        os.environ.get(name)
        for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy")
    ]
    candidates.extend(_LOCAL_PROXY_CANDIDATES)
    return list(dict.fromkeys(value for value in candidates if value))


def _proxy_test_target(provider: ProviderConfig) -> tuple[str, set[int] | range]:
    parts = urlsplit(provider.base_url)
    if parts.hostname == "api.openai.com":
        return f"{parts.scheme}://{parts.netloc}/v1/models", {200, 401}
    return f"{provider.base_url.rstrip('/')}/", range(200, 500)


async def _probe_candidate(proxy_url: str, provider: ProviderConfig, timeout: float) -> bool:
    url, expected_statuses = _proxy_test_target(provider)
    try:
        async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout, trust_env=False) as client:
            response = await client.get(url, headers={"Accept": "application/json"})
    except (httpx.HTTPError, ValueError):
        return False
    if response.status_code == 407:
        return False
    return response.status_code in expected_statuses


async def _detect_proxy(provider: ProviderConfig) -> str | None:
    now = time.monotonic()
    cached = _selections.get(provider.base_url)
    if cached is not None and cached.expires_at > now:
        return cached.proxy_url

    candidates = _candidate_proxies()
    results = await asyncio.gather(*(
        _probe_candidate(candidate, provider, _PROXY_DETECTION_TIMEOUT)
        for candidate in candidates
    ), return_exceptions=True)
    selected = next(
        (candidate for candidate, result in zip(candidates, results) if result is True),
        None,
    )
    ttl = _PROXY_SELECTION_TTL if selected else _PROXY_FAILURE_TTL
    _selections[provider.base_url] = _ProxySelection(selected, now + ttl)
    if selected:
        logger.info("Provider %s: auto-selected proxy %s", provider.name, _display_proxy(selected))
    else:
        logger.warning("Provider %s: use_proxy enabled but no working proxy found; using direct connection", provider.name)
    return selected


def selected_upstream_proxy(provider: ProviderConfig) -> str | None:
    cached = _selections.get(provider.base_url)
    if cached is None or cached.expires_at <= time.monotonic() or cached.proxy_url is None:
        return None
    return _display_proxy(cached.proxy_url)


async def get_upstream_client(
    base_client: httpx.AsyncClient,
    provider: ProviderConfig,
) -> httpx.AsyncClient:
    if not provider.use_proxy:
        return base_client

    loop = asyncio.get_running_loop()
    lock_key = (loop, provider.base_url)
    lock = _locks.setdefault(lock_key, asyncio.Lock())
    async with lock:
        proxy_url = await _detect_proxy(provider)
        if proxy_url is None:
            return base_client
        client_key = (loop, proxy_url)
        client = _clients.get(client_key)
        if client is None:
            client = httpx.AsyncClient(
                proxy=proxy_url,
                timeout=base_client.timeout,
                trust_env=False,
            )
            _clients[client_key] = client
        return client


async def close_upstream_proxy_clients() -> None:
    clients = list(_clients.values())
    _clients.clear()
    _selections.clear()
    _locks.clear()
    if clients:
        await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)
