"""SQLite-backed model registry with seed fallback.

Issue #2008 moves model pins and pricing into a registry that can be read
from DB first, while still falling back to the current hardcoded values when
that DB is absent or briefly unavailable.

This module owns the schema, seed snapshot, and the read helpers used by
pricing and routing code. It stays stdlib-only so system Python can import it.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.shared.cli import repo_root

REGISTRY_DB_ENV = "MODEL_REGISTRY_DB"
REGISTRY_VERSION = 1
REGISTRY_DB_NAME = "model_registry.sqlite3"
REGISTRY_CACHE_KEY = "registry_snapshot"

_SEED_NOW = "2026-12-13T00:00:00Z"

_SEED_MODELS = (
    {
        "id": "ollama:qwen2.5-coder:7b",
        "provider": "ollama",
        "model_id": "qwen2.5-coder:7b",
        "display_name": "Qwen2.5-Coder 7B (fast interactive chat, 16k ctx; prefer 8b+ for tool-calling loops)",
        "status": "active",
        "is_free": 1,
        "context_length": 16384,
        "notes": "Seeded from terminal/pi-config/models.json",
        "created_at": _SEED_NOW,
        "updated_at": _SEED_NOW,
    },
    {
        "id": "ollama:qwen2.5-coder:14b",
        "provider": "ollama",
        "model_id": "qwen2.5-coder:14b",
        "display_name": "Qwen2.5-Coder 14B (deep coding, 16k ctx)",
        "status": "active",
        "is_free": 1,
        "context_length": 16384,
        "notes": "Seeded from terminal/pi-config/models.json",
        "created_at": _SEED_NOW,
        "updated_at": _SEED_NOW,
    },
    {
        "id": "ollama:qwen3:8b",
        "provider": "ollama",
        "model_id": "qwen3:8b",
        "display_name": "Qwen3 8B (general, reasoning; verified tool-calling)",
        "status": "active",
        "is_free": 1,
        "context_length": 16384,
        "notes": "Seeded from terminal/pi-config/models.json; current ask default",
        "created_at": _SEED_NOW,
        "updated_at": _SEED_NOW,
    },
    {
        "id": "ollama:qwen3:14b",
        "provider": "ollama",
        "model_id": "qwen3:14b",
        "display_name": "Qwen3 14B (general, reasoning)",
        "status": "active",
        "is_free": 1,
        "context_length": 16384,
        "notes": "Seeded from terminal/pi-config/models.json",
        "created_at": _SEED_NOW,
        "updated_at": _SEED_NOW,
    },
    {
        "id": "nebius:zai-org/GLM-5.3-Flash",
        "provider": "nebius",
        "model_id": "zai-org/GLM-5.3-Flash",
        "display_name": "GLM-5.3-Flash",
        "status": "active",
        "is_free": 0,
        "context_length": None,
        "notes": "Seeded from pricing rate card and briefing default",
        "created_at": _SEED_NOW,
        "updated_at": _SEED_NOW,
    },
    {
        "id": "nebius:Qwen/Qwen3-235B-A22B-Instruct-2507",
        "provider": "nebius",
        "model_id": "Qwen/Qwen3-235B-A22B-Instruct-2507",
        "display_name": "Qwen3 235B A22B Instruct 2507",
        "status": "active",
        "is_free": 0,
        "context_length": None,
        "notes": "Seeded from pricing rate card",
        "created_at": _SEED_NOW,
        "updated_at": _SEED_NOW,
    },
    {
        "id": "nebius:Qwen/Qwen3-30B-A3B-Instruct-2507",
        "provider": "nebius",
        "model_id": "Qwen/Qwen3-30B-A3B-Instruct-2507",
        "display_name": "Qwen3 30B A3B Instruct 2507",
        "status": "active",
        "is_free": 0,
        "context_length": None,
        "notes": "Seeded from pricing rate card",
        "created_at": _SEED_NOW,
        "updated_at": _SEED_NOW,
    },
    {
        "id": "nebius:zai-org/GLM-5",
        "provider": "nebius",
        "model_id": "zai-org/GLM-5",
        "display_name": "GLM-5",
        "status": "active",
        "is_free": 0,
        "context_length": None,
        "notes": "Seeded from pricing rate card",
        "created_at": _SEED_NOW,
        "updated_at": _SEED_NOW,
    },
    {
        "id": "nebius:nvidia/Nemotron-3_5-Lightning",
        "provider": "nebius",
        "model_id": "nvidia/Nemotron-3_5-Lightning",
        "display_name": "Nemotron 3.5 Lightning",
        "status": "active",
        "is_free": 0,
        "context_length": None,
        "notes": "Seeded from pricing rate card; current triage/resolve pin",
        "created_at": _SEED_NOW,
        "updated_at": _SEED_NOW,
    },
    {
        "id": "nebius:nvidia/Nemotron-3.5-Super-VL",
        "provider": "nebius",
        "model_id": "nvidia/Nemotron-3.5-Super-VL",
        "display_name": "Nemotron 3.5 Super VL",
        "status": "active",
        "is_free": 0,
        "context_length": None,
        "notes": "Seeded from pricing rate card",
        "created_at": _SEED_NOW,
        "updated_at": _SEED_NOW,
    },
)

_SEED_PRICING = (
    {
        "model_id": "zai-org/GLM-5.3-Flash",
        "prompt_per_1m": 0.15,
        "completion_per_1m": 0.50,
        "currency": "USD",
        "effective_from": _SEED_NOW,
        "effective_to": None,
    },
    {
        "model_id": "Qwen/Qwen3-235B-A22B-Instruct-2507",
        "prompt_per_1m": 0.20,
        "completion_per_1m": 0.60,
        "currency": "USD",
        "effective_from": _SEED_NOW,
        "effective_to": None,
    },
    {
        "model_id": "Qwen/Qwen3-30B-A3B-Instruct-2507",
        "prompt_per_1m": 0.10,
        "completion_per_1m": 0.30,
        "currency": "USD",
        "effective_from": _SEED_NOW,
        "effective_to": None,
    },
    {
        "model_id": "zai-org/GLM-5",
        "prompt_per_1m": 1.40,
        "completion_per_1m": 4.40,
        "currency": "USD",
        "effective_from": _SEED_NOW,
        "effective_to": None,
    },
    {
        "model_id": "nvidia/Nemotron-3_5-Lightning",
        "prompt_per_1m": 0.06,
        "completion_per_1m": 0.24,
        "currency": "USD",
        "effective_from": _SEED_NOW,
        "effective_to": None,
    },
    {
        "model_id": "nvidia/Nemotron-3.5-Super-VL",
        "prompt_per_1m": 0.30,
        "completion_per_1m": 0.90,
        "currency": "USD",
        "effective_from": _SEED_NOW,
        "effective_to": None,
    },
)

_SEED_POLICIES = (
    {
        "name": "default",
        "provider": "ollama",
        "rank": 0,
        "requires_free": 1,
        "allow_paid": 0,
        "fallback_order_json": json.dumps(["ollama", "twt"]),
        "enabled": 1,
    },
    {
        "name": "triage",
        "provider": "nebius",
        "rank": 0,
        "requires_free": 0,
        "allow_paid": 1,
        "fallback_order_json": json.dumps(["nebius", "ollama"]),
        "enabled": 1,
    },
    {
        "name": "review",
        "provider": "ollama",
        "rank": 0,
        "requires_free": 1,
        "allow_paid": 0,
        "fallback_order_json": json.dumps(["ollama", "twt", "nebius"]),
        "enabled": 1,
    },
    {
        "name": "briefing",
        "provider": "ollama",
        "rank": 0,
        "requires_free": 1,
        "allow_paid": 0,
        "fallback_order_json": json.dumps(["ollama", "nebius"]),
        "enabled": 1,
    },
    {
        "name": "extract",
        "provider": "nebius",
        "rank": 0,
        "requires_free": 0,
        "allow_paid": 1,
        "fallback_order_json": json.dumps(["nebius", "ollama"]),
        "enabled": 1,
    },
)

_SEED_PIN_HISTORY = (
    {
        "target": "default",
        "old_model_id": None,
        "new_model_id": "qwen3:8b",
        "reason": "Initial backfill from current hardcoded ask default",
        "changed_by": "migration-2008",
        "changed_at": _SEED_NOW,
    },
    {
        "target": "triage",
        "old_model_id": None,
        "new_model_id": "nvidia/Nemotron-3_5-Lightning",
        "reason": "Initial backfill from current hardcoded triage pin",
        "changed_by": "migration-2008",
        "changed_at": _SEED_NOW,
    },
    {
        "target": "review",
        "old_model_id": None,
        "new_model_id": "qwen3:8b",
        "reason": "Initial backfill from current review/default local pin",
        "changed_by": "migration-2008",
        "changed_at": _SEED_NOW,
    },
    {
        "target": "briefing",
        "old_model_id": None,
        "new_model_id": "qwen3:8b",
        "reason": "Initial backfill from current briefing default",
        "changed_by": "migration-2008",
        "changed_at": _SEED_NOW,
    },
    {
        "target": "briefing_nebius",
        "old_model_id": None,
        "new_model_id": "zai-org/GLM-5.3-Flash",
        "reason": "Initial backfill from current briefing Nebius default",
        "changed_by": "migration-2008",
        "changed_at": _SEED_NOW,
    },
    {
        "target": "extract",
        "old_model_id": None,
        "new_model_id": "nvidia/Nemotron-3_5-Lightning",
        "reason": "Initial backfill from current extract/default Nebius pin",
        "changed_by": "migration-2008",
        "changed_at": _SEED_NOW,
    },
)


def db_path(path: str | os.PathLike[str] | None = None) -> Path:
    """Registry DB path, or the override path when supplied."""

    if path is not None:
        return Path(path)
    override = os.environ.get(REGISTRY_DB_ENV, "").strip()
    if override:
        return Path(override)
    return Path(repo_root()) / "data" / REGISTRY_DB_NAME


def _now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _connect(path: Path, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA foreign_keys = ON")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS model_registry (
            id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            model_id TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('active', 'deprecated', 'blocked')),
            is_free INTEGER NOT NULL CHECK(is_free IN (0, 1)),
            context_length INTEGER,
            notes TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS model_pricing (
            model_id TEXT NOT NULL,
            prompt_per_1m REAL NOT NULL,
            completion_per_1m REAL NOT NULL,
            currency TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_to TEXT,
            PRIMARY KEY (model_id, effective_from),
            FOREIGN KEY (model_id) REFERENCES model_registry(model_id)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS model_route_policy (
            name TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            rank INTEGER NOT NULL,
            requires_free INTEGER NOT NULL CHECK(requires_free IN (0, 1)),
            allow_paid INTEGER NOT NULL CHECK(allow_paid IN (0, 1)),
            fallback_order_json TEXT NOT NULL,
            enabled INTEGER NOT NULL CHECK(enabled IN (0, 1))
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS model_pin_history (
            target TEXT NOT NULL,
            old_model_id TEXT,
            new_model_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            changed_by TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            UNIQUE(target, new_model_id, reason, changed_by)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS model_registry_cache (
            cache_key TEXT PRIMARY KEY,
            version INTEGER NOT NULL,
            snapshot_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )


def _seed_table(
    db: sqlite3.Connection, table: str, rows: tuple[dict[str, Any], ...]
) -> int:
    if not rows:
        return 0
    columns = tuple(rows[0].keys())
    placeholders = ", ".join([":" + col for col in columns])
    sql = (
        f"INSERT OR IGNORE INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
    )
    db.executemany(sql, rows)
    return len(rows)


def snapshot_rows(db: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Load the registry snapshot from DB, or return the seed fallback."""

    if db is None:
        try:
            with closing(_connect(db_path(), readonly=True)) as handle:
                return snapshot_rows(handle)
        except Exception:
            return seed_snapshot()
    try:
        cache = db.execute(
            "SELECT version, snapshot_json FROM model_registry_cache WHERE cache_key = ?",
            (REGISTRY_CACHE_KEY,),
        ).fetchone()
        if cache is not None:
            try:
                payload = json.loads(cache[1])
                if isinstance(payload, dict):
                    return payload
            except Exception:
                pass
        payload = {
            "version": int(
                db.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM model_registry_cache"
                ).fetchone()[0]
                or REGISTRY_VERSION
            ),
            "model_registry": [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM model_registry ORDER BY provider, model_id"
                )
            ],
            "model_pricing": [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM model_pricing ORDER BY model_id, effective_from"
                )
            ],
            "model_route_policy": [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM model_route_policy ORDER BY rank, name"
                )
            ],
            "model_pin_history": [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM model_pin_history ORDER BY changed_at, target"
                )
            ],
        }
        return payload
    except Exception:
        return seed_snapshot()


