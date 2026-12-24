"""Per-provider usage / quota inspection.

Every provider platform exposes a different way to check remaining quota
(and some expose none at all). This module maps a provider's base_url —
and, for GLM plans, the key entry's team fields — to a known adapter and
queries it with the provider's own API key:

* MiniMax   → GET {origin}/v1/api/openplatform/coding_plan/remains
              (officially documented token-plan endpoint; reports per-quota
              entries — we keep only the "general" text-model one, where
              counts are usually 0/0 and usage shows up in
              *_remaining_percent fields instead)
* Kimi Code → GET {base}/v1/usages
              (undocumented endpoint used by Kimi Code CLI's /usage;
              returns 5-hour window and monthly code/total quotas under
              ``usages``; weekly quota was removed by Kimi, so the monthly
              window is normalized into the long-cycle ``weekly`` slot with
              label ``"monthly"``; legacy weekly ``usage`` payloads are
              still supported as a fallback)
* GLM plans → z.ai (api.z.ai) and zhipu (open.bigmodel.cn) share one
              account system — the same keys work on both endpoints, so
              the adapter is picked per key entry:
              - personal coding-plan key (entry has no organization/
                project) → GET {origin}/api/monitor/usage/quota/limit
                (undocumented but used by z.ai's own coding plugin;
                served by both endpoints)
              - team key (entry sets organization/project) → the same
                endpoint with ?type=2 plus bigmodel-organization/
                bigmodel-project headers, and the team subscription
                detail for the plan name/expiry (also served by both
                endpoints)
* LiteLLM   → GET {origin}/key/info   (e.g. USTC api.llm.ustc.edu.cn)
* DeepSeek  → GET {origin}/user/balance
              (officially documented endpoint; reports the prepaid
              pay-as-you-go balance — topped-up plus granted — per
              currency. A balance is not a windowed quota, so there are
              no 5h/weekly windows; the total per currency is normalized
              into ``QuotaInfo.balance`` and shown in the unified summary)
* OpenAI    → GET {base}/organization/costs and /organization/spend_limit
              (official organization endpoints, authenticated by the key
              entry's optional Admin API ``admin_key``; reports organization
              month-to-date costs and remaining monthly hard spend limit.
              The inference key itself is never sent to these endpoints)
* anything else (e.g. Xiaomi MiMo, which has no key-based usage API, or
  OpenAI keys without ``admin_key``) → minimal probe using the provider's
  wire protocol: input "hi", max_tokens=128 for Anthropic Messages or
  max_output_tokens=128 for OpenAI Responses, verifying the key can serve
  requests. ``flexgate usage`` skips these probe-only keys by default
  (``include_probe=False``) and only probes them with ``--force``;
  ``flexgate status`` and ``include_probe=True`` still probe them.

Alongside the human-readable ``lines``, every adapter fills a normalized
``QuotaInfo`` (plan name + 5-hour/weekly ``WindowQuota`` with remaining
percent, used/total text and reset epoch, plus ``balance`` for prepaid credit
and ``summary`` for non-windowed provider data) so the CLI can render one
unified summary and ``--json``
consumers get structured fields. Data a platform did not report
(the "?" cases) stays None: an unknown balance is displayed as 0% and an
unknown reset time means no countdown is active.

A key listed under several providers (typically a ``wire: responses``
provider next to its Anthropic-wire twin) is queried once and reported
under a single owner — see ``_owner_plan`` / ``duplicate_providers``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlencode, urlparse

import httpx

from flexgate.upstream_proxy import (
    close_upstream_proxy_clients,
    get_upstream_client,
    selected_upstream_proxy,
)
from flexgate.config import (
    FLEXGATE_HOME,
    ApiKey,
    GatewayConfig,
    ProviderConfig,
    is_placeholder_key,
)

logger = logging.getLogger("flexgate.usage")

# Minimal probe spec: input "hi", cap output at 128 tokens.
_PROBE_INPUT = "hi"
_PROBE_MAX_TOKENS = 128

# Keys whose usage check hard-failed are cached here and skipped by default
# until 'flexgate usage --force' rechecks them.
USAGE_CACHE_FILE = os.path.join(FLEXGATE_HOME, "usage-cache.json")
FORCE_HINT = "recheck with: flexgate usage --force"


@dataclass
class WindowQuota:
    """One quota window (5-hour, weekly or monthly), normalized across platforms.

    ``remaining_percent`` / ``reset_epoch`` stay None when the platform did
    not report them (displayed as 0% / "no countdown"; null in JSON).
    ``unlimited`` is True when the window has no cap (e.g. MiniMax
    ``current_weekly_status == 3`` or ``unlimited_weekly: true`` in config).
    ``label`` overrides the long-cycle label in summaries when a platform's
    long cycle is not weekly (Kimi monthly quotas set it to ``"monthly"``).
    """

    remaining_percent: float | None = None
    reset_epoch: float | None = None  # epoch seconds
    window_hours: float | None = None  # e.g. 5.0 for a 5-hour window
    used_text: str | None = None  # used/total text, e.g. "1513/35000 credits"
    unlimited: bool = False
    label: str | None = None


@dataclass
class QuotaInfo:
    plan: str | None = None
    five_hour: WindowQuota | None = None
    weekly: WindowQuota | None = None
    # Pay-as-you-go balance text (e.g. "489.61 CNY") — DeepSeek-style prepaid
    # credit, not a windowed quota; shown in the unified summary next to the
    # key instead of the method name.
    balance: str | None = None
    # Short provider-specific summary for non-windowed data, such as OpenAI's
    # organization month-to-date spend and remaining hard spend limit.
    summary: str | None = None


@dataclass
class UsageResult:
    provider: str
    key_label: str  # e.g. "key #1 (sk-c***wxyz)"
    method: str  # how the information was obtained
    ok: bool
    lines: list[str] = field(default_factory=list)
    skipped: bool = False  # served from the failure cache, not queried now
    adapter_error: str | None = None  # adapter failed but the probe recovered
    quota: QuotaInfo | None = None  # normalized plan/window data (None for probe/cache results)
    index: int = 0  # 0-based position within the provider's key list
    masked_key: str = ""
    note: str = ""


def _mask_key(key: str) -> str:
    if len(key) <= 8:
        return "***"
    return key[:4] + "***" + key[-4:]


def _key_label(index: int, key: str, note: str) -> str:
    label = f"key #{index + 1} ({_mask_key(key)})"
    if note:
        label += f" [{note}]"
    return label


# ── failure cache ────────────────────────────────────────────────────


def _fingerprint(base_url: str, key: str) -> str:
    """Stable identity for one key on one upstream endpoint — the cache
    never stores key material. Scoped by base_url so the same key listed
    under two providers (e.g. zai and zhipu, which share an account
    system) keeps separate cache entries."""
    return hashlib.sha256(f"{base_url}|{key}".encode()).hexdigest()[:16]


def _load_fail_cache() -> dict[str, dict]:
    try:
        with open(USAGE_CACHE_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    return dict(entries) if isinstance(entries, dict) else {}


def _save_fail_cache(entries: dict[str, dict]) -> None:
    tmp = USAGE_CACHE_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump({"entries": entries}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, USAGE_CACHE_FILE)
    except OSError:
        logger.debug("could not write usage cache", exc_info=True)


def _fmt_age(iso: str) -> str:
    try:
        then = datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return "?"
    secs = max(0, (datetime.now() - then).total_seconds())
    if secs < 60:
        return f"{secs:.0f}s"
    if secs < 3600:
        return f"{secs / 60:.0f}m"
    if secs < 86400:
        return f"{secs / 3600:.0f}h"
    return f"{secs / 86400:.0f}d"


def _origin(base_url: str) -> str:
    parts = urlparse(base_url)
    return f"{parts.scheme}://{parts.netloc}"


def _fmt_epoch_ms(value: int | float | None) -> str:
    if not value:
        return "?"
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(value) / 1000))
    except (ValueError, OverflowError, OSError):
        return "?"


def _fmt_epoch_s(value) -> str:
    if not value:
        return "?"
    try:
        if isinstance(value, str):
            # LiteLLM returns ISO timestamps for budget_reset_at
            return value.replace("T", " ")[:16]
        return time.strftime("%m-%d %H:%M", time.localtime(float(value)))
    except (ValueError, OverflowError, OSError):
        return "?"


def _fmt_iso(value) -> str:
    """Format an ISO-8601 timestamp (e.g. Kimi's resetTime) in local time."""
    if not value:
        return "?"
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        return "?"


def _clamp_pct(value) -> float | None:
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(100.0, pct))


