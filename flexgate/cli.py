from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import sys

import re

import time

try:
    import curses
except ImportError:  # pragma: no cover - curses is unavailable on some platforms
    curses = None  # type: ignore[assignment]

from flexgate.config import (
    ApiKey,
    GatewayConfig,
    PREFIX_STICKY_MODES,
    ProviderConfig,
    RouteConfig,
    SchedulingConfig,
    CURRENT_CONFIG_VERSION,
    DEFAULT_CONFIG_TEMPLATE,
    TIER_PATTERNS,
    _serialize_scheduling,
    get_default_config_path,
    ensure_home_dir,
    load_config,
    save_config,
)
from flexgate import __version__
from flexgate.main import run_server
from flexgate.ui import (
    FlexgateParser,
    bold as _bold,
    cyan as _cyan,
    dim as _dim,
    emit_json as _emit_json,
    err,
    green as _green,
    json_fail as _json_fail,
    ok as _ok,
    red as _red,
    yellow as _yellow,
)

PATTERN_TIERS = {v: k for k, v in TIER_PATTERNS.items()}


# ── --json flag and output helpers ─────────────────────────────────


def _add_json_flag(parser, help_text: str = "Output machine-readable JSON instead of human text") -> None:
    # default=SUPPRESS keeps a bare root-level `--json` intact when a
    # subparser (which shares the namespace) does not repeat the flag.
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=help_text)


def _wants_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False))


def _format_duration(seconds: float, style: str) -> str:
    """Countdown rendering: dhm ("4d 4h 23m"), hours ("52.1h") or minutes ("3125m")."""
    total = max(0, int(round(seconds)))
    if style == "minutes":
        return f"{total // 60}m"
    if style == "hours":
        return f"{total / 3600:.1f}h"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _now_str() -> str:
    """Local system time stamped on the first output line of usage/status."""
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_INTERVAL_PART_RE = re.compile(r"(\d+(?:\.\d+)?)([smhd])", re.IGNORECASE)
_INTERVAL_BARE_RE = re.compile(r"\d+(?:\.\d+)?")
_INTERVAL_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
MIN_USAGE_EVERY_SECONDS = 30.0


def _parse_every(value: str) -> float:
    """Parse `--every` intervals such as '30s', '30m' or '1h30m' (minimum 30s)."""
    text = value.strip()
    invalid = argparse.ArgumentTypeError(
        f"invalid interval '{value}' (expected e.g. 30s, 30m, 1h30m)"
    )
    if _INTERVAL_BARE_RE.fullmatch(text):
        total = float(text)
    else:
        total = 0.0
        pos = 0
        for match in _INTERVAL_PART_RE.finditer(text):
            if match.start() != pos:
                raise invalid
            total += float(match.group(1)) * _INTERVAL_UNITS[match.group(2).lower()]
            pos = match.end()
        if pos == 0 or pos != len(text):
            raise invalid
    if not math.isfinite(total) or total <= 0:
        raise invalid
    if total < MIN_USAGE_EVERY_SECONDS:
        raise argparse.ArgumentTypeError(
            f"--every interval must be at least 30s (got '{value}')"
        )
    return total

# ── run (foreground debugging) ─────────────────────────────────────

def _service_config_arg(args: argparse.Namespace) -> str | None:
    if getattr(args, "config_explicit", False):
        return args.config
    return None


def _active_routes(config: GatewayConfig) -> tuple[list[RouteConfig], str]:
    """Routes in effect right now (schedule window first, else defaults) + label."""
    from datetime import datetime

    now = datetime.now()
    now_minutes = now.hour * 60 + now.minute

    active_routes = None
    label = "default"

    for entry in config.schedule:
        s, e = entry.start_minutes, entry.end_minutes
        if s < e:
            active = s <= now_minutes < e
        elif s > e:
            active = now_minutes >= s or now_minutes < e
        else:
            active = True
        if active and entry.routes:
            active_routes = entry.routes
            label = entry.name or f"{s // 60:02d}:{s % 60:02d}-{e // 60:02d}:{e % 60:02d}"
            break

    if active_routes is None:
        active_routes = config.routes
    return active_routes, label


def _print_active_routes(config: GatewayConfig) -> None:
    active_routes, label = _active_routes(config)
    if not active_routes:
        return

    print("\n" + _bold("Routes") + _dim(f" ({label})"))
    _print_route_table(active_routes)


def _route_json(r: RouteConfig) -> dict:
    if r.targets:
        out: dict = {
            "pattern": r.pattern.pattern,
            "tier": PATTERN_TIERS.get(r.pattern.pattern),
            "targets": [
                {"provider": t.provider_name, "model": t.model, "weight": t.weight}
                for t in r.targets
            ],
        }
        if r.scheduling is not None:
            out["scheduling"] = _serialize_scheduling(r.scheduling)
        return out
    return {
        "pattern": r.pattern.pattern,
        "tier": PATTERN_TIERS.get(r.pattern.pattern),
        "provider": r.provider_name,
        "model": r.model,
        "preserve_model": r.preserve_model,
        "active_key": r.key_index + 1,
    }


def _routes_json(config: GatewayConfig, *, active: bool = True) -> list[dict]:
    routes, _label = _active_routes(config) if active else (config.routes, "default")
    return [_route_json(r) for r in routes]


def _provider_json(name: str, prov: ProviderConfig) -> dict:
    out: dict = {
        "name": name,
        "base_url": prov.base_url,
        "keys": [
            {
                "index": i + 1,
                "key": _mask_key(k.key),
                "note": k.note or None,
                "organization": k.organization or None,
                "project": k.project or None,
                "has_admin_key": bool(k.admin_key),
                "unlimited_weekly": k.unlimited_weekly,
                "five_hour_weight": k.five_hour_weight,
            }
            for i, k in enumerate(prov.api_keys)
        ],
        "models": list(prov.available_models),
        "use_proxy": prov.use_proxy,
    }
    if prov.scheduling is not None:
        out["scheduling"] = _serialize_scheduling(prov.scheduling)
    return out


def cmd_run(args: argparse.Namespace) -> None:
    run_server(args.config, args.port)


# ── status (providers / fallback / usage / routes) ─────────────────

def cmd_status(args: argparse.Namespace) -> None:
    config_path = args.config
    if not os.path.exists(config_path):
        message = f"Config not found: {config_path} — run 'flexgate config init' to create one."
        if _wants_json(args):
            _json_fail(message)
        err(message, 1)

    config = load_config(config_path)

    if _wants_json(args):
        _emit_json(_status_json_payload(config, config_path, args))
        return

    print(_bold(f"flexgate {__version__}") + _dim(f" · {_now_str()}"))
    print(f"  {_dim('config:')}  {os.path.abspath(config_path)}")
    print(f"  {_dim('server:')}  {_cyan(f'{config.server.host}:{config.server.port}')}")

    print("\n" + _bold("Providers"))
    for name, prov in config.providers.items():
        keys = prov.api_keys
        pad = " " * 16
        print(f"  {_bold(_cyan(name.ljust(16)))} {_dim(prov.base_url)}")
        key_info = f"{_yellow(_mask_key(keys[0].key))}"
        if keys[0].note:
            key_info += f" {_green('[' + keys[0].note + ']')}"
        if len(keys) > 1:
            key_info += _dim(f"  (+{len(keys) - 1} fallback key(s))")
        print(f"  {pad} {_dim('key:')} {key_info}")
        models = ", ".join(prov.available_models) if prov.available_models else _dim("(no models listed)")
        print(f"  {pad} {_dim('models:')} {models}")
        if prov.use_proxy:
            print(f"  {pad} {_dim('proxy:')} auto-detect")
        if len(keys) > 1:
            chain = _dim(" → ").join(
                f"#{i + 1} {_yellow(_mask_key(k.key))}" + (_green(f"[{k.note}]") if k.note else "")
                for i, k in enumerate(keys)
            )
            print(f"  {pad} {_dim('fallback:')} {chain}")

    _print_active_routes(config)

    if getattr(args, "no_usage", False):
        return

    _print_usage(
        config,
        getattr(args, "usage_timeout", 15.0),
        verbose=getattr(args, "verbose", False),
        time_format=getattr(args, "time_format", "dhm"),
    )


def _status_json_payload(config: GatewayConfig, config_path: str, args: argparse.Namespace) -> dict:
    payload: dict = {
        "ok": True,
        "version": __version__,
        "config": os.path.abspath(config_path),
        "server": {"host": config.server.host, "port": config.server.port},
        "providers": [_provider_json(name, prov) for name, prov in config.providers.items()],
        "routes": _routes_json(config),
    }
    if not getattr(args, "no_usage", False):
        from flexgate.usage import duplicate_providers, run_usage_check

        timeout = getattr(args, "usage_timeout", 15.0)
        usage = run_usage_check(config, timeout=timeout)
        payload["usage"] = _usage_section_json(
            usage, timeout,
            verbose=getattr(args, "verbose", False),
            duplicates=duplicate_providers(config),
        )
    return payload