def seed_snapshot() -> dict[str, Any]:
    return {
        "version": REGISTRY_VERSION,
        "model_registry": [dict(row) for row in _SEED_MODELS],
        "model_pricing": [dict(row) for row in _SEED_PRICING],
        "model_route_policy": [dict(row) for row in _SEED_POLICIES],
        "model_pin_history": [dict(row) for row in _SEED_PIN_HISTORY],
    }


def backfill_current_pins(path: str | os.PathLike[str] | None = None) -> dict[str, int]:
    """Create the registry DB and seed the current pins/prices.

    This is the migration-order step #1: add the registry tables and backfill
    the current hardcoded pins/prices without mutating existing rows.
    """

    registry_path = db_path(path)
    with closing(_connect(registry_path)) as db, db:
        _ensure_schema(db)
        counts = {
            "model_registry": _seed_table(db, "model_registry", _SEED_MODELS),
            "model_pricing": _seed_table(db, "model_pricing", _SEED_PRICING),
            "model_route_policy": _seed_table(db, "model_route_policy", _SEED_POLICIES),
            "model_pin_history": _seed_table(
                db, "model_pin_history", _SEED_PIN_HISTORY
            ),
        }
        db.execute(
            "INSERT OR REPLACE INTO model_registry_cache VALUES (?, ?, ?, ?)",
            (
                REGISTRY_CACHE_KEY,
                REGISTRY_VERSION,
                json.dumps(seed_snapshot(), sort_keys=True),
                _now(),
            ),
        )
    return counts