def _remaining_from_used_pct(used_pct) -> float | None:
    """remaining% = 100 - used%, clamped; None when the platform reported none."""
    used = _clamp_pct(used_pct)
    return None if used is None else 100.0 - used


def _pct_from_counts(part, total) -> float | None:
    """part/total as a percentage (both directions: used or remaining counts)."""
    try:
        total_f = float(total)
        part_f = float(part)
    except (TypeError, ValueError):
        return None
    if total_f <= 0:
        return None
    return max(0.0, min(100.0, part_f / total_f * 100.0))


def _used_text_from_remaining(remaining, total) -> str | None:
    """used/total text derived from a platform's remaining/total counts."""
    try:
        rem = float(remaining)
        tot = float(total)
    except (TypeError, ValueError):
        return None
    if tot <= 0 or not 0 <= rem <= tot:
        return None
    return f"{tot - rem:g}/{tot:g}"


def _epoch_ms(value) -> float | None:
    """Epoch milliseconds → epoch seconds; None when missing/invalid/zero."""
    if not value:
        return None
    try:
        secs = float(value) / 1000.0
    except (TypeError, ValueError):
        return None
    return secs if secs > 0 else None


def _epoch_from_iso(value) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


async def _get_json(
    client: httpx.AsyncClient, url: str, headers: dict[str, str], timeout: float
) -> tuple[dict | None, str | None]:
    """GET helper. Returns (json_dict, error_message)."""
    try:
        resp = await client.get(url, headers=headers, timeout=timeout)
    except httpx.TimeoutException:
        return None, f"timeout after {timeout:g}s"
    except httpx.HTTPError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code} — {resp.text[:200]}"
    try:
        data = resp.json()
    except ValueError:
        return None, "response is not JSON"
    if not isinstance(data, dict):
        return None, "unexpected response shape"
    return data, None


# ── platform adapters ───────────────────────────────────────────────


def _minimax_window(row: dict, prefix: str, reset: str, hours: float | None = None) -> WindowQuota:
    quota = WindowQuota(window_hours=hours, reset_epoch=_epoch_ms(row.get(reset)))
    quota.remaining_percent = _clamp_pct(row.get(f"{prefix}_remaining_percent"))
    # Despite its name, usage_count is the remaining count in the upstream JSON.
    try:
        total = float(row[f"{prefix}_total_count"])
        remaining = float(row[f"{prefix}_usage_count"])
    except (KeyError, TypeError, ValueError):
        return quota
    used_text = _used_text_from_remaining(remaining, total)
    if used_text is not None:
        quota.used_text = used_text
        if quota.remaining_percent is None:
            quota.remaining_percent = _pct_from_counts(remaining, total)
    return quota


