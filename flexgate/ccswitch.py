"""Read-only integration with the cc-switch desktop app.

cc-switch stores each app's provider cards in ``~/.cc-switch/cc-switch.db``
(SQLite since v3.7; older builds used ``config.json``).  Flexgate never writes
that store.  This module reads the Claude Code records, normalizes them into
Flexgate providers, and plans an import that will not overwrite providers the
user created or edited by hand.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Iterable

_DEFAULT_CCSWITCH_DIR = ".cc-switch"
_DB_FILENAME = "cc-switch.db"
_LEGACY_FILENAME = "config.json"

_API_FORMAT_WIRE = {
    "": "anthropic",
    "anthropic": "anthropic",
    "claude": "anthropic",
    "anthropic_messages": "anthropic",
    "openai_responses": "responses",
    "responses": "responses",
    "openai-response": "responses",
}

_TIER_MODEL_PAIRS = (
    ("ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME"),
    ("ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME"),
    ("ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME"),
    ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME"),
)

_OAUTH_PROVIDER_TYPES = {"github_copilot", "codex_oauth", "xai_oauth"}


def ccswitch_home() -> str:
    return os.path.join(os.path.expanduser("~"), _DEFAULT_CCSWITCH_DIR)


def default_ccswitch_db_path() -> str:
    override = os.environ.get("FLEXGATE_CCSWITCH_DB", "").strip()
    if override:
        return override
    return os.path.join(ccswitch_home(), _DB_FILENAME)


def legacy_ccswitch_config_path() -> str:
    return os.path.join(ccswitch_home(), _LEGACY_FILENAME)


def _expand_model_variants(raw_ids: Iterable[str]) -> list[str]:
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


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _parse_jsonish(value: object) -> object:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:
            return {}
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except Exception:
            return {}
        if isinstance(parsed, str):
            try:
                return json.loads(parsed)
            except Exception:
                return {}
        return parsed
    return {}


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def _first_string(*values: object) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _settings_env(settings_config: dict) -> dict:
    env = settings_config.get("env")
    if isinstance(env, dict):
        return env
    nested = settings_config.get("settingsConfig")
    if isinstance(nested, dict):
        env = nested.get("env")
        if isinstance(env, dict):
            return env
    if any(str(key).startswith("ANTHROPIC_") for key in settings_config):
        return settings_config
    return {}


def _collect_model_ids(container: object) -> list[str]:
    out: list[str] = []
    if isinstance(container, str):
        if container.strip():
            out.append(container.strip())
    elif isinstance(container, list):
        for item in container:
            if isinstance(item, str):
                if item.strip():
                    out.append(item.strip())
            elif isinstance(item, dict):
                for key in ("id", "model", "model_id", "modelId", "value"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        out.append(val.strip())
                        break
    elif isinstance(container, dict):
        for key in ("id", "model", "model_id", "modelId", "value"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                out.append(val.strip())
                break
    return out


def _extract_models(env: dict, settings_config: dict, meta: dict) -> list[str]:
    raw: list[str] = []
    raw.extend(_collect_model_ids(env.get("ANTHROPIC_MODEL")))
    for model_key, name_key in _TIER_MODEL_PAIRS:
        val = env.get(model_key)
        if not (isinstance(val, str) and val.strip()):
            val = env.get(name_key)
        raw.extend(_collect_model_ids(val))
    raw.extend(_collect_model_ids(env.get("ANTHROPIC_SMALL_FAST_MODEL")))
    for container in (meta, settings_config):
        for key in ("models", "modelList", "model_list", "modelIds", "model_ids"):
            raw.extend(_collect_model_ids(container.get(key)))
    return _expand_model_variants(raw)


def _extract_keys(env: dict, settings_config: dict) -> list[str]:
    keys: list[str] = []
    for env_key in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
        val = env.get(env_key)
        if isinstance(val, str):
            val = val.strip()
            if val and val not in keys:
                keys.append(val)
    if not keys:
        for key in ("apiKey", "api_key", "auth_token"):
            val = settings_config.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in keys:
                keys.append(val.strip())
    return keys


def mask_key(key: str) -> str:
    key = str(key or "")
    if len(key) <= 8:
        return "***"
    return key[:4] + "***" + key[-4:]


def _raw_provider_keys(provider_raw: dict) -> list:
    raw_keys = provider_raw.get("api_keys")
    if raw_keys is None and provider_raw.get("api_key"):
        raw_keys = [provider_raw.get("api_key")] + list(provider_raw.get("fallback_keys") or [])
    out: list = []
    for item in raw_keys or []:
        if isinstance(item, str) and item:
            out.append(item)
        elif isinstance(item, dict) and item.get("key"):
            out.append(item)
    return out


def _normalize_key_entries_for_fp(keys: Iterable) -> list[dict]:
    out: list[dict] = []
    for item in keys:
        if isinstance(item, str):
            out.append({"key": item})
        elif isinstance(item, dict):
            entry = {"key": str(item.get("key", ""))}
            for key in sorted(item.keys()):
                if key == "key":
                    continue
                val = item[key]
                if val not in (None, "", [], {}, False):
                    entry[key] = val
            out.append(entry)
    return out


def _fingerprint(base_url: str, wire: str, keys: Iterable, models: list[str]) -> str:
    payload = {
        "base_url": str(base_url or "").strip().rstrip("/"),
        "wire": str(wire or ""),
        "api_keys": _normalize_key_entries_for_fp(keys),
        "available_models": [str(m).strip() for m in models],
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def flexgate_provider_fingerprint(provider_raw: dict) -> str:
    base_url = str(provider_raw.get("base_url") or "").strip().rstrip("/")
    wire = str(provider_raw.get("wire") or "anthropic")
    keys = _raw_provider_keys(provider_raw)
    models = [str(m).strip() for m in (provider_raw.get("available_models") or []) if str(m).strip()]
    return _fingerprint(base_url, wire, keys, models)


def _source_fingerprint(record: dict) -> str:
    return _fingerprint(
        str(record.get("base_url") or ""),
        str(record.get("wire") or record.get("api_format") or "anthropic"),
        list(record.get("api_keys") or []),
        list(record.get("models") or []),
    )


def _provider_slug(name: object, source_id: object) -> str:
    raw_name = str(name or "").strip()
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw_name).strip("-._").lower()
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        slug = re.sub(r"[^A-Za-z0-9]+", "", str(source_id or ""))[:8].lower() or "provider"
    return "ccs-" + slug


def _normalize_record(
    row: dict,
    endpoints: list[str] | None = None,
    fallback_index: int = 0,
) -> dict:
    source_id = str(row.get("id") or "").strip() or f"row-{fallback_index + 1}"
    name = str(row.get("name") or "").strip() or source_id
    settings_config = _as_dict(_parse_jsonish(row.get("settings_config")))
    meta = _as_dict(_parse_jsonish(row.get("meta")))
    env = _settings_env(settings_config)
    endpoints = [str(u).strip().rstrip("/") for u in (endpoints or []) if isinstance(u, str) and str(u).strip()]

    base_url = _first_string(
        env.get("ANTHROPIC_BASE_URL"),
        settings_config.get("base_url"),
        settings_config.get("baseUrl"),
        endpoints[0] if endpoints else "",
    ).rstrip("/")
    keys = _extract_keys(env, settings_config)
    api_format = _first_string(
        meta.get("apiFormat"),
        meta.get("api_format"),
        settings_config.get("apiFormat"),
        settings_config.get("api_format"),
        "anthropic",
    ).lower() or "anthropic"
    wire = _API_FORMAT_WIRE.get(api_format)
    models = _extract_models(env, settings_config, meta)
    provider_type = _first_string(row.get("provider_type"), meta.get("providerType"))
    oauth = _as_bool(meta.get("requiresOAuth")) or provider_type in _OAUTH_PROVIDER_TYPES
    endpoint_list: list[str] = []
    for url in endpoints:
        if url and url not in endpoint_list:
            endpoint_list.append(url)
    if base_url and base_url not in endpoint_list:
        endpoint_list.insert(0, base_url)

    sort_index_raw = row.get("sort_index")
    sort_index: int | None
    if isinstance(sort_index_raw, int):
        sort_index = sort_index_raw
    elif isinstance(sort_index_raw, str) and sort_index_raw.strip().lstrip("-").isdigit():
        sort_index = int(sort_index_raw.strip())
    else:
        sort_index = None

    record = {
        "id": source_id,
        "name": name,
        "category": str(row.get("category") or "").strip(),
        "is_current": _as_bool(row.get("is_current")),
        "notes": str(row.get("notes") or "").strip(),
        "base_url": base_url,
        "api_keys": keys,
        "models": models,
        "api_format": api_format,
        "wire": wire,
        "oauth": oauth,
        "provider_type": provider_type,
        "endpoints": endpoint_list,
        "sort_index": sort_index,
    }
    record["source_fingerprint"] = _source_fingerprint(record)
    return record


def _open_readonly_sqlite(path: str) -> sqlite3.Connection:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
    except Exception:
        pass
    return conn


def _read_sqlite_providers(path: str) -> tuple[int | None, list[dict]]:
    conn = _open_readonly_sqlite(path)
    try:
        try:
            schema_version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        except Exception:
            schema_version = None
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "providers" not in tables:
            raise RuntimeError("providers table not found (unsupported cc-switch schema)")
        cols = [str(row[1]) for row in conn.execute("PRAGMA table_info(providers)")]
        colset = set(cols)

        def col_expr(name: str) -> str:
            return f'"{name}"' if name in colset else f"NULL AS \"{name}\""

        id_expr = '"id"' if "id" in colset else 'rowid AS "id"'
        select_parts = [
            id_expr,
            col_expr("app_type"),
            col_expr("name"),
            col_expr("settings_config"),
            col_expr("category"),
            col_expr("sort_index"),
            col_expr("notes"),
            col_expr("meta"),
            col_expr("is_current"),
            col_expr("provider_type"),
        ]
        order = ""
        if "sort_index" in colset and "name" in colset:
            order = ' ORDER BY "sort_index", "name"'
        rows = conn.execute(f"SELECT {', '.join(select_parts)} FROM providers{order}").fetchall()

        endpoints_map: dict[str, list[str]] = {}
        if "provider_endpoints" in tables:
            try:
                ecols = {
                    str(row[1])
                    for row in conn.execute("PRAGMA table_info(provider_endpoints)")
                }
                if "provider_id" in ecols and "url" in ecols:
                    has_app = "app_type" in ecols
                    query = 'SELECT "provider_id", "url"' + (', "app_type"' if has_app else "") + " FROM provider_endpoints"
                    for erow in conn.execute(query).fetchall():
                        if has_app and erow[2] not in (None, "", "claude"):
                            continue
                        pid = str(erow[0] or "").strip()
                        url = str(erow[1] or "").strip()
                        if pid and url:
                            endpoints_map.setdefault(pid, []).append(url)
            except Exception:
                endpoints_map = {}

        has_app_type = "app_type" in colset
        records: list[dict] = []
        seen_ids: set[str] = set()
        for index, row in enumerate(rows):
            data = dict(row)
            if has_app_type:
                app_type = str(data.get("app_type") or "").strip().lower()
                if app_type not in ("", "claude"):
                    continue
            record = _normalize_record(data, endpoints_map.get(str(data.get("id") or ""), []), index)
            if record["id"] in seen_ids:
                record["id"] = f"{record['id']}-{index}"
            seen_ids.add(record["id"])
            records.append(record)
        return schema_version, records
    finally:
        conn.close()


def _record_from_legacy_provider(
    provider_id: str,
    payload: dict,
    *,
    current_id: str | None,
    index: int,
) -> dict:
    row = {
        "id": provider_id,
        "app_type": str(payload.get("app_type") or payload.get("appType") or "claude"),
        "name": payload.get("name") or provider_id,
        "settings_config": payload.get("settingsConfig") or payload.get("settings_config") or payload.get("settings") or {},
        "category": payload.get("category"),
        "sort_index": payload.get("sortIndex") if isinstance(payload.get("sortIndex"), int) else None,
        "notes": payload.get("notes"),
        "meta": payload.get("meta"),
        "is_current": provider_id == current_id or _as_bool(payload.get("isCurrent")),
        "provider_type": payload.get("providerType") or payload.get("provider_type"),
    }
    return _normalize_record(row, [], index)


def _providers_from_legacy_payload(data: object) -> list[dict]:
    if not isinstance(data, dict):
        return []
    root = _as_dict(data.get("providers"))
    claude_node = _as_dict(root.get("claude"))
    if isinstance(claude_node.get("providers"), dict):
        current = claude_node.get("current") if isinstance(claude_node.get("current"), str) else None
        out: list[dict] = []
        for index, (pid, payload) in enumerate(claude_node["providers"].items()):
            if isinstance(payload, dict):
                out.append(_record_from_legacy_provider(str(pid), payload, current_id=current, index=index))
        return out
    if isinstance(root.get("providers"), dict):
        current = root.get("current") if isinstance(root.get("current"), str) else None
        out = []
        for index, (pid, payload) in enumerate(root["providers"].items()):
            if isinstance(payload, dict):
                app = str(payload.get("app_type") or payload.get("appType") or "claude").lower()
                if app in ("", "claude"):
                    out.append(_record_from_legacy_provider(str(pid), payload, current_id=current, index=index))
        return out
    if isinstance(data.get("claude"), dict) and isinstance(data["claude"].get("providers"), dict):
        node = data["claude"]
        current = node.get("current") if isinstance(node.get("current"), str) else None
        return [
            _record_from_legacy_provider(str(pid), payload, current_id=current, index=index)
            for index, (pid, payload) in enumerate(node["providers"].items())
            if isinstance(payload, dict)
        ]
    return []


def load_ccswitch_source(db_path: str | None = None) -> dict:
    """Read cc-switch's Claude providers without modifying its storage."""
    path = db_path or default_ccswitch_db_path()
    meta: dict = {
        "path": path,
        "exists": os.path.exists(path),
        "format": "none",
        "schema_version": None,
        "provider_count": 0,
        "warnings": [],
        "error": None,
    }
    if not os.path.exists(path):
        legacy_path = legacy_ccswitch_config_path()
        if os.path.exists(legacy_path) and os.path.abspath(legacy_path) != os.path.abspath(path):
            try:
                with open(legacy_path, encoding="utf-8") as f:
                    data = json.load(f)
                records = _providers_from_legacy_payload(data)
                meta.update({
                    "path": legacy_path,
                    "exists": True,
                    "format": "json",
                    "provider_count": len(records),
                    "warnings": ["legacy_json"],
                })
                return {"meta": meta, "providers": records}
            except Exception as exc:
                meta["error"] = f"legacy config.json: {type(exc).__name__}: {exc}"
        meta["warnings"].append("db_not_found")
        return {"meta": meta, "providers": []}

    try:
        head = b""
        with open(path, "rb") as f:
            head = f.read(16)
        if head.startswith(b"SQLite format 3\x00"):
            schema_version, records = _read_sqlite_providers(path)
            meta.update({
                "format": "sqlite",
                "schema_version": schema_version,
                "provider_count": len(records),
            })
            return {"meta": meta, "providers": records}
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        records = _providers_from_legacy_payload(data)
        if not records:
            meta["warnings"].append("legacy_format_unknown")
        meta.update({"format": "json", "provider_count": len(records)})
        return {"meta": meta, "providers": records}
    except Exception as exc:
        meta["error"] = f"{type(exc).__name__}: {exc}"
        return {"meta": meta, "providers": []}