def ensure_backfilled(path: str | os.PathLike[str] | None = None) -> dict[str, int]:
    """Best-effort seed: create and backfill the registry if absent."""

    registry_path = db_path(path)
    try:
        with closing(_connect(registry_path, readonly=True)) as db:
            # If the cache exists, the registry is already seeded enough for reads.
            row = db.execute(
                "SELECT 1 FROM model_registry_cache WHERE cache_key = ?",
                (REGISTRY_CACHE_KEY,),
            ).fetchone()
            if row is not None:
                return {
                    "model_registry": 0,
                    "model_pricing": 0,
                    "model_route_policy": 0,
                    "model_pin_history": 0,
                }
    except Exception:
        pass
    return backfill_current_pins(registry_path)


def model_row(
    model_id: str, *, path: str | os.PathLike[str] | None = None
) -> dict[str, Any] | None:
    """Return one registry row for a model, DB first, then seed fallback."""

    if not isinstance(model_id, str) or not model_id:
        return None
    try:
        with closing(_connect(db_path(path), readonly=True)) as db:
            row = db.execute(
                "SELECT * FROM model_registry WHERE model_id = ? AND status = 'active'",
                (model_id,),
            ).fetchone()
            if row is not None:
                return dict(row)
    except Exception:
        pass
    for row in _SEED_MODELS:
        if row["model_id"] == model_id and row["status"] == "active":
            return dict(row)
    return None