async def _usage_minimax(
    client: httpx.AsyncClient, provider: ProviderConfig, entry: ApiKey, timeout: float
) -> tuple[list[str], QuotaInfo | None, str | None]:
    key = entry.key
    url = f"{_origin(provider.base_url)}/v1/api/openplatform/coding_plan/remains"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    data, err = await _get_json(client, url, headers, timeout)
    if err:
        return [], None, err
    base_resp = data.get("base_resp", {})
    if base_resp.get("status_code", 0) != 0:
        return [], None, f"platform error {base_resp.get('status_code')}: {base_resp.get('status_msg', '')}"
    # General is the current text pool. Older count-based plans call it MiniMax-M*.
    rows = {row.get("model_name"): row for row in data.get("model_remains", [])
            if isinstance(row, dict) and isinstance(row.get("model_name"), str)}
    row = rows.get("general") or rows.get("MiniMax-M*")
    quota = QuotaInfo()
    if row is None:
        return ["plan active (no text-model quota data)"], quota, None
    quota.five_hour = _minimax_window(row, "current_interval", "end_time", 5.0)
    quota.weekly = _minimax_window(row, "current_weekly", "weekly_end_time")
    # MiniMax reports current_weekly_status == 3 for accounts with unbounded
    # weekly quota (e.g. special plans that only cap the 5h window).
    if entry.unlimited_weekly is True or (
        entry.unlimited_weekly is None and row.get("current_weekly_status") == 3
    ):
        quota.weekly.unlimited = True
    parts = []
    for label, window, reset in (("5h window", quota.five_hour, "end_time"),
                                 ("weekly", quota.weekly, "weekly_end_time")):
        if window.unlimited:
            parts.append(f"{label} unlimited")
        elif window.remaining_percent is not None:
            used = f", used {window.used_text}" if window.used_text else ""
            parts.append(f"{label} remaining {window.remaining_percent:g}%{used} "
                         f"(reset {_fmt_epoch_ms(row.get(reset))})")
    return ["; ".join(parts) or "plan active (no text-model quota data)"], quota, None


async def _usage_glm_personal(
    client: httpx.AsyncClient, provider: ProviderConfig, entry: ApiKey, timeout: float
) -> tuple[list[str], QuotaInfo | None, str | None]:
    key = entry.key
    url = f"{_origin(provider.base_url)}/api/monitor/usage/quota/limit"
    headers = {"Authorization": key, "Content-Type": "application/json"}
    data, err = await _get_json(client, url, headers, timeout)
    if err:
        return [], None, err
    if not data.get("success", False):
        return [], None, f"platform error: {data.get('msg', 'unknown')}"
    payload = data.get("data", {}) or {}
    lines: list[str] = []
    quota = QuotaInfo(plan=payload.get("level") or None)
    for limit in payload.get("limits", []):
        if not isinstance(limit, dict):
            continue
        ltype = limit.get("type")
        if ltype == "TOKENS_LIMIT":
            # unit 3 = hours window, unit 6 = weekly window
            is_5h = limit.get("unit") == 3
            window = f"{limit.get('number', '?')}h" if is_5h else "weekly"
            lines.append(
                f"{window} window: {limit.get('percentage', '?')}% used "
                f"(reset {_fmt_epoch_ms(limit.get('nextResetTime'))})"
            )
            wq = WindowQuota(
                remaining_percent=_remaining_from_used_pct(limit.get("percentage")),
                reset_epoch=_epoch_ms(limit.get("nextResetTime")),
            )
            if is_5h:
                try:
                    wq.window_hours = float(limit.get("number"))
                except (TypeError, ValueError):
                    pass
                quota.five_hour = wq
            else:
                quota.weekly = wq
        elif ltype == "TIME_LIMIT":
            lines.append(f"tool calls (monthly): remaining {limit.get('remaining', '?')}/{limit.get('usage', '?')}")
    if quota.plan:
        lines.insert(0, f"plan: {quota.plan}")
    return lines or ["no quota data"], quota, None


def _glm_team_headers(entry: ApiKey) -> dict[str, str]:
    return {
        "Authorization": entry.key,
        "Content-Type": "application/json",
        "bigmodel-organization": entry.organization,
        "bigmodel-project": entry.project,
    }


async def _glm_team_detail(
    client: httpx.AsyncClient, provider: ProviderConfig, entry: ApiKey, timeout: float
) -> dict | None:
    """Best-effort team subscription detail (productName, expiry, auto-renew)."""
    url = f"{_origin(provider.base_url)}/api/biz/team/subscribe/product/querySubscribeDetail"
    data, err = await _get_json(client, url, _glm_team_headers(entry), timeout)
    if err or not data.get("success", False):
        return None
    detail = data.get("data") or {}
    return detail if detail.get("productName") else None


def _glm_team_plan_line(detail: dict) -> str:
    line = f"plan: {detail.get('productName')}"
    end = detail.get("subscribeEndTime")
    if end:
        line += f" (until {end}"
        if detail.get("autoRenew") == 0:
            line += ", auto-renew off"
        line += ")"
    return line