def _invalid_reason(record: dict) -> str | None:
    base_url = str(record.get("base_url") or "").strip()
    if not base_url:
        return "no_base_url"
    if not base_url.startswith(("http://", "https://")):
        return "invalid_base_url"
    if record.get("wire") is None:
        return "unsupported_api_format"
    if not record.get("api_keys"):
        return "no_api_key"
    return None


def _target_names(records: list[dict]) -> tuple[list[dict], dict[str, str]]:
    def sort_key(rec: dict) -> tuple:
        sort_index = rec.get("sort_index")
        return (
            sort_index if isinstance(sort_index, int) else 10**9,
            str(rec.get("name") or "").lower(),
            str(rec.get("id") or ""),
        )

    ordered = sorted(records, key=sort_key)
    used: dict[str, str] = {}
    names: dict[str, str] = {}
    for rec in ordered:
        source_id = str(rec.get("id") or "")
        base = _provider_slug(rec.get("name"), source_id)
        target = base
        if target in used and used[target] != source_id:
            suffix = re.sub(r"[^A-Za-z0-9]+", "", source_id)[:8].lower() or "dup"
            target = f"{base}-{suffix}"
            counter = 2
            while target in used and used[target] != source_id:
                target = f"{base}-{suffix}-{counter}"
                counter += 1
        used[target] = source_id
        names[source_id] = target
    return ordered, names