def pricing_row(
    model_id: str, *, path: str | os.PathLike[str] | None = None
) -> dict[str, Any] | None:
    """Return one pricing row for a model, DB first, then seed fallback."""

    if not isinstance(model_id, str) or not model_id:
        return None
    try:
        with closing(_connect(db_path(path), readonly=True)) as db:
            row = db.execute(
                "SELECT * FROM model_pricing WHERE model_id = ? AND effective_to IS NULL ORDER BY effective_from DESC LIMIT 1",
                (model_id,),
            ).fetchone()
            if row is not None:
                return dict(row)
    except Exception:
        pass
    for row in _SEED_PRICING:
        if row["model_id"] == model_id:
            return dict(row)
    return None


def policy_row(
    name: str, *, path: str | os.PathLike[str] | None = None
) -> dict[str, Any] | None:
    """Return one routing-policy row, DB first, then seed fallback."""

    if not isinstance(name, str) or not name:
        return None
    try:
        with closing(_connect(db_path(path), readonly=True)) as db:
            row = db.execute(
                "SELECT * FROM model_route_policy WHERE name = ? AND enabled = 1",
                (name,),
            ).fetchone()
            if row is not None:
                payload = dict(row)
                try:
                    payload["fallback_order"] = json.loads(
                        payload["fallback_order_json"]
                    )
                except Exception:
                    payload["fallback_order"] = []
                return payload
    except Exception:
        pass
    for row in _SEED_POLICIES:
        if row["name"] == name:
            payload = dict(row)
            payload["fallback_order"] = json.loads(payload["fallback_order_json"])
            return payload
    return None