async def _usage_glm_team(
    client: httpx.AsyncClient, provider: ProviderConfig, entry: ApiKey, timeout: float
) -> tuple[list[str], QuotaInfo | None, str | None]:
    url = f"{_origin(provider.base_url)}/api/monitor/usage/quota/limit?type=2"
    data, err = await _get_json(client, url, _glm_team_headers(entry), timeout)
    if err:
        return [], None, err
    if not data.get("success", False):
        return [], None, f"platform error: {data.get('msg', 'unknown')}"
    payload = data.get("data", {}) or {}
    limits = payload.get("limits") or []
    if not limits:
        # type=2 answers success with empty limits when the key does not
        # belong to the configured organization/project.
        return [], None, "empty limits — key is not a member of the configured organization/project"
    lines: list[str] = []
    quota = QuotaInfo()
    detail = await _glm_team_detail(client, provider, entry, timeout)
    if detail:
        quota.plan = detail.get("productName")
        lines.append(_glm_team_plan_line(detail))
    for limit in limits:
        if not isinstance(limit, dict):
            continue
        # team plans are credit-metered; keep TOKENS_LIMIT handling anyway
        if limit.get("type") not in ("CREDIT_LIMIT", "TOKENS_LIMIT"):
            continue
        # unit 3 = N-hour rolling window, unit 6 = weekly window
        is_5h = limit.get("unit") == 3
        window = f"{limit.get('number', '?')}h" if is_5h else "weekly"
        lines.append(
            f"{window} window: used {limit.get('currentValue', '?')}/{limit.get('usage', '?')} "
            f"credits ({limit.get('percentage', '?')}%), reset {_fmt_epoch_ms(limit.get('nextResetTime'))}"
        )
        wq = WindowQuota(
            remaining_percent=_remaining_from_used_pct(limit.get("percentage")),
            reset_epoch=_epoch_ms(limit.get("nextResetTime")),
            used_text=f"{limit.get('currentValue', '?')}/{limit.get('usage', '?')} credits",
        )
        if is_5h:
            try:
                wq.window_hours = float(limit.get("number"))
            except (TypeError, ValueError):
                pass
            quota.five_hour = wq
        else:
            quota.weekly = wq
    return lines or ["no quota data"], quota, None


async def _usage_litellm(
    client: httpx.AsyncClient, provider: ProviderConfig, entry: ApiKey, timeout: float
) -> tuple[list[str], QuotaInfo | None, str | None]:
    key = entry.key
    url = f"{_origin(provider.base_url)}/key/info"
    headers = {"Authorization": f"Bearer {key}"}
    data, err = await _get_json(client, url, headers, timeout)
    if err:
        return [], None, err
    info = data.get("info", data)
    if not isinstance(info, dict):
        return [], None, "unexpected response shape"
    lines: list[str] = []
    spend = info.get("spend")
    max_budget = info.get("max_budget")
    if spend is not None:
        budget = f"${max_budget}" if max_budget else "no budget cap"
        reset = info.get("budget_reset_at")
        suffix = f", reset {_fmt_epoch_s(reset)}" if reset else ""
        lines.append(f"spend ${spend:.4f} / {budget}{suffix}")
    tpm, rpm = info.get("tpm_limit"), info.get("rpm_limit")
    if tpm or rpm:
        lines.append(f"limits: tpm={tpm or '-'} rpm={rpm or '-'}")
    if info.get("blocked"):
        lines.append("KEY IS BLOCKED")
    expires = info.get("expires")
    if expires:
        lines.append(f"expires {_fmt_epoch_s(expires)}")
    return lines or ["key valid (no quota fields exposed)"], None, None


async def _usage_deepseek(
    client: httpx.AsyncClient, provider: ProviderConfig, entry: ApiKey, timeout: float
) -> tuple[list[str], QuotaInfo | None, str | None]:
    key = entry.key
    url = f"{_origin(provider.base_url)}/user/balance"
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    data, err = await _get_json(client, url, headers, timeout)
    if err:
        return [], None, err
    lines: list[str] = []
    balances: list[str] = []
    if not data.get("is_available"):
        lines.append("NO balance available for API calls")
    for info in data.get("balance_infos", []):
        if not isinstance(info, dict):
            continue
        lines.append(
            f"balance {info.get('total_balance', '?')} {info.get('currency', '?')} "
            f"(topped-up {info.get('topped_up_balance', '?')}, "
            f"granted {info.get('granted_balance', '?')})"
        )
        balances.append(f"{info.get('total_balance', '?')} {info.get('currency', '?')}")
    quota = QuotaInfo(balance=" · ".join(balances)) if data.get("is_available") and balances else None
    return lines or ["no balance data"], quota, None


def _openai_month_start(now: float | None = None) -> int:
    current = datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(now, timezone.utc)
    return int(datetime(current.year, current.month, 1, tzinfo=timezone.utc).timestamp())