def plan_ccswitch_import(config_raw: dict, managed: dict, source: dict) -> dict:
    """Build the preview plus internal source records needed to apply it."""
    records = list(source.get("providers") or [])
    ordered, target_names = _target_names(records)
    current_providers = _as_dict(config_raw.get("providers")) if isinstance(config_raw, dict) else {}
    managed = managed if isinstance(managed, dict) else {}
    public_items: list[dict] = []
    raw_by_id: dict[str, dict] = {}

    for rec in ordered:
        source_id = str(rec["id"])
        target = target_names[source_id]
        invalid = _invalid_reason(rec)
        existing = current_providers.get(target)
        status = "invalid"
        reason_code = invalid or ""
        reason_detail = ""

        if invalid == "unsupported_api_format":
            status = "unsupported"
            reason_code = "unsupported_api_format"
            reason_detail = str(rec.get("api_format") or "")
        elif invalid:
            status = "invalid"
            reason_code = invalid
        elif not isinstance(existing, dict):
            status = "new"
            reason_code = ""
        else:
            owned = managed.get(target)
            if not isinstance(owned, dict):
                status = "conflict"
                reason_code = "conflict_manual_provider"
                reason_detail = target
            elif str(owned.get("source_id") or "") != source_id:
                status = "conflict"
                reason_code = "conflict_source_mismatch"
                reason_detail = str(owned.get("source_id") or "")
            else:
                current_fp = flexgate_provider_fingerprint(existing)
                if current_fp != owned.get("flexgate_fingerprint"):
                    status = "modified"
                    reason_code = "modified_in_flexgate"
                    reason_detail = target
                elif owned.get("source_fingerprint") == rec.get("source_fingerprint"):
                    status = "same"
                    reason_code = "identical"
                else:
                    status = "update"
                    reason_code = "source_changed"

        warnings: list[str] = []
        if not rec.get("models"):
            warnings.append("no_model_hints")
        if rec.get("oauth"):
            warnings.append("oauth_provider")

        importable = status in ("new", "update")
        public_items.append({
            "id": source_id,
            "name": rec.get("name") or source_id,
            "category": rec.get("category") or "",
            "is_current": bool(rec.get("is_current")),
            "target_name": target,
            "base_url": rec.get("base_url") or "",
            "wire": rec.get("wire") or "",
            "api_format": rec.get("api_format") or "",
            "api_keys_masked": [mask_key(k) for k in rec.get("api_keys") or []],
            "key_count": len(rec.get("api_keys") or []),
            "models": list(rec.get("models") or []),
            "endpoints": list(rec.get("endpoints") or []),
            "status": status,
            "reason_code": reason_code,
            "reason_detail": reason_detail,
            "warnings": warnings,
            "importable": importable,
            "selected_by_default": importable,
        })
        raw_by_id[source_id] = rec

    counts = {key: 0 for key in ("new", "update", "same", "modified", "conflict", "unsupported", "invalid")}
    for item in public_items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {
        "source": source.get("meta") or {},
        "items": public_items,
        "counts": counts,
        "raw": raw_by_id,
    }


def flexgate_provider_from_record(record: dict) -> dict:
    provider: dict = {
        "base_url": str(record.get("base_url") or "").strip().rstrip("/"),
        "api_keys": [str(k) for k in (record.get("api_keys") or []) if str(k)],
        "available_models": [str(m) for m in (record.get("models") or []) if str(m)],
    }
    if record.get("wire") == "responses":
        provider["wire"] = "responses"
    return provider