def pin_for(target: str, *, path: str | os.PathLike[str] | None = None) -> str | None:
    """Return the current model pin for a target, DB first, then seed fallback."""

    if not isinstance(target, str) or not target:
        return None
    try:
        with closing(_connect(db_path(path), readonly=True)) as db:
            row = db.execute(
                "SELECT new_model_id FROM model_pin_history WHERE target = ? ORDER BY changed_at DESC LIMIT 1",
                (target,),
            ).fetchone()
            if row is not None and isinstance(row[0], str) and row[0]:
                return row[0]
    except Exception:
        pass
    for row in reversed(_SEED_PIN_HISTORY):
        if row["target"] == target:
            return row["new_model_id"]
    return None


def active_models(
    provider: str | None = None,
    *,
    free_only: bool = False,
    path: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Return active registry models, DB first, then seed fallback."""

    rows: list[dict[str, Any]] = []
    try:
        with closing(_connect(db_path(path), readonly=True)) as db:
            sql = "SELECT * FROM model_registry WHERE status = 'active'"
            params: list[Any] = []
            if isinstance(provider, str) and provider:
                sql += " AND provider = ?"
                params.append(provider)
            if free_only:
                sql += " AND is_free = 1"
            sql += " ORDER BY provider, context_length IS NULL, context_length DESC, model_id"
            rows = [dict(row) for row in db.execute(sql, params)]
    except Exception:
        rows = [dict(row) for row in _SEED_MODELS]
        if isinstance(provider, str) and provider:
            rows = [row for row in rows if row["provider"] == provider]
        if free_only:
            rows = [row for row in rows if row["is_free"] == 1]
        rows.sort(
            key=lambda row: (
                row["provider"],
                row["context_length"] is None,
                -(row["context_length"] or 0),
                row["model_id"],
            )
        )
    return rows


def best_model_for_provider(
    provider: str,
    *,
    free_only: bool = False,
    path: str | os.PathLike[str] | None = None,
) -> str | None:
    """Pick the best active model for a provider from the registry."""

    rows = active_models(provider, free_only=free_only, path=path)
    if not rows:
        return None
    return rows[0]["model_id"]