async def _usage_openai(
    client: httpx.AsyncClient, provider: ProviderConfig, entry: ApiKey, timeout: float
) -> tuple[list[str], QuotaInfo | None, str | None]:
    base = provider.base_url.rstrip("/")
    if not base.endswith("/v1"):
        base = f"{_origin(provider.base_url)}/v1"
    headers = {"Authorization": f"Bearer {entry.admin_key}", "Accept": "application/json"}
    now = time.time()
    query = urlencode({
        "start_time": _openai_month_start(now),
        "end_time": int(now) + 1,
        "bucket_width": "1d",
        "limit": 31,
    })
    data, err = await _get_json(client, f"{base}/organization/costs?{query}", headers, timeout)
    if err:
        return [], None, err

    spend: dict[str, float] = {}
    for bucket in data.get("data", []):
        if not isinstance(bucket, dict):
            continue
        for result in bucket.get("results", []):
            if not isinstance(result, dict):
                continue
            amount = result.get("amount") or {}
            try:
                value = float(amount.get("value"))
            except (TypeError, ValueError):
                continue
            currency = str(amount.get("currency") or "USD").upper()
            spend[currency] = spend.get(currency, 0.0) + value

    limit_data, limit_err = await _get_json(client, f"{base}/organization/spend_limit", headers, timeout)
    limit_currency = str((limit_data or {}).get("currency") or "USD").upper()
    currencies = sorted(set(spend) | ({limit_currency} if limit_data else set()))
    if not currencies:
        currencies = ["USD"]
    spend_text = " · ".join(f"{spend.get(currency, 0.0):.2f} {currency}" for currency in currencies)
    lines = [f"organization month-to-date spend: {spend_text}"]
    summary = [f"org monthly spend {spend_text}"]
    quota = QuotaInfo()

    if limit_data:
        try:
            limit_value = float(limit_data.get("threshold_amount")) / 100.0
        except (TypeError, ValueError):
            limit_value = None
        if limit_value is not None:
            enforcement = (limit_data.get("enforcement") or {}).get("status")
            suffix = f" ({enforcement})" if enforcement else ""
            lines.append(f"monthly hard spend limit: {limit_value:.2f} {limit_currency}{suffix}")
            remaining = max(0.0, limit_value - spend.get(limit_currency, 0.0))
            lines.append(f"remaining before hard limit: {remaining:.2f} {limit_currency}")
            summary.append(f"hard-limit remaining {remaining:.2f} {limit_currency}")
    elif limit_err and limit_err.startswith("HTTP 404"):
        lines.append("no organization hard spend limit configured")
        summary.append("no hard spend limit")
    elif limit_err:
        lines.append(f"organization hard spend limit unavailable: {limit_err}")

    quota.summary = " · ".join(summary)
    return lines, quota, None


def _remaining_from_used_ratio(value) -> float | None:
    """Kimi ``usages.*.used_ratio`` (0..1 used) → remaining percent (0..100)."""
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(100.0, (1.0 - ratio) * 100.0))


async def _usage_kimi(
    client: httpx.AsyncClient, provider: ProviderConfig, entry: ApiKey, timeout: float
) -> tuple[list[str], QuotaInfo | None, str | None]:
    key = entry.key
    base = provider.base_url.rstrip("/")
    url = f"{base}/usages" if base.endswith("/v1") else f"{base}/v1/usages"
    headers = {"Authorization": f"Bearer {key}"}
    data, err = await _get_json(client, url, headers, timeout)
    if err:
        return [], None, err
    lines: list[str] = []
    quota = QuotaInfo()
    level = ((data.get("user") or {}).get("membership") or {}).get("level")
    if level:
        quota.plan = str(level).removeprefix("LEVEL_").lower()
        lines.append(f"plan: {quota.plan}")

    usages = data.get("usages") if isinstance(data.get("usages"), dict) else {}
    short_windows: list[tuple[float, dict]] = []
    for limit in data.get("limits", []):
        if not isinstance(limit, dict):
            continue
        window = limit.get("window") or {}
        detail = limit.get("detail") or {}
        if window.get("timeUnit") != "TIME_UNIT_MINUTE":
            continue
        try:
            hours = int(window.get("duration")) / 60
            label = f"{int(window.get('duration')) // 60}h"
        except (TypeError, ValueError):
            hours = None
            label = "rate"
        lines.append(
            f"{label} window remaining {detail.get('remaining', '?')}/{detail.get('limit', '?')} "
            f"(reset {_fmt_iso(detail.get('resetTime'))})"
        )
        if hours is not None and hours <= 12:
            short_windows.append((hours, detail))

    limit_5h = usages.get("limit_5h")
    five_from_ratio = _remaining_from_used_ratio(
        limit_5h.get("used_ratio") if isinstance(limit_5h, dict) else None
    )
    if five_from_ratio is not None:
        detail = short_windows[-1][1] if short_windows else {}
        reset_iso = limit_5h.get("reset_time") or detail.get("resetTime")
        five_rem_text = _used_text_from_remaining(detail.get("remaining"), detail.get("limit"))
        quota.five_hour = WindowQuota(
            remaining_percent=five_from_ratio,
            reset_epoch=_epoch_from_iso(reset_iso),
            window_hours=5.0,
            used_text=five_rem_text,
        )
    elif short_windows:
        hours, detail = short_windows[-1]
        quota.five_hour = WindowQuota(
            remaining_percent=_pct_from_counts(detail.get("remaining"), detail.get("limit")),
            reset_epoch=_epoch_from_iso(detail.get("resetTime")),
            window_hours=hours,
            used_text=_used_text_from_remaining(detail.get("remaining"), detail.get("limit")),
        )

    monthly_candidates: list[WindowQuota] = []
    for field_key, name in (("limit_month_code", "code"), ("limit_month_total", "total")):
        item = usages.get(field_key)
        if not isinstance(item, dict):
            continue
        rem_pct = _remaining_from_used_ratio(item.get("used_ratio"))
        if rem_pct is None:
            continue
        reset_iso = item.get("reset_time")
        monthly_candidates.append(WindowQuota(
            remaining_percent=rem_pct,
            reset_epoch=_epoch_from_iso(reset_iso),
            label="monthly",
        ))
        lines.append(
            f"monthly ({name}) remaining {rem_pct:.2f}% "
            f"(reset {_fmt_iso(reset_iso)})"
        )
    if monthly_candidates:
        # Either cap can throttle Kimi Code when reached; the tighter one
        # governs long-cycle availability in the scheduler.
        quota.weekly = min(
            monthly_candidates,
            key=lambda w: w.remaining_percent if w.remaining_percent is not None else 101.0,
        )
    elif not usages:
        # Legacy response shape (no "usages" block): top-level "usage" was
        # the weekly quota. New responses always carry "usages" and their
        # top-level "usage" is no longer weekly — never map it to weekly.
        weekly = data.get("usage") or {}
        if weekly.get("limit"):
            lines.insert(0, (
                f"weekly remaining {weekly.get('remaining', '?')}/{weekly['limit']} "
                f"(reset {_fmt_iso(weekly.get('resetTime'))})"
            ))
            quota.weekly = WindowQuota(
                remaining_percent=_pct_from_counts(weekly.get("remaining"), weekly.get("limit")),
                reset_epoch=_epoch_from_iso(weekly.get("resetTime")),
                used_text=_used_text_from_remaining(weekly.get("remaining"), weekly.get("limit")),
            )
    parallel = (data.get("parallel") or {}).get("limit")
    if parallel:
        lines.append(f"parallel limit: {parallel}")
    return lines or ["key valid (no quota data)"], quota, None


