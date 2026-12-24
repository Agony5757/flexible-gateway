"""Version snapshots for cc-switch imports.

Each import/restore writes an immutable copy of Flexgate's ``config.yaml``
under ``<config dir>/ccswitch-history/`` and records metadata in
``index.json``.  Snapshot files contain the same secrets as config.yaml, so
the directory/files are created with owner-only permissions.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import os
import secrets
import tempfile

_HISTORY_DIR_NAME = "ccswitch-history"
_INDEX_FILENAME = "index.json"
_INDEX_VERSION = 1
MAX_SNAPSHOTS = 50


def history_dir_for(config_path: str) -> str:
    parent = os.path.dirname(os.path.abspath(config_path)) or "."
    return os.path.join(parent, _HISTORY_DIR_NAME)


def _index_path(config_path: str) -> str:
    return os.path.join(history_dir_for(config_path), _INDEX_FILENAME)


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


def _new_snapshot_id() -> str:
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{stamp}_{secrets.token_hex(3)}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def empty_index() -> dict:
    return {"version": _INDEX_VERSION, "current_id": None, "managed": {}, "snapshots": []}


def load_import_index(config_path: str) -> dict:
    path = _index_path(config_path)
    if not os.path.exists(path):
        return empty_index()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        raise ValueError(f"import history index is unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("import history index is not a JSON object")
    snapshots = data.get("snapshots")
    if not isinstance(snapshots, list):
        snapshots = []
    data["snapshots"] = [s for s in snapshots if isinstance(s, dict) and s.get("id")]
    managed = data.get("managed")
    data["managed"] = managed if isinstance(managed, dict) else {}
    data.setdefault("version", _INDEX_VERSION)
    data.setdefault("current_id", None)
    return data


def save_import_index(config_path: str, index: dict) -> None:
    directory = history_dir_for(config_path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    target = os.path.join(directory, _INDEX_FILENAME)
    fd, tmp = tempfile.mkstemp(prefix=".index-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(index, f, ensure_ascii=False, indent=2)
            f.write("\n")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _snapshot_path(config_path: str, snapshot: dict) -> str:
    filename = os.path.basename(str(snapshot.get("config_file") or ""))
    if not filename:
        raise ValueError("snapshot has no config file")
    return os.path.join(history_dir_for(config_path), filename)


def read_snapshot_bytes(config_path: str, snapshot: dict) -> bytes:
    path = _snapshot_path(config_path, snapshot)
    with open(path, "rb") as f:
        return f.read()


def get_snapshot(index: dict, snapshot_id: str) -> dict | None:
    for snapshot in index.get("snapshots") or []:
        if isinstance(snapshot, dict) and snapshot.get("id") == snapshot_id:
            return snapshot
    return None


def _prune_snapshots(config_path: str, index: dict, keep: int = MAX_SNAPSHOTS) -> None:
    snapshots = index.get("snapshots") or []
    current_id = index.get("current_id")
    while len(snapshots) > keep:
        victim_index = None
        for i, snapshot in enumerate(snapshots):
            if snapshot.get("id") != current_id:
                victim_index = i
                break
        if victim_index is None:
            break
        victim = snapshots.pop(victim_index)
        try:
            os.unlink(_snapshot_path(config_path, victim))
        except OSError:
            pass


def capture_snapshot(
    config_path: str,
    index: dict,
    *,
    kind: str,
    config_bytes: bytes | None = None,
    provider_names: list[str] | None = None,
    source: dict | None = None,
    summary: dict | None = None,
    managed: dict | None = None,
    note: str = "",
) -> dict:
    if config_bytes is None:
        with open(config_path, "rb") as f:
            config_bytes = f.read()
    directory = history_dir_for(config_path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    snapshot_id = _new_snapshot_id()
    filename = snapshot_id + ".yaml"
    file_path = os.path.join(directory, filename)
    fd, tmp = tempfile.mkstemp(prefix=".snap-", suffix=".yaml", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(config_bytes)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, file_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    providers = [str(name) for name in (provider_names or [])]
    entry = {
        "id": snapshot_id,
        "created_at": _now_iso(),
        "kind": kind,
        "note": note,
        "config_file": filename,
        "config_sha256": sha256_bytes(config_bytes),
        "providers": providers,
        "provider_count": len(providers),
        "source": copy.deepcopy(source) if isinstance(source, dict) else {},
        "summary": copy.deepcopy(summary) if isinstance(summary, dict) else {},
        "managed": copy.deepcopy(managed) if isinstance(managed, dict) else {},
    }
    snapshots = index.setdefault("snapshots", [])
    snapshots.append(entry)
    _prune_snapshots(config_path, index)
    return entry


def ensure_current_snapshot(
    config_path: str,
    index: dict,
    *,
    kind: str,
    provider_names: list[str] | None = None,
    source: dict | None = None,
    summary: dict | None = None,
) -> dict | None:
    """Capture the current config unless an identical snapshot already exists."""
    if not os.path.exists(config_path):
        return None
    with open(config_path, "rb") as f:
        current_bytes = f.read()
    sha = sha256_bytes(current_bytes)
    for snapshot in index.get("snapshots") or []:
        if isinstance(snapshot, dict) and snapshot.get("config_sha256") == sha:
            return snapshot
    return capture_snapshot(
        config_path,
        index,
        kind=kind,
        config_bytes=current_bytes,
        provider_names=provider_names,
        source=source,
        summary=summary,
        managed=index.get("managed") or {},
    )


def _public_snapshot(snapshot: dict, active_id: str | None) -> dict:
    return {
        "id": snapshot.get("id"),
        "created_at": snapshot.get("created_at"),
        "kind": snapshot.get("kind") or "snapshot",
        "note": snapshot.get("note") or "",
        "config_sha256": snapshot.get("config_sha256"),
        "providers": list(snapshot.get("providers") or []),
        "provider_count": int(snapshot.get("provider_count") or len(snapshot.get("providers") or [])),
        "source": copy.deepcopy(snapshot.get("source") or {}),
        "summary": copy.deepcopy(snapshot.get("summary") or {}),
        "active": snapshot.get("id") == active_id,
    }


def current_config_sha256(config_path: str) -> str | None:
    if not os.path.exists(config_path):
        return None
    try:
        with open(config_path, "rb") as f:
            return sha256_bytes(f.read())
    except OSError:
        return None


def public_history(config_path: str, index: dict) -> dict:
    current_sha = current_config_sha256(config_path)
    active_id = None
    if current_sha:
        for snapshot in reversed(index.get("snapshots") or []):
            if isinstance(snapshot, dict) and snapshot.get("config_sha256") == current_sha:
                active_id = snapshot.get("id")
                break
    snapshots = [
        _public_snapshot(snapshot, active_id)
        for snapshot in reversed(index.get("snapshots") or [])
        if isinstance(snapshot, dict)
    ]
    return {
        "active_snapshot_id": active_id,
        "current_config_sha256": current_sha,
        "managed_providers": sorted(str(name) for name in (index.get("managed") or {}).keys()),
        "snapshots": snapshots,
    }
