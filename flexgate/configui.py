"""Built-in web configuration UI for Flexgate (``GET /config``).

A small single-page editor served by the gateway itself: manage providers
(including API-key masking and connectivity probes), edit model routes,
review/write Claude Code's settings, and tail the gateway log.  Mutating
endpoints validate the candidate config with the normal ``load_config``
before backing up and atomically replacing ``config.yaml``; the gateway
watcher then hot-reloads it.

Local-only by design: bind 127.0.0.1, no authentication, JSON-only POSTs.
"""

from __future__ import annotations

import copy
import datetime
import glob
import io
import json
import logging
import os
import re
import shutil
import tempfile
import time
from contextlib import redirect_stdout

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from flexgate.config import get_default_config_path, load_config
from flexgate.migrate import CURRENT_CONFIG_VERSION
from flexgate.configui_html import HTML as _HTML
from flexgate.ccswitch import (
    default_ccswitch_db_path,
    flexgate_provider_fingerprint,
    flexgate_provider_from_record,
    load_ccswitch_source,
    plan_ccswitch_import,
)
from flexgate.import_history import (
    capture_snapshot,
    ensure_current_snapshot,
    get_snapshot,
    load_import_index,
    public_history,
    read_snapshot_bytes,
    save_import_index,
)

logger = logging.getLogger("flexgate.configui")

_BACKUPS_TO_KEEP = 5
_PROBE_TIMEOUT = 20.0


# ── helpers ──────────────────────────────────────────────────────────

def _mask(key: str) -> str:
    if len(key) <= 8:
        return "***"
    return key[:4] + "***" + key[-4:]