# (url substring, adapter, method label). First match wins.
_ADAPTERS = [
    ("minimaxi.com", _usage_minimax, "MiniMax coding_plan API"),
    ("minimax.io", _usage_minimax, "MiniMax coding_plan API"),
    ("api.kimi.com", _usage_kimi, "Kimi Code usages API (unofficial)"),
    ("llm.ustc.edu.cn", _usage_litellm, "LiteLLM /key/info"),
    ("api.deepseek.com", _usage_deepseek, "DeepSeek balance API"),
    ("api.openai.com", _usage_openai, "OpenAI organization costs API (Admin key)"),
]

# GLM coding plans: z.ai and zhipu (bigmodel.cn) share one account system —
# the same keys serve both endpoints. (url substring, platform label)
_GLM_MARKERS = (("z.ai", "z.ai"), ("bigmodel.cn", "zhipu"))

# Platforms known to have NO key-based usage API — go straight to the probe.
_PROBE_ONLY_MARKERS = ("xiaomimimo.com",)


def _find_adapter(base_url: str, entry: ApiKey):
    """First matching adapter for a base_url. Returns (adapter, label).

    GLM keys (z.ai / bigmodel.cn) pick their adapter by key type: an entry
    with organization/project set is a *team* key and gets the team quota
    endpoint (?type=2 plus bigmodel-* headers); otherwise it is a personal
    coding-plan key and gets the personal quota endpoint, which both
    endpoints serve. OpenAI entries select the organization adapter only when
    an Admin API ``admin_key`` is configured; regular keys use the Responses
    availability probe directly.
    """
    for marker, adapter, label in _ADAPTERS:
        if marker in base_url:
            if adapter is _usage_openai and not entry.admin_key:
                return None, None
            return adapter, label
    for marker, platform in _GLM_MARKERS:
        if marker in base_url:
            if entry.organization and entry.project:
                return _usage_glm_team, f"{platform} team quota API (unofficial)"
            return _usage_glm_personal, f"{platform} coding-plan quota API (unofficial)"
    return None, None


def _key_has_adapter(provider: ProviderConfig, entry: ApiKey) -> bool:
    if any(marker in provider.base_url for marker in _PROBE_ONLY_MARKERS):
        return False
    adapter, _ = _find_adapter(provider.base_url, entry)
    return adapter is not None


def _selected_indices(
    config: GatewayConfig,
    provider: str | None = None,
    key_note: str | None = None,
    include_probe: bool = True,
) -> dict[str, set[int]]:
    """Indices eligible to query per in-scope provider, before deduplication."""
    selected: dict[str, set[int]] = {}
    for name, prov in config.providers.items():
        if provider is not None and name != provider:
            continue
        selected[name] = {
            index
            for index, entry in enumerate(prov.api_keys)
            if (key_note is None or entry.note == key_note)
            and (include_probe or _key_has_adapter(prov, entry))
        }
    return selected


def _owner_plan(
    config: GatewayConfig,
    selected: dict[str, set[int]] | None = None,
) -> tuple[dict[str, list[int]], dict[str, list[str]]]:
    """Give every key exactly one reporting provider.

    The same key is often listed under two providers — a native Responses
    provider next to its Anthropic-wire twin (zai-responses/zhipu,
    kimi-responses/kimi) — and both would query the same account and print the
    same quota. Ownership goes to the entry that can report real numbers: a
    provider with a usage adapter beats a probe-only one, an Anthropic-wire
    provider beats a Responses-wire one, then config order decides.

    When ``selected`` is given, deduplication is scoped to those providers and
    key indices only, so an explicitly selected provider/key is never dropped
    because an unselected provider owns the same key elsewhere.

    Returns ``(owned, duplicates)``: the key indices each provider must query,
    and for every provider the names of the providers already reporting the
    keys it does not own.
    """
    names = [name for name in config.providers if selected is None or name in selected]
    order = {name: i for i, name in enumerate(config.providers)}
    candidates: dict[str, list[tuple[tuple, str, int]]] = {}
    for name in names:
        provider = config.providers[name]
        for index, entry in enumerate(provider.api_keys):
            if selected is not None and index not in selected[name]:
                continue
            if is_placeholder_key(entry.key):
                continue  # local config state, never queried and never deduped
            priority = (
                0 if _key_has_adapter(provider, entry) else 1,
                0 if provider.wire != "responses" else 1,
                order[name],
                index,
            )
            candidates.setdefault(entry.key, []).append((priority, name, index))

    owner: dict[str, tuple[str, int]] = {}
    for key, entries in candidates.items():
        entries.sort()
        owner[key] = (entries[0][1], entries[0][2])

    owned: dict[str, list[int]] = {name: [] for name in names}
    covered: dict[str, set[str]] = {}
    for name in names:
        provider = config.providers[name]
        for index, entry in enumerate(provider.api_keys):
            if selected is not None and index not in selected[name]:
                continue
            if is_placeholder_key(entry.key):
                owned[name].append(index)
                continue
            holds = owner[entry.key]
            if holds == (name, index):
                owned[name].append(index)
            elif holds[0] != name:
                covered.setdefault(name, set()).add(holds[0])
    duplicates = {name: sorted(owners) for name, owners in covered.items()}
    return owned, duplicates