def _validate_usage_filter(
    config: GatewayConfig, provider_name: str | None, key_note: str | None
) -> None:
    if key_note is not None and provider_name is None:
        raise ValueError(
            "--key requires --provider (e.g. flexgate usage --provider xxx --key note-name)"
        )
    if provider_name is not None and provider_name not in config.providers:
        available = ", ".join(config.providers) or "(none configured)"
        raise ValueError(
            f"Unknown provider '{provider_name}'. Available providers: {available}"
        )
    if key_note is not None:
        keys = config.providers[provider_name].api_keys
        if not any(entry.note == key_note for entry in keys):
            notes = [entry.note for entry in keys if entry.note]
            known = ", ".join(notes) or "(none of this provider's keys have notes)"
            raise ValueError(
                f"Provider '{provider_name}' has no key with note '{key_note}'. Key notes: {known}"
            )


def cmd_usage(args: argparse.Namespace) -> None:
    config_path = args.config
    if not os.path.exists(config_path):
        message = f"Config not found: {config_path} — run 'flexgate config init' to create one."
        if _wants_json(args):
            _json_fail(message)
        err(message, 1)

    config = load_config(config_path)
    timeout = getattr(args, "usage_timeout", 15.0)
    force = getattr(args, "force", False)
    verbose = getattr(args, "verbose", False)
    provider_name = getattr(args, "provider", None)
    key_note = getattr(args, "key", None)
    every = getattr(args, "every", None)
    as_json = _wants_json(args)

    try:
        _validate_usage_filter(config, provider_name, key_note)
    except ValueError as exc:
        if as_json:
            _json_fail(str(exc))
        err(str(exc), 1)

    def run_once(cfg: GatewayConfig) -> None:
        if as_json:
            from flexgate.usage import duplicate_providers, no_api_providers, run_usage_check

            usage = run_usage_check(
                cfg, timeout=timeout, force=force,
                include_probe=force, provider=provider_name, key_note=key_note,
            )
            duplicates = duplicate_providers(
                cfg, provider=provider_name, key_note=key_note, include_probe=force
            )
            payload = {
                "ok": True,
                "version": __version__,
                "force": force,
                "no_api_providers": no_api_providers(
                    cfg, provider=provider_name, key_note=key_note, include_probe=force
                ),
                **_usage_section_json(
                    usage, timeout, verbose=verbose, duplicates=duplicates
                ),
            }
            if every is not None:
                payload["every"] = every
                print(json.dumps(payload, ensure_ascii=False, default=str), flush=True)
            else:
                _emit_json(payload)
            return

        print(_dim(_now_str()))
        _print_usage(
            cfg, timeout, force=force, verbose=verbose,
            time_format=getattr(args, "time_format", "dhm"),
            quota_view=getattr(args, "quota_view", None) or "remain",
            provider=provider_name, key_note=key_note, include_probe=force,
        )
        sys.stdout.flush()

    if every is None:
        run_once(config)
        return

    try:
        first = True
        while True:
            if not first and not as_json:
                print()
            first = False
            run_once(config)
            time.sleep(every)
            try:
                next_config = load_config(config_path)
                _validate_usage_filter(next_config, provider_name, key_note)
                config = next_config
            except Exception as exc:
                message = f"could not reload config for next check: {exc}"
                if as_json:
                    print(json.dumps({"ok": False, "error": message}, ensure_ascii=False), flush=True)
                else:
                    err(message)
    except KeyboardInterrupt:
        if not as_json:
            print()


def _usage_section_json(
    usage: dict, timeout: float, *, verbose: bool = False, duplicates: dict | None = None
) -> dict:
    """Shared usage payload for `usage --json` and `status --json`."""
    from flexgate.usage import result_to_dict

    now = time.time()
    return {
        "timeout": timeout,
        "skipped": sum(1 for results in usage.values() for r in results if r.skipped),
        "duplicates": duplicates or {},
        "providers": [
            {
                "provider": name,
                "keys": [result_to_dict(r, verbose=verbose, now=now) for r in results],
            }
            for name, results in usage.items()
        ],
    }


def _usage_marker(r) -> str:
    if r.skipped:
        return _dim("✓") if r.ok else _dim("✗")
    return _green("✓") if r.ok else _red("✗")


def _pct_col(wq, quota_view: str = "remain") -> str:
    """Window percent in the requested view ("remain" or "used"), colored by
    how much quota is left; unknown → 0% remaining / 100% used (platform "?")."""
    remaining = wq.remaining_percent if (wq is not None and wq.remaining_percent is not None) else 0.0
    value = remaining if quota_view != "used" else 100.0 - remaining
    text = f"{value:.0f}%"
    if remaining <= 10:
        return _red(text)
    if remaining <= 25:
        return _yellow(text)
    return text


def _dur_col(wq, time_format: str, now: float) -> str:
    """Time until the window resets; unknown reset → "—" (no countdown)."""
    if wq is None or wq.reset_epoch is None:
        return "—"
    return _format_duration(wq.reset_epoch - now, time_format)


def _print_usage_summary(
    usage: dict,
    time_format: str,
    duplicates: dict | None = None,
    order: list[str] | None = None,
    quota_view: str = "remain",
) -> None:
    """Unified view: plan, labeled 5h/weekly remaining-or-used percent and
    reset countdown per key. quota_view picks the percent's direction."""
    now = time.time()
    word = "remaining" if quota_view != "used" else "used"
    for name in order or list(usage):
        results = usage.get(name)
        if not results:
            continue
        print(f"  {_bold(_cyan(name))}")
        rows = []  # (result, key, plan|None, five, weekly, detail|None)
        for r in results:
            key = f"#{r.index + 1} {r.masked_key}" + (f" [{r.note}]" if r.note else "")
            quota = r.quota
            if quota is not None and (quota.plan or quota.five_hour or quota.weekly):
                rows.append((r, key, quota.plan or "—", quota.five_hour, quota.weekly, None))
            else:
                if quota is not None and quota.balance:
                    detail = f"balance {quota.balance}"
                elif quota is not None and quota.summary:
                    detail = quota.summary
                elif r.ok:
                    detail = r.method
                else:
                    detail = r.lines[0] if r.lines else r.method
                rows.append((r, key, None, None, None, detail))
        key_w = max(len(row[1]) for row in rows)
        plan_w = max((len(row[2]) for row in rows if row[2] is not None), default=0)
        for r, key, plan, five, weekly, detail in rows:
            marker = _usage_marker(r)
            if plan is not None:
                line = f"    {marker} {key.ljust(key_w)}  {_dim('plan')} {plan.ljust(plan_w)}"
                long_label = (weekly.label or "weekly") if weekly is not None else "weekly"
                for label, wq in (("5h", five), (long_label, weekly)):
                    if wq is None:
                        line += f"   {label} —"
                    elif getattr(wq, "unlimited", False):
                        line += f"   {label} {_green('unlimited')}"
                    else:
                        line += f"   {label} {word} {_pct_col(wq, quota_view)} · {_dur_col(wq, time_format, now)}"
                print(line)
            else:
                print(f"    {marker} {key.ljust(key_w)}  {_dim(detail)}")
        _print_duplicate_note((duplicates or {}).get(name))


def _print_duplicate_note(owners: list[str] | None) -> None:
    """One dim line when only some of a provider's keys are reported elsewhere."""
    if owners:
        print(f"    {_dim('other key(s) also shown under ' + ', '.join(owners))}")


def _print_usage(
    config,
    timeout: float,
    force: bool = False,
    verbose: bool = False,
    time_format: str = "dhm",
    quota_view: str = "remain",
    *,
    provider: str | None = None,
    key_note: str | None = None,
    include_probe: bool = True,
) -> None:
    from flexgate.usage import (
        FORCE_HINT,
        duplicate_providers,
        no_api_providers,
        run_usage_check,
    )

    print("\n" + _bold("Usage") + _dim(f" (timeout {timeout:g}s per key)"))
    usage = run_usage_check(
        config, timeout=timeout, force=force,
        include_probe=include_probe, provider=provider, key_note=key_note,
    )
    duplicates = duplicate_providers(
        config, provider=provider, key_note=key_note, include_probe=include_probe
    )
    order = [name for name in config.providers if name in usage or name in duplicates]
    skipped = sum(1 for results in usage.values() for r in results if r.skipped)
    if skipped:
        print(_dim(f"  {skipped} key(s) skipped — last check failed ({FORCE_HINT})"))
    no_api = no_api_providers(
        config, provider=provider, key_note=key_note, include_probe=include_probe
    )
    if no_api:
        print(_dim(
            f"  {len(no_api)} provider(s) without usage API skipped: "
            f"{', '.join(no_api)} (probe with --force)"
        ))
    if verbose:
        _print_usage_verbose(usage, duplicates, order)
    else:
        _print_usage_summary(usage, time_format, duplicates, order, quota_view=quota_view)


def _print_usage_verbose(
    usage: dict, duplicates: dict | None = None, order: list[str] | None = None
) -> None:
    """Original per-adapter detail lines (`--verbose`)."""
    from flexgate.usage import FORCE_HINT

    for name in order or list(usage):
        results = usage.get(name)
        if not results:
            continue
        print(f"  {_bold(_cyan(name))}")
        for r in results:
            marker = _usage_marker(r)
            print(f"    {marker} {r.key_label}  {_dim(r.method)}")
            for line in r.lines:
                if line == FORCE_HINT:
                    print(f"        {_dim(line)}")
                else:
                    print(f"        {line if r.ok else _red(line)}")
        _print_duplicate_note((duplicates or {}).get(name))


# ── settings subcommands ────────────────────────────────────────────

def cmd_settings_import(args: argparse.Namespace) -> None:
    from flexgate.settings import settings_import
    settings_import(args.config, as_json=_wants_json(args))