def _load_raw(path: str, lang: str = "zh") -> dict:
    import yaml

    try:
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f)
        return raw if isinstance(raw, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # broken file: surface the error to the UI
        prefix = "读取配置失败：" if lang == "zh" else "Failed to read config: "
        raise ValueError(prefix + str(exc)) from exc


def _provider_key_entries(provider_raw: dict) -> list[dict]:
    """Return [{'key': str, 'note': str, 'raw': original_item}] for a provider."""
    entries: list[dict] = []
    raw_keys = provider_raw.get("api_keys")
    if raw_keys is None and provider_raw.get("api_key"):
        raw_keys = [provider_raw.get("api_key")] + list(provider_raw.get("fallback_keys") or [])
    for item in raw_keys or []:
        if isinstance(item, str):
            entries.append({"key": item, "note": "", "raw": item})
        elif isinstance(item, dict):
            key = str(item.get("key", ""))
            if not key:
                continue
            entries.append({"key": key, "note": str(item.get("note", "")), "raw": copy.deepcopy(item)})
    return entries


def _provider_keys(provider_raw: dict) -> list[str]:
    return [e["key"] for e in _provider_key_entries(provider_raw)]


# ── Claude Code 1M-context markers ───────────────────────────────────
# Claude Code reads a ``[1m]`` suffix on its ANTHROPIC_DEFAULT_*_MODEL env
# values (and strips it before calling the API) to decide the context window
# it assumes.  The gateway strips the same suffix before calling upstream
# providers, so when a tier route uses a ``[1M]`` model variant we mirror the
# marker into ~/.claude/settings.json for the matching tier.

_TIER_ROUTE_PATTERNS = {
    "fable": r"(?i)^(claude-)?fable",
    "opus": r"(?i)^claude-opus",
    "sonnet": r"(?i)^claude-sonnet",
    "haiku": r"(?i)^claude-haiku",
}
_TIER_SETTING_KEYS = {
    "opus": "default_opus_model",
    "sonnet": "default_sonnet_model",
    "haiku": "default_haiku_model",
}
_TIER_ENV_KEYS = {
    "fable": "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
}


def _strip_context_suffix(value: str) -> tuple[str, bool]:
    text = str(value or "").strip()
    if text.lower().endswith("[1m]"):
        return text[:-4], True
    return text, False


def _set_context_suffix(value: str, wants_1m: bool) -> str:
    base, _ = _strip_context_suffix(value)
    if not base:
        return value
    return base + "[1m]" if wants_1m else base


def _tier_wants_1m(raw: dict) -> dict[str, bool]:
    routes = raw.get("routes") if isinstance(raw, dict) else None
    wants: dict[str, bool] = {}
    for tier, pattern in _TIER_ROUTE_PATTERNS.items():
        want = False
        for route in routes or []:
            if not isinstance(route, dict):
                continue
            if str(route.get("pattern", "")).strip().lower() == pattern.lower():
                model = str(route.get("model") or "")
                want = model.strip().lower().endswith("[1m]")
                break
        wants[tier] = want
    return wants


def _apply_claude_context_sync(raw: dict) -> dict:
    """Mirror tier ``[1M]`` choices into Claude Code's settings.json markers."""
    wants = _tier_wants_1m(raw)
    settings_path = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    result: dict = {"changed": False, "changes": {}}
    if not os.path.exists(settings_path):
        return result
    try:
        with open(settings_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        return {"changed": False, "changes": {}, "error": f"{type(exc).__name__}: {exc}"}
    env = data.get("env")
    if not isinstance(env, dict):
        return result
    changes: dict[str, str] = {}
    for tier, env_key in _TIER_ENV_KEYS.items():
        value = env.get(env_key)
        if isinstance(value, str) and value.strip():
            new_value = _set_context_suffix(value, wants[tier])
            if new_value != value:
                env[env_key] = new_value
                changes[env_key] = new_value
    # Keep these aligned too whenever they reference the same base model.
    for aux_key in ("CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_MODEL"):
        value = env.get(aux_key)
        if not (isinstance(value, str) and value.strip()):
            continue
        base, _ = _strip_context_suffix(value)
        for tier, env_key in _TIER_ENV_KEYS.items():
            tier_value = env.get(env_key)
            if not isinstance(tier_value, str) or not tier_value.strip():
                continue
            if _strip_context_suffix(tier_value)[0] == base:
                new_value = _set_context_suffix(value, wants[tier])
                if new_value != value:
                    env[aux_key] = new_value
                    changes[aux_key] = new_value
                break
    if not changes:
        return result
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = f"{settings_path}.bak.{ts}"
    suffix = 1
    while os.path.exists(backup):
        backup = f"{settings_path}.bak.{ts}.{suffix}"
        suffix += 1
    try:
        shutil.copy2(settings_path, backup)
        with open(settings_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except Exception as exc:
        return {"changed": False, "changes": {}, "error": f"{type(exc).__name__}: {exc}"}
    return {"changed": True, "changes": changes, "backup": backup}


def _set_claude_env_vars(updates: dict[str, str | None]) -> dict:
    """Set/remove several env keys in ~/.claude/settings.json in one write."""
    settings_path = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    result: dict = {"changed": False, "changes": {}}
    if not os.path.exists(settings_path):
        return result
    try:
        with open(settings_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        return {"changed": False, "changes": {}, "error": f"{type(exc).__name__}: {exc}"}
    env = data.get("env")
    if not isinstance(env, dict):
        env = {}
        data["env"] = env
    changes: dict[str, str | None] = {}
    for key, value in updates.items():
        normalized = str(value).strip() if value is not None else ""
        if normalized:
            if env.get(key) != normalized:
                env[key] = normalized
                changes[key] = normalized
        elif key in env:
            env.pop(key, None)
            changes[key] = None
    if not changes:
        return result
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = f"{settings_path}.bak.{ts}"
    suffix = 1
    while os.path.exists(backup):
        backup = f"{settings_path}.bak.{ts}.{suffix}"
        suffix += 1
    try:
        shutil.copy2(settings_path, backup)
        with open(settings_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except Exception as exc:
        return {"changed": False, "changes": {}, "error": f"{type(exc).__name__}: {exc}"}
    return {"changed": True, "changes": changes, "backup": backup}


def _set_claude_env_var(key: str, value: str | None) -> dict:
    return _set_claude_env_vars({key: value})


def _apply_subagent_payload(body: dict) -> dict | None:
    if not isinstance(body, dict) or "subagent_model" not in body:
        return None
    raw = body.get("subagent_model")
    value = str(raw).strip() if raw is not None else ""
    if value:
        updates = {
            "CLAUDE_CODE_SUBAGENT_MODEL": value,
            "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
        }
    else:
        updates = {
            "CLAUDE_CODE_SUBAGENT_MODEL": None,
            "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": None,
        }
    return _set_claude_env_vars(updates)


def _claude_summary() -> dict:
    path = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    out: dict = {"path": path, "exists": os.path.exists(path)}
    if not out["exists"]:
        return out
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        env = data.get("env") or {}
        out.update({
            "base_url": env.get("ANTHROPIC_BASE_URL", ""),
            "token_set": bool(env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")),
            "model": data.get("model", ""),
            "subagent": env.get("CLAUDE_CODE_SUBAGENT_MODEL", ""),
            "subagent_force": bool(env.get("CLAUDE_CODE_SUBAGENT_MODEL_FORCE")),
            "tiers": {
                "fable": env.get("ANTHROPIC_DEFAULT_FABLE_MODEL", ""),
                "opus": env.get("ANTHROPIC_DEFAULT_OPUS_MODEL", ""),
                "sonnet": env.get("ANTHROPIC_DEFAULT_SONNET_MODEL", ""),
                "haiku": env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL", ""),
            },
            "tier_names": {
                "fable": env.get("ANTHROPIC_DEFAULT_FABLE_MODEL_NAME", ""),
                "opus": env.get("ANTHROPIC_DEFAULT_OPUS_MODEL_NAME", ""),
                "sonnet": env.get("ANTHROPIC_DEFAULT_SONNET_MODEL_NAME", ""),
                "haiku": env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME", ""),
            },
        })
    except Exception as exc:
        out["error"] = str(exc)
    return out


def _state_payload(config_path: str, lang: str = "zh") -> dict:
    raw = _load_raw(config_path, lang)
    providers = []
    for name, prov in (raw.get("providers") or {}).items():
        if not isinstance(prov, dict):
            continue
        providers.append({
            "name": name,
            "base_url": prov.get("base_url", ""),
            "wire": prov.get("wire", "anthropic"),
            "use_proxy": bool(prov.get("use_proxy", False)),
            "available_models": [str(m) for m in (prov.get("available_models") or [])],
            "api_keys": [
                {"masked": _mask(e["key"]), "note": e["note"]}
                for e in _provider_key_entries(prov)
            ],
        })
    routes = []
    for route in raw.get("routes") or []:
        if not isinstance(route, dict):
            continue
        routes.append({
            "pattern": route.get("pattern", ""),
            "provider": route.get("provider", ""),
            "model": route.get("model") or "",
            "preserve_model": bool(route.get("preserve_model", False)),
        })
    server = raw.get("server") or {}
    cs = raw.get("claude_settings") or {}
    return {
        "config_path": config_path,
        "server": {
            "host": server.get("host", "127.0.0.1"),
            "port": server.get("port", 8765),
        },
        "providers": providers,
        "routes": routes,
        "claude_settings": {
            "default_opus_model": cs.get("default_opus_model", "claude-opus-4-7"),
            "default_sonnet_model": cs.get("default_sonnet_model", "claude-sonnet-4-6"),
            "default_haiku_model": cs.get("default_haiku_model", "claude-haiku-4-5"),
            "api_timeout_ms": cs.get("api_timeout_ms", 3000000),
        },
        "claude_file": _claude_summary(),
        "ccswitch": _ccswitch_state_block(config_path),
        "log_path": os.path.join(os.path.dirname(config_path) or ".", "flexgate.log"),
    }


def _prune_backups(config_path: str, keep: int = _BACKUPS_TO_KEEP) -> None:
    backups = sorted(glob.glob(config_path + ".bak-*"), key=lambda p: os.path.getmtime(p), reverse=True)
    for old in backups[keep:]:
        try:
            os.unlink(old)
        except OSError:
            pass


def _ccswitch_history_public(config_path: str) -> dict:
    try:
        index = load_import_index(config_path)
        return public_history(config_path, index)
    except Exception as exc:
        return {
            "active_snapshot_id": None,
            "current_config_sha256": None,
            "managed_providers": [],
            "snapshots": [],
            "error": str(exc),
        }


def _ccswitch_state_block(config_path: str) -> dict:
    try:
        source = load_ccswitch_source()
        meta = dict(source.get("meta") or {})
    except Exception as exc:
        meta = {
            "path": default_ccswitch_db_path(),
            "exists": False,
            "format": "none",
            "schema_version": None,
            "provider_count": 0,
            "warnings": [],
            "error": str(exc),
        }
    meta["history"] = _ccswitch_history_public(config_path)
    return meta


def _raw_provider_names(raw: dict) -> list[str]:
    providers = raw.get("providers") if isinstance(raw, dict) else None
    if not isinstance(providers, dict):
        return []
    return sorted(str(name) for name in providers.keys())


def _serialize_config_bytes(raw: dict) -> bytes:
    import yaml

    return yaml.safe_dump(raw, allow_unicode=True, sort_keys=False).encode("utf-8")


def _validate_config_bytes(config_path: str, data: bytes):
    directory = os.path.dirname(config_path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config-ui-", suffix=".yaml", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return load_config(tmp)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _write_config_bytes_with_backup(config_path: str, data: bytes) -> str | None:
    directory = os.path.dirname(config_path) or "."
    os.makedirs(directory, exist_ok=True)
    backup = None
    if os.path.exists(config_path):
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = f"{config_path}.bak-{ts}"
        suffix = 1
        while os.path.exists(backup):
            backup = f"{config_path}.bak-{ts}-{suffix}"
            suffix += 1
        shutil.copy2(config_path, backup)
    fd, tmp = tempfile.mkstemp(prefix=".config-ui-", suffix=".yaml", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, config_path)
        _prune_backups(config_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return backup


def _lang(request: Request) -> str:
    accept = (request.headers.get("accept-language") or "").lower()
    return "zh" if accept.startswith("zh") else "en"


def _err(request: Request, zh: str, en: str, status: int = 400) -> JSONResponse:
    message = zh if _lang(request) == "zh" else en
    return JSONResponse({"ok": False, "error": message}, status_code=status)


# ── model list fetching ──────────────────────────────────────────────

def _expand_model_variants(raw_ids: list[str]) -> list[str]:
    """Return each model id plus its ``[1M]`` 1M-context variant, deduped in order."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_ids:
        mid = str(raw).strip()
        if not mid:
            continue
        base = re.sub(r"\[1m\]$", "", mid, flags=re.IGNORECASE).strip()
        if not base:
            continue
        for candidate in (base, base + "[1M]"):
            if candidate not in seen:
                seen.add(candidate)
                out.append(candidate)
    return out


async def _fetch_provider_models(base_url: str, wire: str, api_keys: list[str], lang: str = "zh") -> tuple[list[str], str]:
    """Ask a provider for its model list; tries the common endpoint shapes."""
    from urllib.parse import urlparse

    base = base_url.rstrip("/")
    parsed = urlparse(base)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    candidates: list[tuple[str, str]] = []
    if wire == "responses":
        candidates.append((base + ("/models" if base.endswith("/v1") else "/v1/models"), "bearer"))
        candidates.append((origin + "/v1/models", "bearer"))
        candidates.append((origin + "/models", "bearer"))
    else:
        candidates.append((base + "/v1/models", "anthropic"))
        candidates.append((origin + "/v1/models", "bearer"))
        candidates.append((origin + "/models", "bearer"))
        candidates.append((base + "/models", "bearer"))
    seen_urls: set[str] = set()
    uniq: list[tuple[str, str]] = []
    for url, style in candidates:
        if url not in seen_urls:
            seen_urls.add(url)
            uniq.append((url, style))

    errors: list[str] = []
    keys = [k for k in api_keys if k and "***" not in k]
    async with httpx.AsyncClient(timeout=15.0) as client:
        for key in keys:
            for url, style in uniq:
                headers = {"content-type": "application/json"}
                if style == "anthropic":
                    headers["x-api-key"] = key
                    headers["anthropic-version"] = "2023-06-01"
                else:
                    headers["authorization"] = f"Bearer {key}"
                ids: list[str] = []
                ok = False
                after_id = None
                for _page in range(20):
                    params: dict = {}
                    if style == "anthropic":
                        params["limit"] = 1000
                        if after_id:
                            params["after_id"] = after_id
                    try:
                        resp = await client.get(url, headers=headers, params=params)
                    except Exception as exc:
                        errors.append(f"{url} 连接失败（{type(exc).__name__}）" if lang == "zh" else f"{url} connection failed ({type(exc).__name__})")
                        break
                    if resp.status_code != 200:
                        errors.append(f"{url} -> HTTP {resp.status_code}")
                        break
                    try:
                        data = resp.json()
                    except Exception:
                        errors.append(f"{url} 返回非 JSON" if lang == "zh" else f"{url} returned non-JSON")
                        break
                    items = data.get("data") if isinstance(data, dict) else None
                    if not isinstance(items, list):
                        errors.append(f"{url} 响应格式不支持" if lang == "zh" else f"{url} returned an unsupported format")
                        break
                    ok = True
                    page_ids: list[str] = []
                    for item in items:
                        if isinstance(item, str):
                            mid = item
                        elif isinstance(item, dict):
                            mid = item.get("id") or item.get("name") or item.get("model")
                        else:
                            mid = None
                        if isinstance(mid, str) and mid.strip():
                            page_ids.append(mid.strip())
                            ids.append(mid.strip())
                    has_more = isinstance(data, dict) and data.get("has_more") is True
                    if style == "anthropic" and has_more:
                        after_id = data.get("last_id") or (page_ids[-1] if page_ids else None)
                        if after_id:
                            continue
                    break
                if ok:
                    return ids, url
    unique_errors = list(dict.fromkeys(errors))[-6:]
    separator = "；" if lang == "zh" else "; "
    fallback = "没有可用的模型列表接口" if lang == "zh" else "no usable model-list endpoint"
    raise RuntimeError(separator.join(unique_errors) or fallback)


# ── handlers ─────────────────────────────────────────────────────────

def configui_routes(config_path: str | None) -> list[Route]:
    path = config_path or get_default_config_path()

    async def page(request: Request) -> HTMLResponse:
        return HTMLResponse(_HTML)

    async def state(request: Request) -> JSONResponse:
        try:
            return JSONResponse({"ok": True, **_state_payload(path, _lang(request))})
        except ValueError as exc:
            return _err(request, str(exc), str(exc), 500)

    async def save(request: Request) -> JSONResponse:
        import yaml

        if not (request.headers.get("content-type") or "").lower().startswith("application/json"):
            return _err(request, "Content-Type 必须是 application/json", "Content-Type must be application/json", 415)
        try:
            body = await request.json()
        except Exception:
            return _err(request, "请求体不是合法 JSON", "Request body is not valid JSON", 400)
        if not isinstance(body, dict):
            return _err(request, "请求体必须是 JSON 对象", "Request body must be a JSON object", 400)

        try:
            old_raw = _load_raw(path, _lang(request))
        except ValueError as exc:
            return _err(request, str(exc), str(exc), 500)
        new_raw = copy.deepcopy(old_raw) if old_raw else {}
        new_raw["config_version"] = CURRENT_CONFIG_VERSION

        # ── providers ────────────────────────────────────────────────
        providers_in = body.get("providers")
        if providers_in is not None:
            if not isinstance(providers_in, list):
                return _err(request, "providers 必须是数组", "providers must be an array")
            old_providers = old_raw.get("providers") or {}
            providers_out: dict = {}
            for pin in providers_in:
                if not isinstance(pin, dict):
                    return _err(request, "providers 的元素必须是对象", "each provider must be an object")
                name = str(pin.get("name", "")).strip()
                if not name:
                    return _err(request, "供应商名称不能为空", "Provider name must not be empty")
                if name in providers_out:
                    return _err(request, f"供应商名称重复：{name}", f"Duplicate provider name: {name}")
                base_url = str(pin.get("base_url", "")).strip().rstrip("/")
                if not base_url.startswith(("http://", "https://")):
                    return _err(request, f"供应商 {name} 的 Base URL 必须以 http:// 或 https:// 开头", f"Provider {name}: Base URL must start with http:// or https://")
                wire = str(pin.get("wire") or "anthropic")
                if wire not in ("anthropic", "responses"):
                    return _err(request, f"供应商 {name} 的 wire 只能是 anthropic 或 responses", f"Provider {name}: wire must be anthropic or responses")
                models = pin.get("available_models") or []
                if isinstance(models, str):
                    models = [m.strip() for m in models.splitlines()]
                if not isinstance(models, list):
                    return _err(request, f"供应商 {name} 的 available_models 必须是数组", f"Provider {name}: available_models must be an array")
                models = [str(m).strip() for m in models if str(m).strip()]

                old_p = old_providers.get(name)
                p_out = copy.deepcopy(old_p) if isinstance(old_p, dict) else {}
                p_out["base_url"] = base_url
                if wire == "anthropic":
                    p_out.pop("wire", None)
                else:
                    p_out["wire"] = wire
                if pin.get("use_proxy"):
                    p_out["use_proxy"] = True
                else:
                    p_out.pop("use_proxy", None)
                p_out["available_models"] = models

                old_entries = _provider_key_entries(old_p) if isinstance(old_p, dict) else []
                used = [False] * len(old_entries)
                keys_out: list = []
                for kin in pin.get("api_keys") or []:
                    if isinstance(kin, str):
                        kin = {"value": kin, "note": ""}
                    if not isinstance(kin, dict):
                        continue
                    val = str(kin.get("value", "")).strip()
                    note = str(kin.get("note", "")).strip()
                    if not val:
                        continue
                    if "***" in val:
                        matched = None
                        for idx, entry in enumerate(old_entries):
                            if not used[idx] and _mask(entry["key"]) == val:
                                matched = idx
                                break
                        if matched is None:
                            return _err(request, f"供应商 {name} 的 API Key“{val}”无法匹配已保存的 key，请填写完整 key", f"Provider {name}: API key “{val}” does not match a saved key — enter the full key")
                        used[matched] = True
                        entry = old_entries[matched]
                        raw_item = entry["raw"]
                        if isinstance(raw_item, dict):
                            item = copy.deepcopy(raw_item)
                            if note:
                                item["note"] = note
                            keys_out.append(item)
                        else:
                            keys_out.append({"key": entry["key"], "note": note} if note else entry["key"])
                    else:
                        keys_out.append({"key": val, "note": note} if note else val)
                if not keys_out:
                    return _err(request, f"供应商 {name} 至少需要一个 API Key", f"Provider {name}: at least one API key is required")
                p_out["api_keys"] = keys_out
                providers_out[name] = p_out
            new_raw["providers"] = providers_out

        # ── routes ───────────────────────────────────────────────────
        routes_in = body.get("routes")
        if routes_in is not None:
            if not isinstance(routes_in, list):
                return _err(request, "routes 必须是数组", "routes must be an array")
            old_routes = old_raw.get("routes") or []
            routes_out: list = []
            for rin in routes_in:
                if not isinstance(rin, dict):
                    return _err(request, "routes 的元素必须是对象", "each route must be an object")
                pattern = str(rin.get("pattern", "")).strip()
                provider = str(rin.get("provider", "")).strip()
                model = str(rin.get("model", "")).strip()
                if not pattern:
                    return _err(request, "路由的 pattern 不能为空", "Route pattern must not be empty")
                if not provider:
                    return _err(request, f"路由 {pattern} 未选择 provider", f"Route {pattern} has no provider selected")
                route_out: dict = {"pattern": pattern, "provider": provider}
                if model:
                    route_out["model"] = model
                if rin.get("preserve_model"):
                    route_out["preserve_model"] = True
                for old_route in old_routes:
                    if not isinstance(old_route, dict):
                        continue
                    if (
                        str(old_route.get("pattern", "")) == pattern
                        and str(old_route.get("provider", "")) == provider
                        and str(old_route.get("model") or "") == model
                    ):
                        merged = copy.deepcopy(old_route)
                        merged.update(route_out)
                        route_out = merged
                        break
                routes_out.append(route_out)
            new_raw["routes"] = routes_out

        # ── claude_settings ──────────────────────────────────────────
        cs_in = body.get("claude_settings")
        if cs_in is not None:
            if not isinstance(cs_in, dict):
                return _err(request, "claude_settings 必须是对象", "claude_settings must be an object")
            cs_out = copy.deepcopy(old_raw.get("claude_settings") or {})
            for key in ("default_opus_model", "default_sonnet_model", "default_haiku_model"):
                if key in cs_in:
                    val = str(cs_in[key]).strip()
                    if not val:
                        return _err(request, f"claude_settings.{key} 不能为空", f"claude_settings.{key} must not be empty")
                    cs_out[key] = val
            if "api_timeout_ms" in cs_in:
                try:
                    timeout = int(cs_in["api_timeout_ms"])
                except (TypeError, ValueError):
                    return _err(request, "api_timeout_ms 必须是整数", "api_timeout_ms must be an integer")
                if timeout <= 0:
                    return _err(request, "api_timeout_ms 必须大于 0", "api_timeout_ms must be greater than 0")
                cs_out["api_timeout_ms"] = timeout
            new_raw["claude_settings"] = cs_out

        # Sync the [1m] marker on the tier settings with the [1M] model
        # variants chosen in the routes (Claude Code reads this suffix to
        # pick its context window; providers never see it).
        wants_1m = _tier_wants_1m(new_raw)
        cs_block = new_raw.get("claude_settings")
        if isinstance(cs_block, dict):
            for tier, key in _TIER_SETTING_KEYS.items():
                val = cs_block.get(key)
                if isinstance(val, str) and val.strip():
                    cs_block[key] = _set_context_suffix(val, wants_1m[tier])

        # ── validate, back up, replace ───────────────────────────────
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".config-ui-", suffix=".yaml", dir=directory)
        os.close(fd)
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                yaml.safe_dump(new_raw, f, allow_unicode=True, sort_keys=False)
            try:
                cfg = load_config(tmp)
            except Exception as exc:
                return _err(request, f"配置校验失败：{exc}", f"Config validation failed: {exc}", 400)
            backup = None
            if os.path.exists(path):
                ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                backup = f"{path}.bak-{ts}"
                suffix = 1
                while os.path.exists(backup):
                    backup = f"{path}.bak-{ts}-{suffix}"
                    suffix += 1
                shutil.copy2(path, backup)
            os.replace(tmp, path)
            _prune_backups(path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

        subagent_sync = _apply_subagent_payload(body)
        if isinstance(subagent_sync, dict) and subagent_sync.get("error"):
            logger.warning("Claude Code subagent update failed: %s", subagent_sync["error"])
        claude_sync = _apply_claude_context_sync(new_raw)
        if claude_sync.get("error"):
            logger.warning("Claude Code settings sync skipped: %s", claude_sync["error"])
        elif claude_sync.get("changed"):
            logger.info(
                "Synced Claude Code [1m] context markers: %s",
                ", ".join(claude_sync.get("changes", {})),
            )
        try:
            request.app.state.config = cfg
        except Exception:
            pass
        logger.info("Config saved via web UI: %s", path)
        return JSONResponse({
            "ok": True,
            "message": "已保存并生效",
            "backup": backup,
            "claude_sync": claude_sync,
            "subagent_sync": subagent_sync,
        })

    async def test(request: Request) -> JSONResponse:
        if not (request.headers.get("content-type") or "").lower().startswith("application/json"):
            return _err(request, "Content-Type 必须是 application/json", "Content-Type must be application/json", 415)
        try:
            body = await request.json()
        except Exception:
            return _err(request, "请求体不是合法 JSON", "Request body is not valid JSON", 400)
        if not isinstance(body, dict):
            return _err(request, "请求体必须是对象", "Request body must be an object")

        provider_name = str(body.get("provider_name") or "").strip()
        base_url = str(body.get("base_url") or "").strip().rstrip("/")
        wire = str(body.get("wire") or "anthropic")
        model = str(body.get("model") or "").strip()
        api_key = str(body.get("api_key") or "").strip()

        try:
            providers_raw = _load_raw(path, _lang(request)).get("providers") or {}
        except ValueError:
            providers_raw = {}
        stored = providers_raw.get(provider_name) if provider_name else None
        if isinstance(stored, dict):
            if not base_url:
                base_url = str(stored.get("base_url", "")).rstrip("/")
            if not wire:
                wire = str(stored.get("wire", "anthropic"))
            if not api_key or "***" in api_key:
                for candidate in _provider_keys(stored):
                    if not api_key or _mask(candidate) == api_key:
                        api_key = candidate
                        break
                else:
                    if api_key:
                        return _err(request, "无法匹配已保存的 API Key，请填写完整 key", "API key does not match a saved key — enter the full key")
        if not base_url or not model:
            return _err(request, "测试需要 model（以及 base_url）", "Test requires a model (and base_url)")
        if not api_key:
            return _err(request, "测试需要 API Key", "Test requires an API Key")
        if not base_url.startswith(("http://", "https://")):
            return _err(request, "Base URL 必须以 http:// 或 https:// 开头", "Base URL must start with http:// or https://")

        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT) as client:
                if wire == "responses":
                    resp = await client.post(
                        f"{base_url}/responses",
                        headers={
                            "authorization": f"Bearer {api_key}",
                            "content-type": "application/json",
                        },
                        json={"model": model, "max_output_tokens": 1, "input": "hi"},
                    )
                else:
                    resp = await client.post(
                        f"{base_url}/v1/messages",
                        headers={
                            "x-api-key": api_key,
                            "anthropic-version": "2023-06-01",
                            "content-type": "application/json",
                        },
                        json={"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]},
                    )
        except Exception as exc:
            prefix = "连接失败：" if _lang(request) == "zh" else "Connection failed: "
            return JSONResponse({"ok": False, "error": prefix + f"{type(exc).__name__}: {str(exc)[:200]}"})
        ms = round((time.monotonic() - t0) * 1000)
        if resp.status_code == 200:
            return JSONResponse({"ok": True, "status": 200, "ms": ms})
        try:
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("error"), dict):
                detail = str(data["error"].get("message") or data["error"])
            else:
                detail = json.dumps(data, ensure_ascii=False)[:300]
        except Exception:
            detail = resp.text[:300]
        return JSONResponse({
            "ok": False,
            "status": resp.status_code,
            "ms": ms,
            "error": f"HTTP {resp.status_code}: {detail}",
        })

    async def apply_claude(request: Request) -> JSONResponse:
        if not (request.headers.get("content-type") or "").lower().startswith("application/json"):
            return _err(request, "Content-Type 必须是 application/json", "Content-Type must be application/json", 415)
        from flexgate.settings import settings_apply

        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                result = settings_apply(path, as_json=True)
        except Exception as exc:
            return _err(request, f"写入 Claude Code 设置失败：{exc}", f"Failed to write Claude Code settings: {exc}", 500)
        body: dict = {}
        try:
            raw_body = await request.body()
            if raw_body:
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            body = {}
        subagent_sync = _apply_subagent_payload(body)
        try:
            claude_sync = _apply_claude_context_sync(_load_raw(path, _lang(request)))
        except Exception as exc:
            claude_sync = {"changed": False, "changes": {}, "error": str(exc)}
        payload = {"ok": True, **result, "claude_sync": claude_sync}
        if subagent_sync is not None:
            payload["subagent_sync"] = subagent_sync
        return JSONResponse(payload)

    async def fetch_models(request: Request) -> JSONResponse:
        if not (request.headers.get("content-type") or "").lower().startswith("application/json"):
            return _err(request, "Content-Type 必须是 application/json", "Content-Type must be application/json", 415)
        try:
            body = await request.json()
        except Exception:
            return _err(request, "请求体不是合法 JSON", "Request body is not valid JSON", 400)
        if not isinstance(body, dict):
            return _err(request, "请求体必须是对象", "Request body must be an object")
        provider_name = str(body.get("provider_name") or "").strip()
        if not provider_name:
            return _err(request, "缺少 provider_name", "Missing provider_name")
        try:
            providers_raw = _load_raw(path, _lang(request)).get("providers") or {}
        except ValueError as exc:
            return _err(request, str(exc), str(exc), 500)
        stored = providers_raw.get(provider_name)
        if not isinstance(stored, dict):
            return _err(request, f"未知供应商：{provider_name}", f"Unknown provider: {provider_name}", 404)
        base_url = str(body.get("base_url") or stored.get("base_url") or "").strip().rstrip("/")
        wire = str(stored.get("wire") or "anthropic")
        keys = _provider_keys(stored)
        api_key_override = str(body.get("api_key") or "").strip()
        if api_key_override and "***" not in api_key_override:
            keys = [api_key_override] + keys
        if not base_url or not keys:
            return _err(request, f"供应商 {provider_name} 缺少 base_url 或 API Key", f"Provider {provider_name} is missing base_url or an API key")
        try:
            raw_ids, source = await _fetch_provider_models(base_url, wire, keys, _lang(request))
        except RuntimeError as exc:
            prefix = "获取模型列表失败：" if _lang(request) == "zh" else "Failed to fetch model list: "
            return JSONResponse({"ok": False, "error": prefix + str(exc)}, status_code=502)
        models = _expand_model_variants(raw_ids)
        if not models:
            return JSONResponse({"ok": False, "error": "上游返回了空的模型列表" if _lang(request) == "zh" else "Upstream returned an empty model list"}, status_code=502)
        return JSONResponse({
            "ok": True,
            "provider": provider_name,
            "models": models,
            "source": source,
            "raw_count": len(raw_ids),
        })

    async def ccswitch_preview(request: Request) -> JSONResponse:
        lang = _lang(request)
        try:
            raw = _load_raw(path, lang)
            index = load_import_index(path)
            source = load_ccswitch_source()
            plan = plan_ccswitch_import(raw, index.get("managed") or {}, source)
        except ValueError as exc:
            return _err(request, str(exc), str(exc), 500)
        except Exception as exc:
            return _err(request, f"读取 cc-switch 失败：{exc}", f"Failed to read cc-switch: {exc}", 500)
        payload = {key: value for key, value in plan.items() if key != "raw"}
        payload["ok"] = True
        payload["history"] = _ccswitch_history_public(path)
        return JSONResponse(payload)

    async def ccswitch_import(request: Request) -> JSONResponse:
        lang = _lang(request)
        if not (request.headers.get("content-type") or "").lower().startswith("application/json"):
            return _err(request, "Content-Type 必须是 application/json", "Content-Type must be application/json", 415)
        try:
            body = await request.json()
        except Exception:
            return _err(request, "请求体不是合法 JSON", "Request body is not valid JSON", 400)
        if not isinstance(body, dict):
            return _err(request, "请求体必须是 JSON 对象", "Request body must be a JSON object", 400)
        raw_ids = body.get("ids")
        if raw_ids is not None and not isinstance(raw_ids, list):
            return _err(request, "ids 必须是数组", "ids must be an array", 400)
        try:
            old_raw = _load_raw(path, lang)
            index = load_import_index(path)
            source = load_ccswitch_source()
        except ValueError as exc:
            return _err(request, str(exc), str(exc), 500)
        plan = plan_ccswitch_import(old_raw, index.get("managed") or {}, source)
        items_by_id = {item["id"]: item for item in plan["items"]}
        if raw_ids is None:
            selected_ids = [item["id"] for item in plan["items"] if item["importable"]]
        else:
            selected_ids = []
            for value in raw_ids:
                source_id = str(value).strip()
                if source_id and source_id not in selected_ids:
                    selected_ids.append(source_id)
        if not selected_ids:
            return _err(request, "请选择至少一个可导入的供应商", "Select at least one importable provider", 400)

        new_raw = copy.deepcopy(old_raw) if old_raw else {}
        new_raw["config_version"] = CURRENT_CONFIG_VERSION
        providers = new_raw.get("providers")
        if not isinstance(providers, dict):
            providers = {}
        managed = copy.deepcopy(index.get("managed") or {})
        added: list[str] = []
        updated: list[str] = []
        skipped: list[dict] = []
        imported_ids: list[str] = []
        for source_id in selected_ids:
            item = items_by_id.get(source_id)
            if item is None:
                skipped.append({"id": source_id, "name": "", "status": "invalid", "reason_code": "unknown_id"})
                continue
            if not item["importable"]:
                skipped.append({
                    "id": source_id,
                    "name": item["name"],
                    "status": item["status"],
                    "reason_code": item.get("reason_code") or "",
                })
                continue
            record = plan["raw"].get(source_id)
            if record is None:
                skipped.append({"id": source_id, "name": item["name"], "status": "invalid", "reason_code": "unknown_id"})
                continue
            target = item["target_name"]
            existing = providers.get(target)
            old_provider = existing if isinstance(existing, dict) else None
            provider = flexgate_provider_from_record(record)
            if old_provider is not None:
                merged = copy.deepcopy(old_provider)
                merged.update(provider)
                if provider.get("wire") != "responses":
                    merged.pop("wire", None)
                provider = merged
            providers[target] = provider
            managed[target] = {
                "source_id": record["id"],
                "source_name": record["name"],
                "source_fingerprint": record["source_fingerprint"],
                "flexgate_fingerprint": flexgate_provider_fingerprint(provider),
                "imported_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            if old_provider is None:
                added.append(target)
            else:
                updated.append(target)
            imported_ids.append(source_id)

        if not imported_ids:
            return _err(
                request,
                "没有可导入的供应商（冲突或已修改的条目已跳过）",
                "No importable providers selected (conflicts or locally modified providers were skipped)",
                400,
            )

        new_raw["providers"] = providers
        new_bytes = _serialize_config_bytes(new_raw)
        try:
            cfg = _validate_config_bytes(path, new_bytes)
        except Exception as exc:
            return _err(request, f"配置校验失败：{exc}", f"Config validation failed: {exc}", 400)

        source_meta = source.get("meta") or {}
        ensure_current_snapshot(
            path,
            index,
            kind="baseline" if not index.get("snapshots") else "pre-import",
            provider_names=_raw_provider_names(old_raw),
            source={},
        )
        backup = _write_config_bytes_with_backup(path, new_bytes)
        summary = {"added": added, "updated": updated, "skipped": skipped}
        snapshot = capture_snapshot(
            path,
            index,
            kind="import",
            config_bytes=new_bytes,
            provider_names=sorted(str(name) for name in providers.keys()),
            source=source_meta,
            summary=summary,
            managed=managed,
        )
        index["managed"] = managed
        index["current_id"] = snapshot["id"]
        save_import_index(path, index)
        claude_sync = _apply_claude_context_sync(new_raw)
        if isinstance(claude_sync, dict) and claude_sync.get("error"):
            logger.warning("Claude Code settings sync skipped after cc-switch import: %s", claude_sync["error"])
        try:
            request.app.state.config = cfg
        except Exception:
            pass
        logger.info("Imported %d cc-switch provider(s): added=%s updated=%s", len(imported_ids), added, updated)
        return JSONResponse({
            "ok": True,
            "summary": summary,
            "imported_ids": imported_ids,
            "backup": backup,
            "snapshot": {"id": snapshot["id"], "created_at": snapshot["created_at"], "kind": snapshot["kind"]},
            "history": _ccswitch_history_public(path),
            "claude_sync": claude_sync,
        })

    async def ccswitch_restore(request: Request) -> JSONResponse:
        lang = _lang(request)
        if not (request.headers.get("content-type") or "").lower().startswith("application/json"):
            return _err(request, "Content-Type 必须是 application/json", "Content-Type must be application/json", 415)
        try:
            body = await request.json()
        except Exception:
            return _err(request, "请求体不是合法 JSON", "Request body is not valid JSON", 400)
        if not isinstance(body, dict):
            return _err(request, "请求体必须是 JSON 对象", "Request body must be a JSON object", 400)
        snapshot_id = str(body.get("snapshot_id") or "").strip()
        if not snapshot_id:
            return _err(request, "缺少 snapshot_id", "Missing snapshot_id", 400)
        try:
            index = load_import_index(path)
        except ValueError as exc:
            return _err(request, str(exc), str(exc), 500)
        snapshot = get_snapshot(index, snapshot_id)
        if snapshot is None:
            return _err(request, f"找不到历史版本：{snapshot_id}", f"Unknown snapshot: {snapshot_id}", 404)
        try:
            target_bytes = read_snapshot_bytes(path, snapshot)
        except Exception as exc:
            return _err(request, f"读取历史版本失败：{exc}", f"Failed to read snapshot: {exc}", 500)
        import yaml as _yaml

        try:
            target_raw = _yaml.safe_load(target_bytes)
        except Exception as exc:
            return _err(request, f"历史版本不是合法 YAML：{exc}", f"Snapshot is not valid YAML: {exc}", 400)
        if not isinstance(target_raw, dict):
            return _err(request, "历史版本不是有效的配置", "Snapshot is not a valid config", 400)
        try:
            cfg = _validate_config_bytes(path, target_bytes)
        except Exception as exc:
            return _err(request, f"配置校验失败：{exc}", f"Config validation failed: {exc}", 400)

        current_bytes = None
        if os.path.exists(path):
            with open(path, "rb") as f:
                current_bytes = f.read()
        if current_bytes is not None and current_bytes == target_bytes:
            index["managed"] = copy.deepcopy(snapshot.get("managed") or {})
            index["current_id"] = snapshot["id"]
            try:
                save_import_index(path, index)
            except Exception:
                pass
            try:
                request.app.state.config = cfg
            except Exception:
                pass
            return JSONResponse({
                "ok": True,
                "restored": snapshot["id"],
                "noop": True,
                "history": _ccswitch_history_public(path),
                "claude_sync": {"changed": False, "changes": {}},
            })

        try:
            old_raw = _load_raw(path, lang)
        except ValueError:
            old_raw = {}
        ensure_current_snapshot(
            path,
            index,
            kind="pre-restore",
            provider_names=_raw_provider_names(old_raw),
            summary={"restore_target": snapshot["id"]},
        )
        backup = _write_config_bytes_with_backup(path, target_bytes)
        index["managed"] = copy.deepcopy(snapshot.get("managed") or {})
        index["current_id"] = snapshot["id"]
        save_import_index(path, index)
        claude_sync = _apply_claude_context_sync(target_raw)
        if isinstance(claude_sync, dict) and claude_sync.get("error"):
            logger.warning("Claude Code settings sync skipped after restore: %s", claude_sync["error"])
        try:
            request.app.state.config = cfg
        except Exception:
            pass
        logger.info("Restored config snapshot %s", snapshot["id"])
        return JSONResponse({
            "ok": True,
            "restored": snapshot["id"],
            "noop": False,
            "backup": backup,
            "history": _ccswitch_history_public(path),
            "claude_sync": claude_sync,
        })

    async def logs(request: Request) -> JSONResponse:
        try:
            lines = int(request.query_params.get("lines", "150"))
        except ValueError:
            lines = 150
        lines = max(10, min(lines, 1000))
        log_path = os.path.join(os.path.dirname(path) or ".", "flexgate.log")
        if not os.path.exists(log_path):
            return JSONResponse({"ok": True, "log_path": log_path, "exists": False, "lines": []})
        try:
            size = os.path.getsize(log_path)
            with open(log_path, "rb") as f:
                if size > 512 * 1024:
                    f.seek(size - 512 * 1024)
                data = f.read()
            text = data.decode("utf-8", errors="replace")
            tail = text.splitlines()[-lines:]
        except Exception as exc:
            return _err(request, f"读取日志失败：{exc}", f"Failed to read log: {exc}", 500)
        return JSONResponse({"ok": True, "log_path": log_path, "exists": True, "lines": tail})

    return [
        Route("/config", page, methods=["GET"]),
        Route("/config/", page, methods=["GET"]),
        Route("/config/api/state", state, methods=["GET"]),
        Route("/config/api/save", save, methods=["POST"]),
        Route("/config/api/test", test, methods=["POST"]),
        Route("/config/api/apply-claude", apply_claude, methods=["POST"]),
        Route("/config/api/fetch-models", fetch_models, methods=["POST"]),
        Route("/config/api/ccswitch/preview", ccswitch_preview, methods=["GET"]),
        Route("/config/api/ccswitch/import", ccswitch_import, methods=["POST"]),
        Route("/config/api/ccswitch/restore", ccswitch_restore, methods=["POST"]),
        Route("/config/api/logs", logs, methods=["GET"]),
    ]


# ── single-page frontend ─────────────────────────────────────────────