def duplicate_providers(
    config: GatewayConfig,
    *,
    provider: str | None = None,
    key_note: str | None = None,
    include_probe: bool = True,
) -> dict[str, list[str]]:
    """Providers whose keys are (partly) reported under another provider."""
    selected = _selected_indices(config, provider, key_note, include_probe)
    return _owner_plan(config, selected)[1]


def no_api_providers(
    config: GatewayConfig,
    *,
    provider: str | None = None,
    key_note: str | None = None,
    include_probe: bool = True,
) -> list[str]:
    """In-scope providers omitted because none of their matching keys has a
    usage API adapter (only relevant when ``include_probe`` is off)."""
    if include_probe:
        return []
    selected = _selected_indices(config, provider, key_note, include_probe)
    owned, duplicates = _owner_plan(config, selected)
    names: list[str] = []
    for name, prov in config.providers.items():
        if name not in selected or owned.get(name) or name in duplicates:
            continue
        if any(key_note is None or entry.note == key_note for entry in prov.api_keys):
            names.append(name)
    return names


async def _probe_chat(
    client: httpx.AsyncClient, provider: ProviderConfig, key: str, timeout: float
) -> tuple[list[str], str | None]:
    """Minimal availability probe using the provider's configured wire protocol."""
    client = await get_upstream_client(client, provider)
    model = provider.default_model or "claude-haiku-4-5"
    if provider.wire == "responses":
        url = f"{provider.base_url}/responses"
        headers = {
            "content-type": "application/json",
            "authorization": f"Bearer {key}",
        }
        body = {
            "model": model,
            "input": _PROBE_INPUT,
            "max_output_tokens": _PROBE_MAX_TOKENS,
            "store": False,
            "stream": False,
        }
    else:
        url = f"{provider.base_url}/v1/messages"
        headers = {
            "content-type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
        }
        body = {
            "model": model,
            "max_tokens": _PROBE_MAX_TOKENS,
            "messages": [{"role": "user", "content": _PROBE_INPUT}],
        }
    try:
        resp = await client.post(url, headers=headers, json=body, timeout=timeout)
    except httpx.TimeoutException:
        return [], f"timeout after {timeout:g}s"
    except httpx.HTTPError as exc:
        return [], f"{type(exc).__name__}: {exc}"
    if resp.status_code == 200:
        detail = ""
        try:
            usage = resp.json().get("usage", {})
            out = usage.get("output_tokens")
            if out is not None:
                detail = f" ({out} output tokens used)"
        except ValueError:
            pass
        return [f"key can serve {model}{detail}"], None
    return [], f"HTTP {resp.status_code} — {resp.text[:200]}"


async def check_key_usage(
    client: httpx.AsyncClient,
    provider: ProviderConfig,
    entry: ApiKey,
    index: int,
    timeout: float,
) -> UsageResult:
    """Check usage/availability of one key of one provider."""
    key = entry.key
    label = _key_label(index, key, entry.note)
    meta = {
        "index": index,
        "masked_key": _mask_key(key),
        "note": entry.note,
    }
    if is_placeholder_key(key):
        return UsageResult(provider.name, label, "-", False, ["api_key looks like a placeholder"], **meta)

    client = await get_upstream_client(client, provider)
    proxy_url = selected_upstream_proxy(provider)
    if any(marker in provider.base_url for marker in _PROBE_ONLY_MARKERS):
        adapter, method = None, None
    else:
        adapter, method = _find_adapter(provider.base_url, entry)
    if proxy_url and method:
        method = f"{method} via {proxy_url}"

    if adapter is not None:
        lines, quota, err = await adapter(client, provider, entry, timeout)
        if err is None:
            if quota is not None and entry.unlimited_weekly is True:
                if quota.weekly is None:
                    quota.weekly = WindowQuota(unlimited=True)
                else:
                    quota.weekly.unlimited = True
            return UsageResult(provider.name, label, method, True, lines, quota=quota, **meta)
        logger.debug("usage adapter %s failed for %s: %s; falling back to probe", method, provider.name, err)
        probe_lines, probe_err = await _probe_chat(client, provider, key, timeout)
        note = f"{method} failed ({err}); probe: "
        if probe_err is None:
            return UsageResult(
                provider.name, label, method, True, [note + probe_lines[0]],
                adapter_error=err, **meta,
            )
        return UsageResult(provider.name, label, method, False, [note + probe_err], **meta)

    lines, err = await _probe_chat(client, provider, key, timeout)
    if provider.wire == "responses":
        method = f'minimal responses probe ("{_PROBE_INPUT}", max_output_tokens={_PROBE_MAX_TOKENS})'
    else:
        method = f'minimal chat probe ("{_PROBE_INPUT}", max_tokens={_PROBE_MAX_TOKENS})'
    if proxy_url:
        method = f"{method} via {proxy_url}"
    if err is None:
        return UsageResult(provider.name, label, method, True, lines, **meta)
    return UsageResult(provider.name, label, method, False, [err], **meta)