def cmd_settings_apply(args: argparse.Namespace) -> None:
    from flexgate.settings import settings_apply
    settings_apply(args.config, dry_run=getattr(args, "dry_run", False), as_json=_wants_json(args))


# ── sync subcommand ────────────────────────────────────────────────

def cmd_sync(args: argparse.Namespace) -> None:
    from flexgate.sync import sync_pull, sync_push
    action = getattr(args, "action", None) or "pull"
    if action == "push":
        sync_push(
            args.config,
            dry_run=getattr(args, "dry_run", False),
            as_json=_wants_json(args),
        )
    else:
        sync_pull(
            args.config,
            dry_run=getattr(args, "dry_run", False),
            as_json=_wants_json(args),
        )


# ── config subcommands ────────────────────────────────────────────

def _mask_key(key: str) -> str:
    if len(key) <= 8:
        return "***"
    return key[:4] + "***" + key[-4:]


def _print_route_table(routes: list[RouteConfig], indent: int = 2) -> None:
    prefix = " " * indent
    tiers = [PATTERN_TIERS.get(r.pattern.pattern, "") for r in routes]
    tier_w = max((len(t) + 3 for t in tiers), default=0)  # "(tier)" + space
    pat_w = max((len(r.pattern.pattern) for r in routes), default=0)
    for r, tier in zip(routes, tiers):
        if tier:
            t = f"({tier})"
            tier_col = _yellow(t) + " " * (tier_w - len(t))
        else:
            tier_col = " " * tier_w
        if r.targets:
            members = ", ".join(
                f"{t.provider_name}/{t.model}" if t.model else t.provider_name
                for t in r.targets
            )
            target = f"pool[{members}]"
        else:
            target = r.provider_name
            if r.model:
                target += f" / {r.model}"
            elif r.preserve_model:
                target += " / (preserve)"
            if r.key_index:
                target += f" (key #{r.key_index + 1})"
        print(f"{prefix}{tier_col}{r.pattern.pattern.ljust(pat_w)}  {_dim('→')} {_cyan(target)}")


def _set_route(
    config: GatewayConfig, pattern: str, provider_name: str, model_override: str | None
) -> None:
    """Update the default route for a pattern, or insert one before the catch-all."""
    for route in config.routes:
        if route.pattern.pattern == pattern:
            if route.provider_name != provider_name:
                # Stale active-key pointer from the old provider may point past
                # the new provider's key list and make the config unloadable.
                route.key_index = 0
            route.provider_name = provider_name
            route.model = model_override
            return

    new_route = RouteConfig(
        pattern=re.compile(pattern),
        provider_name=provider_name,
        model=model_override,
    )
    # Insert before the catch-all (".*") if present, else append.
    for i, route in enumerate(config.routes):
        if route.pattern.pattern == ".*":
            config.routes.insert(i, new_route)
            return
    config.routes.append(new_route)


def _signal_reload(config_path: str) -> str | None:
    """Reload the active systemd service, if one is running."""
    from flexgate.service import reload_service_if_active

    return reload_service_if_active(config_path)


def cmd_config_init(args: argparse.Namespace) -> None:
    config_path = args.config
    created = not os.path.exists(config_path)
    if not created:
        if _wants_json(args):
            _emit_json({"ok": True, "path": config_path, "created": False})
        else:
            print(_yellow(f"Config already exists: {config_path}"))
        return
    with open(config_path, "w") as f:
        f.write(f"config_version: {CURRENT_CONFIG_VERSION}\n\n")
        f.write(DEFAULT_CONFIG_TEMPLATE)
    if _wants_json(args):
        _emit_json({"ok": True, "path": config_path, "created": True})
        return
    _ok(f"created {config_path}")
    print(_dim("Edit the file to add your API keys and providers."))


def _config_json(config: GatewayConfig) -> dict:
    def hhmm(minutes: int) -> str:
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    return {
        "config_version": CURRENT_CONFIG_VERSION,
        "server": {"host": config.server.host, "port": config.server.port},
        "providers": [_provider_json(name, prov) for name, prov in config.providers.items()],
        "routes": [_route_json(r) for r in config.routes],
        "schedule": [
            {
                "name": e.name,
                "start": hhmm(e.start_minutes),
                "end": hhmm(e.end_minutes),
                "routes": [_route_json(r) for r in e.routes],
            }
            for e in config.schedule
        ],
        "claude_settings": {
            "default_opus_model": config.claude_settings.default_opus_model,
            "default_sonnet_model": config.claude_settings.default_sonnet_model,
            "default_haiku_model": config.claude_settings.default_haiku_model,
            "api_timeout_ms": config.claude_settings.api_timeout_ms,
        },
    }


def cmd_config_show(args: argparse.Namespace) -> None:
    from datetime import datetime

    config_path = args.config
    if not os.path.exists(config_path):
        message = f"Config not found: {config_path} — run 'flexgate config init' to create one."
        if _wants_json(args):
            _json_fail(message)
        err(message, 1)
        return

    config = load_config(config_path)

    if _wants_json(args):
        _emit_json({"ok": True, "path": os.path.abspath(config_path), **_config_json(config)})
        return

    print(f"{_dim('Config:')} {os.path.abspath(config_path)}")
    print(f"{_dim('Server:')} {_cyan(f'{config.server.host}:{config.server.port}')}")

    print("\n" + _bold("Providers"))
    for name, prov in config.providers.items():
        sched_tag = f"  {_cyan('[' + _scheduling_summary(prov) + ']')}" if prov.scheduling and prov.scheduling.enabled else ""
        print(f"  {_bold(_cyan(name.ljust(16)))} {_dim(prov.base_url)}{sched_tag}")
        for i, k in enumerate(prov.api_keys):
            note = f"  {_green('[' + k.note + ']')}" if k.note else ""
            meta = []
            if k.unlimited_weekly is True:
                meta.append("weekly=unlimited")
            if k.five_hour_weight != 1.0:
                meta.append(f"5h_w={k.five_hour_weight:g}")
            meta_str = f"  {_dim('(' + ', '.join(meta) + ')')}" if meta else ""
            print(f"  {'':16s} {_dim(f'key #{i + 1}:')} {_yellow(_mask_key(k.key))}{note}{meta_str}")

    print("\n" + _bold("Routes") + _dim(" (default)"))
    _print_route_table(config.routes)

    if config.schedule:
        now = datetime.now()
        now_min = now.hour * 60 + now.minute
        print("\n" + _bold("Schedule"))
        for entry in config.schedule:
            s, e = entry.start_minutes, entry.end_minutes
            start_s = f"{s // 60:02d}:{s % 60:02d}"
            end_s = f"{e // 60:02d}:{e % 60:02d}"
            if s < e:
                active = s <= now_min < e
            elif s > e:
                active = now_min >= s or now_min < e
            else:
                active = True
            label = entry.name or f"{start_s}-{end_s}"
            marker = _green(" ← active") if active else ""
            print(f"  {label} {_dim(f'({start_s}-{end_s})')}{marker}:")
            _print_route_table(entry.routes, indent=4)


def cmd_config_set(args: argparse.Namespace) -> None:
    json_mode = _wants_json(args)

    def fail(message: str) -> None:
        if json_mode:
            _json_fail(message)
        err(message, 1)

    tier = args.tier.lower()
    target = args.target
    model_arg = args.model

    if tier == "all":
        tiers = list(TIER_PATTERNS)
    else:
        tiers = [t.strip() for t in tier.split(",") if t.strip()]
        unknown = [t for t in tiers if t not in TIER_PATTERNS]
        if not tiers or unknown:
            bad = unknown[0] if unknown else tier
            fail(
                f"Unknown tier '{bad}'. Available: all, {', '.join(TIER_PATTERNS)}.\n"
                "Combine multiple tiers with commas, e.g. opus,sonnet"
            )
        # De-duplicate while preserving order
        seen_tiers: set[str] = set()
        tiers = [t for t in tiers if not (t in seen_tiers or seen_tiers.add(t))]

    config_path = args.config

    if not os.path.exists(config_path):
        fail(f"Config not found: {config_path} — run 'flexgate config init' first.")

    config = load_config(config_path)

    provider_name: str | None = None
    model_override: str | None = model_arg

    if target in config.providers:
        # Target is a known provider name
        provider_name = target
    else:
        if model_arg is not None:
            # model arg given but target isn't a known provider
            fail(
                f"Provider '{target}' not found. Known providers: {', '.join(config.providers)}"
            )

        # Try to resolve target as a model name from existing routes
        all_routes = list(config.routes)
        for entry in config.schedule:
            all_routes.extend(entry.routes)

        matches: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for route in all_routes:
            if route.model and route.model.lower() == target.lower():
                key = (route.provider_name, route.model)
                if key not in seen:
                    seen.add(key)
                    matches.append(key)

        if len(matches) == 1:
            provider_name, model_override = matches[0]
        elif len(matches) > 1:
            fail(
                f"Ambiguous: '{target}' found in multiple providers:\n  "
                + "\n  ".join(
                    f"flexgate config set {tier} {prov} {mdl}"
                    for prov, mdl in sorted(matches)
                )
            )
        else:
            known_models = sorted({r.model for r in all_routes if r.model})
            detail = f"Known providers: {', '.join(config.providers)}"
            if known_models:
                detail += f"\nKnown models: {', '.join(known_models)}"
            fail(
                f"Unknown target '{target}' — not a known provider or model name.\n"
                f"{detail}\n"
                f"Usage: flexgate config set {tier} <provider> [model]"
            )

    if provider_name not in config.providers:
        fail(
            f"Provider '{provider_name}' not found in config. "
            f"Known providers: {', '.join(config.providers)}\n"
            f"Add it to {config_path} first (base_url and api_key required)."
        )

    provider = config.providers[provider_name]
    if model_override is None and not provider.available_models:
        fail(
            f"Provider '{provider_name}' has no 'available_models' to fall back to.\n"
            f"Either add 'available_models' to provider '{provider_name}' in {config_path},\n"
            f"or specify a model: flexgate config set {tier} {provider_name} <model>"
        )

    # Update existing route or insert new one for each target tier
    for tier_name in tiers:
        _set_route(config, TIER_PATTERNS[tier_name], provider_name, model_override)

    save_config(config, config_path)

    effective_model = model_override or (
        provider.available_models[0] if provider.available_models else None
    )
    reload_msg = _signal_reload(config_path)

    if json_mode:
        _emit_json({
            "ok": True,
            "config": config_path,
            "changed": [
                {
                    "tier": t,
                    "pattern": TIER_PATTERNS[t],
                    "provider": provider_name,
                    "model": effective_model,
                }
                for t in tiers
            ],
            "reload": reload_msg,
        })
        return

    display = provider_name
    if model_override:
        display += f" / {model_override}"
    elif provider.available_models:
        display += f" / {provider.available_models[0]} (fallback)"
    for tier_name in tiers:
        print(f"{_green('Set')} {_bold(tier_name)} {_dim(f'({TIER_PATTERNS[tier_name]})')} {_dim('→')} {_cyan(display)}")
    print(f"{_dim('Saved:')} {config_path}")

    # Hot-reload the authoritative systemd service, if it is active.
    if reload_msg:
        print(reload_msg)