async def _check_key_cached(
    client: httpx.AsyncClient,
    provider: ProviderConfig,
    entry: ApiKey,
    index: int,
    timeout: float,
    view: dict[str, dict],
    cache: dict[str, dict],
) -> tuple[UsageResult, bool]:
    """check_key_usage plus failure-cache bookkeeping.

    `view` holds the failed checks to skip on this run (empty when forced);
    `cache` is the live copy that gets written back. Any result carrying an
    error (hard failure, or adapter error recovered by the probe) is cached
    and skipped next time. Returns (result, cache_changed).
    """
    key = entry.key
    fp = _fingerprint(provider.base_url, key)
    hit = view.get(fp)
    if hit is not None:
        label = _key_label(index, key, entry.note)
        ok = bool(hit.get("ok"))
        lines = list(hit.get("lines") or [hit.get("error") or "unknown error"])
        age = _fmt_age(hit.get("failed_at", ""))
        method = f"cached ({age} ago)" if ok else f"cached failure ({age} ago)"
        return UsageResult(
            provider.name, label, method, ok, lines + [FORCE_HINT], skipped=True,
            index=index, masked_key=_mask_key(key), note=entry.note,
        ), False
    result = await check_key_usage(client, provider, entry, index, timeout)
    if is_placeholder_key(key):
        return result, False  # local config state, not a remote failure
    if result.ok and result.adapter_error is None:
        if fp in cache:
            del cache[fp]
            return result, True
        return result, False
    cache[fp] = {
        "provider": provider.name,
        "ok": result.ok,
        "lines": [line[:400] for line in result.lines][:4],
        "method": result.method,
        "failed_at": datetime.now().isoformat(timespec="seconds"),
    }
    return result, True


async def check_all_usage(
    config: GatewayConfig,
    timeout: float = 15.0,
    force: bool = False,
    *,
    include_probe: bool = True,
    provider: str | None = None,
    key_note: str | None = None,
) -> dict[str, list[UsageResult]]:
    """Query usage for matching keys concurrently.

    `provider` / `key_note` narrow the query to one provider and/or the keys
    with a given note; deduplication (`_owner_plan`) runs within that scope.
    When `include_probe` is False, keys without a usage API adapter are skipped
    rather than probed. A provider left with no indices is left out of the
    result entirely.

    Keys whose previous check hard-failed are served from the failure cache
    (marked `skipped`) unless `force` is set; the cache is updated afterwards.
    """
    results: dict[str, list[UsageResult]] = {}
    cache = _load_fail_cache()
    view: dict[str, dict] = {} if force else cache
    selected = _selected_indices(config, provider, key_note, include_probe)
    owned, _duplicates = _owner_plan(config, selected)
    async with httpx.AsyncClient() as client:
        tasks = []
        refs: list[tuple[str, int]] = []
        for name, provider in config.providers.items():
            indices = owned.get(name) or []
            if not indices:
                continue
            results[name] = []
            for index in indices:
                entry = provider.api_keys[index]
                tasks.append(_check_key_cached(client, provider, entry, index, timeout, view, cache))
                refs.append((name, index))
        try:
            done = await asyncio.gather(*tasks)
        finally:
            await close_upstream_proxy_clients()
    changed = False
    for (name, index), (result, touched) in zip(refs, done):
        results[name].append(result)
        changed = changed or touched
    if changed:
        _save_fail_cache(cache)
    return results


def run_usage_check(
    config: GatewayConfig,
    timeout: float = 15.0,
    force: bool = False,
    *,
    include_probe: bool = True,
    provider: str | None = None,
    key_note: str | None = None,
) -> dict[str, list[UsageResult]]:
    return asyncio.run(check_all_usage(
        config, timeout, force=force, include_probe=include_probe,
        provider=provider, key_note=key_note,
    ))


def result_to_dict(result: UsageResult, *, verbose: bool = False, now: float | None = None) -> dict:
    """One UsageResult as a JSON-ready dict.

    Semantics for missing platform data: an unknown remaining percent is
    reported as 0.0 (used_percent mirrors it as 100.0); an unknown reset
    time yields null (no countdown active).
    """
    now = time.time() if now is None else now

    def window(wq: WindowQuota | None) -> dict | None:
        if wq is None:
            return None
        pct = wq.remaining_percent if wq.remaining_percent is not None else 0.0
        out: dict = {
            "remaining_percent": round(pct, 1),
            "used_percent": round(100.0 - pct, 1),
            "remaining_seconds": (
                max(0, int(wq.reset_epoch - now)) if wq.reset_epoch is not None else None
            ),
            "reset_at": (
                datetime.fromtimestamp(wq.reset_epoch).astimezone().isoformat(timespec="seconds")
                if wq.reset_epoch is not None
                else None
            ),
        }
        if wq.window_hours is not None:
            out["window_hours"] = wq.window_hours
        if wq.used_text is not None:
            out["used"] = wq.used_text
        if wq.unlimited:
            out["unlimited"] = True
        if wq.label is not None:
            out["label"] = wq.label
        return out

    quota = result.quota
    long_cycle = window(quota.weekly) if quota else None
    is_monthly = bool(quota and quota.weekly and quota.weekly.label == "monthly")
    payload: dict = {
        "index": result.index + 1,
        "key": result.masked_key,
        "note": result.note or None,
        "ok": result.ok,
        "skipped": result.skipped,
        "method": result.method,
        "adapter_error": result.adapter_error,
        "plan": quota.plan if quota else None,
        "balance": quota.balance if quota else None,
        "summary": quota.summary if quota else None,
        "five_hour": window(quota.five_hour) if quota else None,
        "weekly": long_cycle,
        "monthly": long_cycle if is_monthly else None,
    }
    if verbose:
        payload["raw_lines"] = list(result.lines)
    return payload