def cmd_config_path(args: argparse.Namespace) -> None:
    if _wants_json(args):
        _emit_json({"ok": True, "path": args.config})
        return
    print(args.config)


# ── config edit (interactive arrow-key TUI) ───────────────────────

_CANCEL = object()  # sentinel: user backed out of a menu
_CUSTOM = object()  # sentinel: user chose "enter a custom model"


def _route_current(config: GatewayConfig, pattern: str) -> tuple[str | None, str | None]:
    """Return (provider_name, model) for a pattern's default route, or (None, None)."""
    for route in config.routes:
        if route.pattern.pattern == pattern:
            return route.provider_name, route.model
    return None, None


def _format_target(provider_name: str | None, model: str | None) -> str:
    if provider_name is None:
        return "(unset)"
    if model:
        return f"{provider_name} / {model}"
    return f"{provider_name} / (provider default)"


# ── curses drawing primitives ─────────────────────────────────────

def _addline(stdscr, y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = stdscr.getmaxyx()
    if 0 <= y < h and x < w:
        try:
            stdscr.addnstr(y, x, text, max(0, w - 1 - x), attr)
        except Exception:
            pass


def _menu_draw(stdscr, header_lines, option_labels, index, footer_lines=()) -> None:
    stdscr.erase()
    h, _ = stdscr.getmaxyx()

    y = 0
    for line in header_lines:
        _addline(stdscr, y, 0, line, curses.A_BOLD if y == 0 else curses.A_NORMAL)
        y += 1

    footer_h = len(footer_lines)
    list_top = y
    visible = max(1, h - footer_h - list_top)
    n = len(option_labels)
    if n <= visible:
        offset = 0
    else:
        offset = min(max(0, index - visible // 2), n - visible)

    yy = list_top
    for i in range(offset, min(n, offset + visible)):
        selected = i == index
        marker = "▶ " if selected else "  "
        attr = (curses.A_REVERSE | curses.A_BOLD) if selected else curses.A_NORMAL
        _addline(stdscr, yy, 0, marker + option_labels[i], attr)
        yy += 1

    fy = h - footer_h
    for line in footer_lines:
        _addline(stdscr, fy, 0, line)
        fy += 1

    stdscr.refresh()


def _menu_select(stdscr, header_lines, options, index: int = 0):
    """Arrow-key menu. options: list[(label, value)]. Returns value or _CANCEL."""
    n = len(options)
    if n == 0:
        return _CANCEL
    index = max(0, min(index, n - 1))
    footer = ["", "↑/↓ move · Enter select · Esc/← back"]
    while True:
        _menu_draw(stdscr, header_lines, [o[0] for o in options], index, footer)
        key = stdscr.getch()
        if key in (curses.KEY_UP, ord("k")):
            index = (index - 1) % n
        elif key in (curses.KEY_DOWN, ord("j")):
            index = (index + 1) % n
        elif key == curses.KEY_HOME:
            index = 0
        elif key == curses.KEY_END:
            index = n - 1
        elif key in (curses.KEY_ENTER, 10, 13):
            return options[index][1]
        elif key in (27, ord("q"), curses.KEY_LEFT):
            return _CANCEL


def _text_input(stdscr, prompt: str) -> str | None:
    h, w = stdscr.getmaxyx()
    y = h - 1
    _addline(stdscr, y, 0, " " * (w - 1))
    _addline(stdscr, y, 0, prompt, curses.A_BOLD)
    stdscr.refresh()
    curses.echo()
    try:
        curses.curs_set(1)
    except Exception:
        pass
    try:
        raw = stdscr.getstr(y, min(len(prompt), w - 2), 200)
        text = raw.decode("utf-8", "replace").strip()
    except Exception:
        text = ""
    finally:
        curses.noecho()
        try:
            curses.curs_set(0)
        except Exception:
            pass
    return text or None


def _confirm(stdscr, question: str, yes_label: str = "Yes, save changes", no_label: str = "No, discard changes"):
    """Yes/No prompt. Returns True, False, or None (cancel)."""
    sel = _menu_select(
        stdscr,
        [question, ""],
        [(yes_label, True), (no_label, False)],
        index=0,
    )
    return None if sel is _CANCEL else sel


# ── tier edit flow ─────────────────────────────────────────────────

def _edit_tier(stdscr, config: GatewayConfig, provider_names: list[str], label: str, pattern: str) -> bool:
    """Pick a provider then a model for a route. Returns True if a change was applied."""
    cur_prov, cur_model = _route_current(config, pattern)

    prov_options = []
    for name in provider_names:
        prov = config.providers[name]
        models = ", ".join(prov.available_models) if prov.available_models else "(no models listed)"
        prov_options.append((f"{name:16s} {models}", name))

    start = provider_names.index(cur_prov) if cur_prov in provider_names else 0
    header = [
        f"{label}  —  current: {_format_target(cur_prov, cur_model)}",
        "Choose a provider:",
        "",
    ]
    provider_name = _menu_select(stdscr, header, prov_options, index=start)
    if provider_name is _CANCEL:
        return False

    prov = config.providers[provider_name]
    model_options: list[tuple[str, object]] = [
        (m + ("   (provider default)" if i == 0 else ""), m)
        for i, m in enumerate(prov.available_models)
    ]
    if prov.available_models:
        model_options.append(("Use provider default (first available model)", None))
    model_options.append(("Custom model…", _CUSTOM))

    midx = 0
    if provider_name == cur_prov:
        if cur_model is None and prov.available_models:
            midx = len(prov.available_models)  # the explicit "provider default" row
        else:
            for i, (_, val) in enumerate(model_options):
                if val == cur_model:
                    midx = i
                    break

    header = [
        f"{label}  —  provider: {provider_name}",
        "Choose a model:",
        "",
    ]
    selection = _menu_select(stdscr, header, model_options, index=midx)
    if selection is _CANCEL:
        return False

    if selection is _CUSTOM:
        text = _text_input(stdscr, f"Custom model name for {provider_name}: ")
        if not text:
            return False
        model: str | None = text
    else:
        model = selection  # type: ignore[assignment]  # str or None

    # Guard against creating an invalid route (no model + no fallback).
    if model is None and not prov.available_models:
        return False

    _set_route(config, pattern, provider_name, model)
    return True


# ── api key selection flow ─────────────────────────────────────────

def _query_provider_key_usage(provider: ProviderConfig):
    """Live usage/validity check for every key of one provider (like status)."""
    import asyncio

    import httpx

    from flexgate.usage import check_key_usage

    async def _run():
        async with httpx.AsyncClient() as client:
            return await asyncio.gather(*[
                check_key_usage(client, provider, entry, i, 15.0)
                for i, entry in enumerate(provider.api_keys)
            ])

    return asyncio.run(_run())


def _edit_route_key(stdscr, config: GatewayConfig, route: RouteConfig) -> bool:
    """Pick the active key for one route. Returns True if the pointer changed."""
    prov = config.providers[route.provider_name]
    n = len(prov.api_keys)

    stdscr.erase()
    _addline(stdscr, 0, 0, f"Route '{route.pattern.pattern}' — querying key usage for {prov.name}…", curses.A_BOLD)
    stdscr.refresh()
    try:
        results = _query_provider_key_usage(prov)
        query_err = None
    except Exception as e:
        results, query_err = None, e

    options = []
    for i, entry in enumerate(prov.api_keys):
        label = f"#{i + 1} {_mask_key(entry.key)}"
        if entry.note:
            label += f" [{entry.note}]"
        if results is not None:
            r = results[i]
            mark = "✓" if r.ok else "✗"
            detail = "; ".join(r.lines[:2])
            label = f"{mark} {label}" + (f" — {detail}" if detail else "")
        if i == route.key_index % n:
            label += "   (active)"
        options.append((label, i))

    header = [
        f"Route '{route.pattern.pattern}' → {route.provider_name}  —  choose the active key:",
        "(requests on this route start from this key; fallback advances the pointer automatically)",
    ]
    if query_err is not None:
        header.append(f"usage query failed: {query_err}")
    header.append("")

    sel = _menu_select(stdscr, header, options, index=route.key_index % n)
    if sel is _CANCEL or sel == route.key_index % n:
        return False
    route.key_index = sel
    return True


def _route_label(config: GatewayConfig, route: RouteConfig) -> str:
    prov = config.providers[route.provider_name]
    n = len(prov.api_keys)
    active = prov.api_keys[route.key_index % n]
    label = f"{route.pattern.pattern:16s} → {_format_target(route.provider_name, route.model)}"
    label += f"  key #{route.key_index % n + 1} {_mask_key(active.key)}"
    if active.note:
        label += f" [{active.note}]"
    return label


def _edit_keys(stdscr, config: GatewayConfig) -> bool:
    """Pick a route, then its active key. Returns True if a change was applied."""
    single_routes = [route for route in config.routes if not route.targets]
    options = [(_route_label(config, route), route) for route in single_routes]
    route = _menu_select(stdscr, ["API keys  —  choose a route (pool routes use unified scheduling):", ""], options)
    if route is _CANCEL:
        return False
    return _edit_route_key(stdscr, config, route)


def _sched_summary_obj(s: SchedulingConfig | None) -> str:
    if s is None or not s.enabled:
        return "OFF"
    ttl_h = s.prefix_cache_ttl_seconds / 3600.0
    ttl_str = f"{ttl_h / 24.0:g}d" if ttl_h >= 24 else (f"{ttl_h:g}h" if ttl_h >= 1 else f"{s.prefix_cache_ttl_seconds:g}s")
    return f"ON · sticky={s.prefix_sticky} ({ttl_str}) · max_delay={s.max_delay_seconds:g}s"


def _scheduling_summary(prov: ProviderConfig) -> str:
    return _sched_summary_obj(prov.scheduling)


def _apply_scheduling_field(sched: SchedulingConfig, field_name: str, raw: str) -> tuple[bool, str]:
    """Validate and apply one numeric/enum scheduling parameter. Returns (changed, message)."""
    text = raw.strip()
    if field_name == "prefix_sticky":
        low = text.lower()
        if low not in PREFIX_STICKY_MODES:
            return False, f"must be one of {', '.join(PREFIX_STICKY_MODES)}"
        changed = sched.prefix_sticky != low
        sched.prefix_sticky = low
        return changed, f"prefix_sticky = {low}"

    if field_name == "prefix_cache_max_entries":
        try:
            val = int(text)
        except ValueError:
            return False, "must be a positive integer"
        if val < 1:
            return False, "must be >= 1"
        changed = sched.prefix_cache_max_entries != val
        sched.prefix_cache_max_entries = val
        return changed, f"prefix_cache_max_entries = {val}"

    try:
        val_f = float(text)
    except ValueError:
        return False, "must be a number"

    allow_zero = field_name in (
        "weak_sticky_switch_delay_seconds",
        "five_hour_reserve_percent",
        "five_hour_switch_threshold_percent",
        "five_hour_pace_start_used",
        "max_delay_seconds",
        "cooldown_429_seconds",
    )
    if (allow_zero and val_f < 0) or (not allow_zero and val_f <= 0):
        return False, "must be >= 0" if allow_zero else "must be > 0"
    if field_name in (
        "five_hour_reserve_percent",
        "five_hour_switch_threshold_percent",
        "five_hour_pace_start_used",
    ) and val_f > 100:
        return False, "must be <= 100"

    old = getattr(sched, field_name)
    setattr(sched, field_name, val_f)
    return old != val_f, f"{field_name} = {val_f:g}"


def _apply_key_profile_field(entry: ApiKey, field_name: str, raw: str) -> tuple[bool, str]:
    """Validate and apply one per-key quota metadata field. Returns (changed, message)."""
    text = raw.strip().lower()
    if field_name == "unlimited_weekly":
        mapping: dict[str, bool | None] = {"auto": None, "true": True, "false": False}
        if text not in mapping:
            return False, "must be auto, true, or false"
        new_val = mapping[text]
        changed = entry.unlimited_weekly is not new_val
        entry.unlimited_weekly = new_val
        return changed, f"unlimited_weekly = {text}"
    if field_name == "five_hour_weight":
        try:
            val = float(text)
        except ValueError:
            return False, "must be a positive number"
        if val <= 0:
            return False, "must be > 0"
        changed = entry.five_hour_weight != val
        entry.five_hour_weight = val
        return changed, f"five_hour_weight = {val:g}"
    return False, f"unknown field {field_name}"


def _edit_key_profiles(stdscr, prov: ProviderConfig) -> bool:
    """Edit unlimited_weekly and five_hour_weight for each key of one provider."""
    changed_any = False
    idx = 0
    while True:
        options = []
        for i, entry in enumerate(prov.api_keys):
            uw = "auto" if entry.unlimited_weekly is None else ("true" if entry.unlimited_weekly else "false")
            note = f" [{entry.note}]" if entry.note else ""
            label = f"#{i + 1} {_mask_key(entry.key)}{note:16s}  weekly_unlimited={uw:5s}  5h_weight={entry.five_hour_weight:g}"
            options.append((label, i))
        sel = _menu_select(
            stdscr,
            [f"Key profiles — {prov.name}", "Select a key to edit its quota hints:", ""],
            options,
            index=idx,
        )
        if sel is _CANCEL:
            return changed_any
        idx = sel
        entry = prov.api_keys[idx]
        note = f" [{entry.note}]" if entry.note else ""
        sub_idx = 0
        while True:
            uw_str = "auto" if entry.unlimited_weekly is None else ("true" if entry.unlimited_weekly else "false")
            sub_opts = [
                (f"unlimited_weekly    {uw_str}  (cycle auto / true / false)", "unlimited_weekly"),
                (f"five_hour_weight    {entry.five_hour_weight:g}  (relative 5h capacity, e.g. 0.25 for small bucket)", "five_hour_weight"),
            ]
            field = _menu_select(
                stdscr,
                [f"Key #{idx + 1} {_mask_key(entry.key)}{note} — {prov.name}", ""],
                sub_opts,
                index=sub_idx,
            )
            if field is _CANCEL:
                break
            if field == "unlimited_weekly":
                sub_idx = 0
                cycle = {None: "true", True: "false", False: "auto"}
                ok_chg, _ = _apply_key_profile_field(entry, "unlimited_weekly", cycle[entry.unlimited_weekly])
                changed_any = changed_any or ok_chg
            elif field == "five_hour_weight":
                sub_idx = 1
                raw = _text_input(stdscr, f"five_hour_weight (current {entry.five_hour_weight:g}): ")
                if raw:
                    ok_chg, _ = _apply_key_profile_field(entry, "five_hour_weight", raw)
                    changed_any = changed_any or ok_chg


def _edit_scheduling_config(stdscr, title: str, sched: SchedulingConfig, *, prov: ProviderConfig | None = None, route: RouteConfig | None = None) -> bool:
    """Interactive parameter editor for a provider or pool route SchedulingConfig."""
    changed_any = False
    idx = 0
    note_line = ""

    while True:
        fields = [
            ("enabled", f"{'enabled':34s} {'ON' if sched.enabled else 'OFF'}  (toggle)"),
            ("prefix_sticky", f"{'prefix_sticky':34s} {sched.prefix_sticky}  (cycle off / weak / strict)"),
            ("prefix_cache_ttl_seconds", f"{'prefix_cache_ttl_seconds':34s} {sched.prefix_cache_ttl_seconds:g}s  (max 3d = 259200)"),
            ("prefix_cache_max_entries", f"{'prefix_cache_max_entries':34s} {sched.prefix_cache_max_entries}"),
            ("weak_sticky_switch_delay_seconds", f"{'weak_sticky_switch_delay_seconds':34s} {sched.weak_sticky_switch_delay_seconds:g}s"),
            ("spread_new_requests", f"{'spread_new_requests':34s} {'ON' if sched.spread_new_requests else 'OFF'}  (toggle)"),
            ("poll_interval_seconds", f"{'poll_interval_seconds':34s} {sched.poll_interval_seconds:g}s"),
            ("five_hour_switch_threshold_percent", f"{'five_hour_switch_threshold_percent':34s} {sched.five_hour_switch_threshold_percent:g}%  (switch key below this 5h %)"),
            ("five_hour_reserve_percent", f"{'five_hour_reserve_percent':34s} {sched.five_hour_reserve_percent:g}%"),
            ("five_hour_pace_start_used", f"{'five_hour_pace_start_used':34s} {sched.five_hour_pace_start_used:g}%"),
            ("max_delay_seconds", f"{'max_delay_seconds':34s} {sched.max_delay_seconds:g}s"),
            ("cooldown_429_seconds", f"{'cooldown_429_seconds':34s} {sched.cooldown_429_seconds:g}s"),
        ]
        if prov is not None:
            fields.append(("key_profiles", f"{'key profiles…':34s} configure per-key unlimited_weekly & 5h_weight"))
        if route is not None and route.targets:
            fields.append(("target_weights", f"{'target weights…':34s} configure weight per pool member"))

        header = [f"Scheduling — {title} ({_sched_summary_obj(sched)})"]
        if note_line:
            header.append(note_line)
        header.append("")
        sel = _menu_select(stdscr, header, [(label, key) for key, label in fields], index=idx)
        if sel is _CANCEL:
            return changed_any
        idx = [k for k, _ in fields].index(sel)
        note_line = ""

        if sel == "enabled":
            sched.enabled = not sched.enabled
            changed_any = True
        elif sel == "spread_new_requests":
            sched.spread_new_requests = not sched.spread_new_requests
            changed_any = True
        elif sel == "prefix_sticky":
            cur_i = PREFIX_STICKY_MODES.index(sched.prefix_sticky)
            sched.prefix_sticky = PREFIX_STICKY_MODES[(cur_i + 1) % len(PREFIX_STICKY_MODES)]
            changed_any = True
        elif sel == "key_profiles" and prov is not None:
            if _edit_key_profiles(stdscr, prov):
                changed_any = True
        elif sel == "target_weights" and route is not None:
            t_idx = 0
            while True:
                t_opts = [
                    (f"{t.provider_name:14s} / {(t.model or '(default)'):18s}  weight={t.weight:g}", i)
                    for i, t in enumerate(route.targets)
                ]
                t_sel = _menu_select(stdscr, [f"Pool target weights — {route.pattern.pattern}", ""], t_opts, index=t_idx)
                if t_sel is _CANCEL:
                    break
                t_idx = t_sel
                t = route.targets[t_idx]
                raw = _text_input(stdscr, f"weight for {t.provider_name}/{t.model} (current {t.weight:g}): ")
                if raw:
                    try:
                        w = float(raw.strip())
                        if w > 0 and w != t.weight:
                            t.weight = w
                            changed_any = True
                    except ValueError:
                        pass
        else:
            cur_val = getattr(sched, sel)
            raw = _text_input(stdscr, f"{sel} (current {cur_val:g}): ")
            if raw is not None:
                ok_chg, msg = _apply_scheduling_field(sched, sel, raw)
                if ok_chg:
                    changed_any = True
                    note_line = f"Updated: {msg}"
                else:
                    note_line = f"Invalid value for {sel}: {msg}"


def _edit_provider_scheduling(stdscr, prov: ProviderConfig) -> bool:
    if prov.scheduling is None:
        prov.scheduling = SchedulingConfig(enabled=False)
    return _edit_scheduling_config(stdscr, prov.name, prov.scheduling, prov=prov)


def _edit_scheduling(stdscr, config: GatewayConfig) -> bool:
    """Pick a provider or virtual pool route to configure scheduling & pacing."""
    changed_any = False
    idx = 0
    pool_routes = [r for r in config.routes if r.targets]
    names = list(config.providers)
    while True:
        options = []
        for r in pool_routes:
            label = f"pool:{r.pattern.pattern}"
            options.append((f"{label:22s} {_sched_summary_obj(r.scheduling)}", ("pool", r)))
        for name in names:
            options.append((f"{name:22s} {_scheduling_summary(config.providers[name])}", ("prov", name)))
        sel = _menu_select(
            stdscr,
            ["Scheduling & 5h Pacing — choose a pool or provider:", ""],
            options,
            index=idx,
        )
        if sel is _CANCEL:
            return changed_any
        idx = [val for _, val in options].index(sel)
        kind, target = sel
        if kind == "pool":
            if target.scheduling is None:
                target.scheduling = SchedulingConfig(enabled=True)
            if _edit_scheduling_config(stdscr, f"pool {target.pattern.pattern}", target.scheduling, route=target):
                changed_any = True
        else:
            if _edit_provider_scheduling(stdscr, config.providers[target]):
                changed_any = True


def _edit_routes_passthrough(stdscr, config: GatewayConfig) -> bool:
    """Toggle preserve_model on default single-provider routes."""
    changed_any = False
    idx = 0
    while True:
        options = []
        for i, r in enumerate(config.routes):
            if r.targets:
                continue
            mode = (
                f"override={r.model}"
                if r.model
                else ("preserve=ON" if r.preserve_model else "preserve=OFF (provider default)")
            )
            options.append((f"{r.pattern.pattern:18s} → {r.provider_name:14s}  {mode}", i))
        sel = _menu_select(
            stdscr,
            ["Routes — Enter to toggle preserve_model (when route omits explicit model):", ""],
            options,
            index=idx,
        )
        if sel is _CANCEL:
            return changed_any
        idx = [val for _, val in options].index(sel)
        route = config.routes[sel]
        if route.model:
            route.model = None
            route.preserve_model = True
            changed_any = True
        else:
            route.preserve_model = not route.preserve_model
            changed_any = True


def _edit_loop(stdscr, config: GatewayConfig, config_path: str):
    """Main TUI loop. Returns (outcome, reload_msg, saved_any)."""
    try:
        curses.curs_set(0)
    except Exception:
        pass
    stdscr.keypad(True)

    tiers = list(TIER_PATTERNS)
    provider_names = list(config.providers)
    rows = tiers + ["fallback", "api keys", "scheduling", "routes"]
    index = 0
    dirty = False
    saved_any = False
    reload_msg: str | None = None
    status = ""

    while True:
        header = [
            f"Flexgate config  —  {os.path.abspath(config_path)}",
            "↑/↓ move · Enter edit · s save · q quit",
            "",
        ]
        labels = []
        for tier in tiers:
            prov, model = _route_current(config, TIER_PATTERNS[tier])
            labels.append(f"{tier:10s}  {_format_target(prov, model)}")
        prov, model = _route_current(config, ".*")
        labels.append(f"{'fallback':10s}  {_format_target(prov, model)}")
        labels.append("api keys    select the active key per route")
        enabled_sched = [f"pool:{r.pattern.pattern}" for r in config.routes if r.targets and (r.scheduling is None or r.scheduling.enabled)]
        enabled_sched.extend(n for n, p in config.providers.items() if p.scheduling and p.scheduling.enabled)
        sched_hint = ", ".join(enabled_sched) if enabled_sched else "none enabled"
        labels.append(f"scheduling  load balancing, prefix sticky & 5h pacing ({sched_hint})")
        labels.append("routes      toggle preserve_model passthrough per route")
        footer = [
            "",
            "● unsaved changes" if dirty else "○ no unsaved changes",
            status,
        ]
        _menu_draw(stdscr, header, labels, index, footer)

        key = stdscr.getch()
        if key in (curses.KEY_UP, ord("k")):
            index = (index - 1) % len(rows)
            status = ""
        elif key in (curses.KEY_DOWN, ord("j")):
            index = (index + 1) % len(rows)
            status = ""
        elif key in (curses.KEY_ENTER, 10, 13):
            row = rows[index]
            if row in TIER_PATTERNS:
                if _edit_tier(stdscr, config, provider_names, f"Tier '{row}'", TIER_PATTERNS[row]):
                    dirty = True
                    prov, model = _route_current(config, TIER_PATTERNS[row])
                    status = f"Set {row} → {_format_target(prov, model)}"
                else:
                    status = ""
            elif row == "fallback":
                if _edit_tier(stdscr, config, provider_names, "Fallback route '.*'", ".*"):
                    dirty = True
                    prov, model = _route_current(config, ".*")
                    status = f"Set fallback → {_format_target(prov, model)}"
                else:
                    status = ""
            elif row == "api keys":
                if _edit_keys(stdscr, config):
                    dirty = True
                    status = "Updated active key"
                else:
                    status = ""
            elif row == "scheduling":
                if _edit_scheduling(stdscr, config):
                    dirty = True
                    status = "Updated scheduling settings"
                else:
                    status = ""
            else:
                if _edit_routes_passthrough(stdscr, config):
                    dirty = True
                    status = "Updated route preserve_model"
                else:
                    status = ""
        elif key == ord("s"):
            if dirty:
                save_config(config, config_path)
                reload_msg = _signal_reload(config_path)
                saved_any = True
                dirty = False
                status = "Saved" + (f" · {reload_msg}" if reload_msg else "")
            else:
                status = "No changes to save"
        elif key in (ord("q"), 27):
            if dirty:
                ans = _confirm(
                    stdscr,
                    "Config changed — activate now?",
                    yes_label="Yes, activate now (hot-reload, no restart)",
                    no_label="No, discard changes",
                )
                if ans is True:
                    save_config(config, config_path)
                    reload_msg = _signal_reload(config_path)
                    return ("saved", reload_msg, True)
                if ans is False:
                    return ("discarded", reload_msg, saved_any)
                status = ""  # cancelled the quit
                continue
            return ("saved" if saved_any else "clean", reload_msg, saved_any)


def cmd_config_edit(args: argparse.Namespace) -> None:
    config_path = args.config
    if not os.path.exists(config_path):
        print(f"Config not found: {config_path}")
        print("Run 'flexgate config init' first.")
        sys.exit(1)

    config = load_config(config_path)
    if not config.providers:
        print("No providers configured.")
        print(f"Add providers to {config_path} or run 'flexgate settings import' first.")
        sys.exit(1)

    if curses is None:
        print("Interactive editor requires the 'curses' module (unavailable on this platform).")
        print("Use 'flexgate config set <tier> <provider> [model]' instead.")
        sys.exit(1)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Interactive editor requires an interactive terminal (TTY).")
        print("Use 'flexgate config set <tier> <provider> [model]' for non-interactive changes.")
        sys.exit(1)

    outcome, reload_msg, saved_any = curses.wrapper(_edit_loop, config, config_path)

    if outcome == "saved":
        print(f"Saved: {config_path}")
        if reload_msg:
            print(reload_msg)
    elif outcome == "discarded":
        if saved_any:
            print(f"Saved earlier changes to {config_path}; discarded changes since last save.")
            if reload_msg:
                print(reload_msg)
        else:
            print("Discarded changes.")
    else:
        print("No changes.")


# ── service subcommands ────────────────────────────────────────────

def _service_action_json(action: str, fn, *args, **kwargs) -> None:
    """Run a mutating service command, then report it as JSON.

    The underlying functions print human progress and exit via SystemExit on
    failure; both are captured into ``log`` so the only stdout is the JSON.
    """
    buf = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            fn(*args, **kwargs)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else (1 if e.code else 0)
        except KeyboardInterrupt:  # pragma: no cover - user abort mid-action
            code = 130
    log = [line for line in buf.getvalue().splitlines() if line.strip()]
    _emit_json({"ok": code == 0, "action": action, "exit_code": code, "log": log})
    if code:
        sys.exit(code)


def cmd_service_install(args: argparse.Namespace) -> None:
    from flexgate.service import service_install
    kwargs = dict(
        start=not getattr(args, "no_start", False),
        no_claude_settings=getattr(args, "no_claude_settings", False),
    )
    if _wants_json(args):
        _service_action_json("install", service_install, _service_config_arg(args), **kwargs)
        return
    service_install(_service_config_arg(args), **kwargs)


def cmd_service_uninstall(args: argparse.Namespace) -> None:
    from flexgate.service import service_uninstall
    if _wants_json(args):
        _service_action_json("uninstall", service_uninstall)
        return
    service_uninstall()


def cmd_service_start(args: argparse.Namespace) -> None:
    from flexgate.service import service_start
    if _wants_json(args):
        _service_action_json("start", service_start, _service_config_arg(args))
        return
    service_start(_service_config_arg(args))


def cmd_service_stop(args: argparse.Namespace) -> None:
    from flexgate.service import service_stop
    if _wants_json(args):
        _service_action_json("stop", service_stop)
        return
    service_stop()


def cmd_service_restart(args: argparse.Namespace) -> None:
    from flexgate.service import service_restart
    if _wants_json(args):
        _service_action_json("restart", service_restart, _service_config_arg(args))
        return
    service_restart(_service_config_arg(args))


def cmd_service_reload(args: argparse.Namespace) -> None:
    from flexgate.service import service_reload
    if _wants_json(args):
        _service_action_json("reload", service_reload)
        return
    service_reload()


def cmd_service_status(args: argparse.Namespace) -> None:
    from flexgate.service import service_status, service_status_info

    if _wants_json(args):
        info = service_status_info()
        routes = None
        try:
            config = load_config(info.get("config") or args.config)
            routes = _routes_json(config)
        except Exception:
            pass
        _emit_json({"ok": True, "version": __version__, **info, "routes": routes})
        return

    print(_bold(f"flexgate {__version__}"))
    config_path = service_status() or args.config
    try:
        config = load_config(config_path)
    except Exception as e:
        print(_yellow(f"\nRoutes unavailable: could not load {config_path}: {e}"))
        return
    _print_active_routes(config)
    _print_update_notice()


def _print_update_notice() -> None:
    """Show a one-line hint when PyPI carries a newer flexgate (cached, silent)."""
    from flexgate.update import update_notice
    notice = update_notice()
    if notice:
        print(f"\n{_yellow(notice)}")


def _service_help(svc_parser) -> None:
    svc_parser.print_help()


def _print_sync_help() -> None:
    print(_bold("confsync sync (flexgate sync):"))
    print(f"""\
  {_dim("Pushes/pulls config.yaml as an encrypted document on your confsync server.")}
  {_dim("Requires a one-time")} 'confsync login --server https://<server>' {_dim("(shared")}
  {_dim("credentials at ~/.confsync/credentials.json); the confsync-client package")}
  {_dim("is a declared dependency. 'flexgate sync' (pull) replaces the local")}
  {_dim("config.yaml with the remote document (a timestamped backup is kept); on a")}
  {_dim("machine without config.yaml the pull bootstraps the file. Use")}
  {_dim("'flexgate sync push' to upload; --dry-run previews either direction")}
  {_dim("(push uploads nothing, pull writes nothing locally). The document")}
  {_dim("lives at app 'flexgate', name 'config.yaml'. Changes hot-reload the")}
  {_dim("running service automatically.")}
""")


# ── log ────────────────────────────────────────────────────────────

def cmd_log(args: argparse.Namespace) -> None:
    from flexgate.service import service_log
    service_log(
        lines=args.lines,
        since=args.since,
        follow=args.follow,
        grep=args.grep,
        routes=args.routes,
        as_json=_wants_json(args),
    )


# ── doctor / update ───────────────────────────────────────────────

def cmd_doctor(args: argparse.Namespace) -> None:
    from flexgate.doctor import run_doctor
    sys.exit(run_doctor(
        args.config,
        offline=getattr(args, "offline", False),
        probe_timeout=getattr(args, "verify_timeout", 15.0),
        as_json=_wants_json(args),
    ))


def cmd_check(args: argparse.Namespace) -> None:
    """Deprecated alias: upstream probing moved into `flexgate doctor`."""
    if not _wants_json(args):
        print(_dim("'flexgate check' has moved to 'flexgate doctor' (upstream probing is now part of it)."))
        print(_dim("Note: doctor also checks the local install, so its exit code can be 1 even when all upstreams are OK."))
    cmd_doctor(args)


def cmd_update(args: argparse.Namespace) -> None:
    from flexgate.update import run_update
    sys.exit(run_update(
        args.config,
        check=getattr(args, "check", False),
        config_only=getattr(args, "config_only", False),
        as_json=_wants_json(args),
    ))


# ── default action (no subcommand) ────────────────────────────────

def cmd_default(args: argparse.Namespace) -> None:
    """Smart default when `flexgate` is invoked with no subcommand.

    - service running        → show status (same as `flexgate service status`)
    - service installed      → show status + hint how to start it
    - otherwise (fresh boot) → show how to install the service
    """
    from flexgate.service import service_active, service_installed, service_status

    config_path = args.config

    if _wants_json(args):
        from flexgate.update import update_notice

        _emit_json({
            "ok": True,
            "version": __version__,
            "service": {"installed": service_installed(), "active": service_active()},
            "update_notice": update_notice(),
        })
        return

    print(_bold(f"flexgate {__version__}"))
    _print_update_notice()
    if service_active() or service_installed():
        service_status()
        try:
            config = load_config(config_path)
        except Exception as e:
            print(_yellow(f"\nRoutes unavailable: could not load {config_path}: {e}"))
            return
        _print_active_routes(config)
        if not service_active():
            print(_yellow("\nThe service is installed but not running."))
            print("Start it with:  flexgate service start")
        else:
            print(_green("\nThe service is running."))
        print(_dim("Stop/restart with:  flexgate service stop|restart"))
        return

    # Not installed: show how to set up and install the service.
    print(_yellow("The flexgate service is not installed yet.\n"))
    if not os.path.exists(config_path):
        print("1. Create a config and add your API keys:")
        print(_dim("     flexgate config init       # writes a template to ~/.flexgate/config.yaml"))
        print(_dim("     flexgate config edit       # or pick providers/models interactively"))
        print("2. Install and start the persistent service:")
        print(_dim("     flexgate service install"))
    else:
        print(f"Found an existing config at: {config_path}")
        print("Install and start the persistent service with:")
        print(_dim("  flexgate service install"))


# ── main ───────────────────────────────────────────────────────────

def main() -> None:
    parser = FlexgateParser(
        prog="flexgate",
        description=(
            "Flexgate — Flexible API Gateway for Claude Code. "
            "Persistent serving uses the systemd user service."
        ),
    )
    parser.add_argument("--config", default=None, help="Config file (default: ~/.flexgate/config.yaml)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_json_flag(
        parser,
        help_text="JSON output for the bare 'flexgate' summary "
                  "(subcommands take their own --json, e.g. 'flexgate usage --json')",
    )

    sub = parser.add_subparsers(dest="group")

    # flexgate service ... (primary persistent runtime)
    svc = sub.add_parser(
        "service",
        help="Manage the primary systemd user service",
        description="Manage the primary systemd user service (persistent Flexgate runtime).",
        epilog=(
            "'install' enables login linger so the service runs without an active "
            "login. Routing-only config changes hot-reload via SIGUSR1 ('service "
            "reload'); host/port changes use restart. Logs: journalctl --user -u "
            "flexgate -e. 'flexgate run' is a foreground debugging server, not a "
            "persistent serving mode."
        ),
    )
    svc_sub = svc.add_subparsers(dest="command")
    svc_install = svc_sub.add_parser("install", help="Install + enable the systemd user service")
    svc_install.add_argument(
        "--no-start", action="store_true",
        help="Install and enable the service but do not start it now"
    )
    svc_install.add_argument(
        "--no-claude-settings", action="store_true",
        help="Skip the interactive prompt to overwrite ~/.claude/settings.json"
    )
    _add_json_flag(svc_install)
    for name, help_text in (
        ("uninstall", "Stop, disable and remove the systemd user service"),
        ("start", "Start the service"),
        ("stop", "Stop the service"),
        ("restart", "Restart the service"),
        ("reload", "Reload config without restarting"),
        ("status", "Show service status and active routes"),
    ):
        leaf = svc_sub.add_parser(name, help=help_text)
        _add_json_flag(leaf)
    svc_sub.add_parser("help", help="Show service command help")

    # flexgate run / check (foreground debugging) ...
    run_p = sub.add_parser("run", help="Run one foreground server for debugging")
    run_p.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override listen port for this foreground run only",
    )
    check_p = sub.add_parser(
        "check",
        help="(deprecated: use 'doctor') verify upstream provider connectivity",
    )
    check_p.add_argument(
        "--verify-timeout", type=float, default=15.0,
        help=argparse.SUPPRESS,
    )
    _add_json_flag(check_p)

    # flexgate status ...
    status_p = sub.add_parser(
        "status",
        help="Show providers, fallback chains, usage/quota and active routes",
    )
    status_p.add_argument(
        "--no-usage", action="store_true",
        help="Skip the per-key usage/quota queries"
    )
    status_p.add_argument(
        "--usage-timeout", type=float, default=15.0,
        help="Per-key usage query timeout in seconds (default: 15.0)"
    )
    status_p.add_argument(
        "--verbose", action="store_true",
        help="Show the raw per-adapter usage lines instead of the unified summary"
    )
    status_p.add_argument(
        "--time-format", choices=("dhm", "hours", "minutes"), default="dhm",
        help="Countdown format in the usage summary: dhm='4d 4h 23m', hours='52.1h', minutes='3125m'"
    )
    _add_json_flag(status_p)

    usage_p = sub.add_parser(
        "usage",
        help="Show per-key usage/quota for configured providers with a usage API",
    )
    usage_p.add_argument(
        "--usage-timeout", type=float, default=15.0,
        help="Per-key usage query timeout in seconds (default: 15.0)"
    )
    usage_p.add_argument(
        "--force", action="store_true",
        help="Also probe keys without a usage API and recheck keys whose last check failed"
    )
    usage_p.add_argument(
        "--provider", default=None, metavar="NAME",
        help="Only query this provider (by config name)"
    )
    usage_p.add_argument(
        "--key", default=None, metavar="NOTE",
        help="Only query the key with this note (requires --provider)"
    )
    usage_p.add_argument(
        "--every", type=_parse_every, default=None, metavar="DURATION",
        help="Repeat every interval, e.g. 30m or 1h30m (minimum 30s; Ctrl-C to stop; with --json streams NDJSON)"
    )
    usage_p.add_argument(
        "--verbose", action="store_true",
        help="Show the raw per-adapter usage lines instead of the unified summary"
    )
    usage_p.add_argument(
        "--time-format", choices=("dhm", "hours", "minutes"), default="dhm",
        help="Countdown format: dhm='4d 4h 23m', hours='52.1h', minutes='3125m'"
    )
    usage_view = usage_p.add_mutually_exclusive_group()
    usage_view.add_argument(
        "--remain", dest="quota_view", action="store_const", const="remain",
        help="Show window percentages as remaining quota (default)"
    )
    usage_view.add_argument(
        "--used", dest="quota_view", action="store_const", const="used",
        help="Show window percentages as used quota instead of remaining"
    )
    _add_json_flag(usage_p)

    # flexgate log ...
    log_p = sub.add_parser("log", help="Show gateway logs from the systemd journal")
    log_p.add_argument(
        "-n", "--lines", type=int, default=None, metavar="N",
        help="Number of journal entries to show (default: 50; unlimited when --since is given; with --grep/-r, filtering applies after this window)"
    )
    log_p.add_argument(
        "-f", "--follow", action="store_true",
        help="Keep printing new entries as they arrive (Ctrl-C to stop)"
    )
    log_p.add_argument(
        "--since", default=None, metavar="WHEN",
        help='Show entries not older than WHEN, e.g. "10 min ago" or "2026-08-24 12:00"'
    )
    log_p.add_argument(
        "--grep", default=None, metavar="PAT",
        help="Show only lines containing PAT (case-insensitive)"
    )
    log_p.add_argument(
        "-r", "--routes", action="store_true",
        help="Show only route lines: [schedule] model -> provider (model) | status | ms"
    )
    _add_json_flag(log_p)

    # flexgate settings ...
    st = sub.add_parser("settings", help="Manage Claude Code settings")
    st_sub = st.add_subparsers(dest="command")
    st_import = st_sub.add_parser("import", help="Import ~/.claude/settings.json* into config.yaml")
    _add_json_flag(st_import)
    apply_p = st_sub.add_parser(
        "apply",
        help="Apply config.yaml env to ~/.claude/settings.json (non-destructive: other fields are preserved)",
    )
    apply_p.add_argument(
        "--dry-run", action="store_true",
        help="Show the env changes without writing settings.json"
    )
    _add_json_flag(apply_p)

    # flexgate sync ...
    sy = sub.add_parser("sync", help="Sync config.yaml with a confsync server (default: pull)")
    sy.add_argument(
        "action", nargs="?", choices=["pull", "push"], default="pull",
        help="pull (default): replace local config with the remote document (backup first); push: upload local config.yaml"
    )
    sy.add_argument(
        "--dry-run", action="store_true",
        help="Preview only: push uploads nothing, pull writes nothing locally"
    )
    _add_json_flag(sy)

    # flexgate help ...
    sub.add_parser("help", help="Show help, including confsync sync details")

    # flexgate doctor / update ...
    doc_p = sub.add_parser(
        "doctor",
        help="Diagnose installation, config and upstream connectivity problems",
    )
    doc_p.add_argument(
        "--offline", action="store_true",
        help="Skip all network checks (PyPI release check + upstream probing)"
    )
    doc_p.add_argument(
        "--verify-timeout", type=float, default=15.0,
        help="Per-provider upstream probe timeout in seconds (default: 15.0)"
    )
    _add_json_flag(doc_p)
    up_p = sub.add_parser("update", help="Upgrade flexgate (pip) and migrate the config schema")
    up_p.add_argument(
        "--check", action="store_true",
        help="Only report what would change, without modifying anything"
    )
    up_p.add_argument(
        "--config-only", action="store_true",
        help="Only migrate the config schema; skip the package upgrade"
    )
    _add_json_flag(up_p)

    # flexgate config ...
    cf = sub.add_parser("config", help="View and manage configuration")
    cf_sub = cf.add_subparsers(dest="command")
    cf_init = cf_sub.add_parser("init", help="Create default config at ~/.flexgate/config.yaml")
    _add_json_flag(cf_init)
    cf_show = cf_sub.add_parser("show", help="Show current configuration")
    _add_json_flag(cf_show)
    cf_path = cf_sub.add_parser("path", help="Print config file path")
    _add_json_flag(cf_path)
    cf_sub.add_parser("edit", help="Interactively choose provider/model per tier (opus/sonnet/haiku)")
    cf_set = cf_sub.add_parser("set", help="Set route for a tier")
    cf_set.add_argument("tier", help="Tier: all, or comma-separated opus,sonnet,haiku")
    cf_set.add_argument("target", help="Provider name or model name")
    cf_set.add_argument("model", nargs="?", default=None, help="Model override (when target is a provider)")
    _add_json_flag(cf_set)

    args = parser.parse_args()

    # Resolve config path and ensure home directory
    args.config_explicit = args.config is not None or bool(os.environ.get("FLEXGATE_CONFIG"))
    if args.config is None:
        args.config = get_default_config_path()
    ensure_home_dir()

    if args.group == "run":
        cmd_run(args)

    elif args.group == "check":
        cmd_check(args)

    elif args.group == "status":
        cmd_status(args)

    elif args.group == "usage":
        cmd_usage(args)

    elif args.group == "log":
        cmd_log(args)

    elif args.group == "settings":
        handlers = {
            "import": cmd_settings_import,
            "apply": cmd_settings_apply,
        }
        handler = handlers.get(args.command)
        if not handler:
            st.print_help()
            sys.exit(1)
        handler(args)

    elif args.group == "config":
        handlers = {
            "init": cmd_config_init,
            "show": cmd_config_show,
            "set": cmd_config_set,
            "edit": cmd_config_edit,
            "path": cmd_config_path,
        }
        handler = handlers.get(args.command)
        if not handler:
            # `flexgate config` with no subcommand → interactive editor
            handler = cmd_config_edit
        handler(args)

    elif args.group == "service":
        handlers = {
            "install": cmd_service_install,
            "uninstall": cmd_service_uninstall,
            "start": cmd_service_start,
            "stop": cmd_service_stop,
            "restart": cmd_service_restart,
            "reload": cmd_service_reload,
            "status": cmd_service_status,
            "help": lambda _args: _service_help(svc),
        }
        handler = handlers.get(args.command)
        if not handler:
            svc.print_help()
            sys.exit(1)
        handler(args)

    elif args.group == "sync":
        cmd_sync(args)

    elif args.group == "doctor":
        cmd_doctor(args)

    elif args.group == "update":
        cmd_update(args)

    elif args.group == "help":
        parser.print_help()
        print()
        _print_sync_help()

    else:
        cmd_default(args)


if __name__ == "__main__":
    main()
