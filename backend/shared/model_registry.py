"""SQLite-backed model registry.

Issue #2008 makes the configured database authoritative for model pins,
prices, providers, and route policies. Readers do not substitute built-in
model data when the database or a row is missing.

This module owns the schema and the read helpers used by pricing and routing
code. It stays stdlib-only so system Python can import it.

Edit the registry from the command line (migration step 5):

    python3 -m backend.shared.model_registry show
    python3 -m backend.shared.model_registry pin TARGET MODEL --reason WHY
    python3 -m backend.shared.model_registry add-model PROVIDER MODEL [--free]
    python3 -m backend.shared.model_registry price MODEL IN_PER_1M OUT_PER_1M

Every pin change is a new model_pin_history row. Nothing is overwritten.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.shared.cli import repo_root

REGISTRY_DB_ENV = "MODEL_REGISTRY_DB"
REGISTRY_VERSION = 1
REGISTRY_DB_NAME = "model_registry.sqlite3"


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


def snapshot_rows(db: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Load a live snapshot from the configured registry database."""

    if db is None:
        with closing(_connect(db_path(), readonly=True)) as handle:
            return snapshot_rows(handle)
    return {
        "version": REGISTRY_VERSION,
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


def ensure_schema(path: str | os.PathLike[str] | None = None) -> None:
    """Create an empty registry database without inserting model data."""

    with closing(_connect(db_path(path))) as db, db:
        _ensure_schema(db)


def model_row(
    model_id: str, *, path: str | os.PathLike[str] | None = None
) -> dict[str, Any] | None:
    """Return one active registry row, or None when the model is absent."""

    if not isinstance(model_id, str) or not model_id:
        return None
    with closing(_connect(db_path(path), readonly=True)) as db:
        row = db.execute(
            "SELECT * FROM model_registry WHERE model_id = ? AND status = 'active'",
            (model_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def pricing_row(
    model_id: str, *, path: str | os.PathLike[str] | None = None
) -> dict[str, Any] | None:
    """Return the current price row, or None when the model is unpriced."""

    if not isinstance(model_id, str) or not model_id:
        return None
    with closing(_connect(db_path(path), readonly=True)) as db:
        row = db.execute(
            "SELECT * FROM model_pricing WHERE model_id = ? AND effective_to IS NULL ORDER BY effective_from DESC LIMIT 1",
            (model_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def policy_row(
    name: str, *, path: str | os.PathLike[str] | None = None
) -> dict[str, Any] | None:
    """Return one enabled routing-policy row from the registry."""

    if not isinstance(name, str) or not name:
        return None
    with closing(_connect(db_path(path), readonly=True)) as db:
        row = db.execute(
            "SELECT * FROM model_route_policy WHERE name = ? AND enabled = 1",
            (name,),
        ).fetchone()
    if row is None:
        return None
    payload = dict(row)
    payload["fallback_order"] = json.loads(payload["fallback_order_json"])
    return payload


def pin_for(target: str, *, path: str | os.PathLike[str] | None = None) -> str | None:
    """Return the latest model pin for a target, or None when unpinned."""

    if not isinstance(target, str) or not target:
        return None
    with closing(_connect(db_path(path), readonly=True)) as db:
        row = db.execute(
            "SELECT new_model_id FROM model_pin_history WHERE target = ? ORDER BY changed_at DESC, rowid DESC LIMIT 1",
            (target,),
        ).fetchone()
    if row is not None and isinstance(row[0], str) and row[0]:
        return row[0]
    return None


def active_models(
    provider: str | None = None,
    *,
    free_only: bool = False,
    path: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Return active registry models matching the supplied filters."""

    with closing(_connect(db_path(path), readonly=True)) as db:
        sql = "SELECT * FROM model_registry WHERE status = 'active'"
        params: list[Any] = []
        if isinstance(provider, str) and provider:
            sql += " AND provider = ?"
            params.append(provider)
        if free_only:
            sql += " AND is_free = 1"
        sql += " ORDER BY provider, model_id"
        return [dict(row) for row in db.execute(sql, params)]


def set_pin(
    target: str,
    model_id: str,
    reason: str,
    changed_by: str,
    *,
    path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Point a target at a model. Adds one history row and returns it.

    Raises ValueError for a blank field, a pin that is already current,
    or a repeat of a row the history already holds.
    """

    target, model_id, reason, changed_by = (
        str(v or "").strip() for v in (target, model_id, reason, changed_by)
    )
    if not (target and model_id and reason and changed_by):
        raise ValueError("a pin needs a target, a model, a reason and who changed it")
    registry_path = db_path(path)
    ensure_schema(registry_path)
    old = pin_for(target, path=registry_path)
    if old == model_id:
        raise ValueError(f"{target} is already pinned to {model_id}")
    row = {
        "target": target,
        "old_model_id": old,
        "new_model_id": model_id,
        "reason": reason,
        "changed_by": changed_by,
        "changed_at": _now(),
    }
    try:
        with closing(_connect(registry_path)) as db, db:
            db.execute(
                "INSERT INTO model_pin_history VALUES (:target, :old_model_id, "
                ":new_model_id, :reason, :changed_by, :changed_at)",
                row,
            )
    except sqlite3.IntegrityError as exc:
        raise ValueError(
            "the history already has this pin with this reason: give a new reason"
        ) from exc
    return row


def add_model(
    provider: str,
    model_id: str,
    *,
    is_free: bool = False,
    context_length: int | None = None,
    display_name: str = "",
    path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Add an active model row. Raises ValueError when it exists."""

    provider, model_id = str(provider or "").strip(), str(model_id or "").strip()
    if not (provider and model_id):
        raise ValueError("a model needs a provider and a model id")
    registry_path = db_path(path)
    ensure_schema(registry_path)
    now = _now()
    row = {
        "id": f"{provider}:{model_id}",
        "provider": provider,
        "model_id": model_id,
        "display_name": display_name.strip() or model_id,
        "status": "active",
        "is_free": 1 if is_free else 0,
        "context_length": context_length,
        "notes": "Added with the registry CLI",
        "created_at": now,
        "updated_at": now,
    }
    try:
        with closing(_connect(registry_path)) as db, db:
            db.execute(
                "INSERT INTO model_registry VALUES (:id, :provider, :model_id, "
                ":display_name, :status, :is_free, :context_length, :notes, "
                ":created_at, :updated_at)",
                row,
            )
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"{model_id} is already in the registry") from exc
    return row


def set_price(
    model_id: str,
    prompt_per_1m: float,
    completion_per_1m: float,
    *,
    path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Give a registered model a new price from now on. The old price
    row is kept and closed. Raises ValueError for an unknown model or
    a negative price."""

    model_id = str(model_id or "").strip()
    prices = (float(prompt_per_1m), float(completion_per_1m))
    if not all(0 <= p < float("inf") for p in prices):
        raise ValueError("prices are dollars per 1M tokens, zero or more")
    registry_path = db_path(path)
    ensure_schema(registry_path)
    now = _now()
    row = {
        "model_id": model_id,
        "prompt_per_1m": prices[0],
        "completion_per_1m": prices[1],
        "currency": "USD",
        "effective_from": now,
        "effective_to": None,
    }
    with closing(_connect(registry_path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        known = db.execute(
            "SELECT 1 FROM model_registry WHERE model_id = ?", (model_id,)
        ).fetchone()
        if known is None:
            raise ValueError(f"{model_id} is not in the registry: add-model it first")
        db.execute(
            "UPDATE model_pricing SET effective_to = ? WHERE model_id = ? "
            "AND effective_to IS NULL",
            (now, model_id),
        )
        db.execute(
            "INSERT OR REPLACE INTO model_pricing VALUES (:model_id, "
            ":prompt_per_1m, :completion_per_1m, :currency, :effective_from, "
            ":effective_to)",
            row,
        )
    return row


def describe(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Where the registry lives and what it says now: every pin with
    its latest change, and every current price."""

    registry_path = db_path(path)
    with closing(_connect(registry_path, readonly=True)) as db:
        history = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM model_pin_history ORDER BY changed_at, rowid"
            )
        ]
        prices = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM model_pricing WHERE effective_to IS NULL "
                "ORDER BY model_id"
            )
        ]
    pins = {row["target"]: row for row in history}
    return {
        "path": str(registry_path),
        "source": "database",
        "pins": [pins[target] for target in sorted(pins)],
        "prices": prices,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m backend.shared.model_registry",
        description="Show or edit the model registry.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("show", help="print every pin and current price")
    pin = commands.add_parser("pin", help="point a target at a model")
    pin.add_argument("target")
    pin.add_argument("model")
    pin.add_argument("--reason", required=True)
    pin.add_argument("--by", default=os.environ.get("USER") or "operator")
    add = commands.add_parser("add-model", help="add a model row")
    add.add_argument("provider")
    add.add_argument("model")
    add.add_argument("--free", action="store_true")
    add.add_argument("--context", type=int)
    add.add_argument("--name", default="")
    price = commands.add_parser("price", help="set dollars per 1M tokens from now on")
    price.add_argument("model")
    price.add_argument("prompt_per_1m", type=float)
    price.add_argument("completion_per_1m", type=float)
    args = parser.parse_args(argv)
    try:
        if args.command == "show":
            report = describe()
            print(f"registry: {report['path']} ({report['source']})")
            for row in report["pins"]:
                print(
                    f"pin   {row['target']} -> {row['new_model_id']}  "
                    f"({row['changed_at']}, {row['changed_by']}: {row['reason']})"
                )
            for row in report["prices"]:
                print(
                    f"price {row['model_id']}  in ${row['prompt_per_1m']:g}  "
                    f"out ${row['completion_per_1m']:g}  per 1M tokens"
                )
        elif args.command == "pin":
            row = set_pin(args.target, args.model, args.reason, args.by)
            print(f"{row['target']}: {row['old_model_id']} -> {row['new_model_id']}")
        elif args.command == "add-model":
            row = add_model(
                args.provider,
                args.model,
                is_free=args.free,
                context_length=args.context,
                display_name=args.name,
            )
            print(f"added {row['id']}")
        else:
            row = set_price(args.model, args.prompt_per_1m, args.completion_per_1m)
            print(f"{row['model_id']}: priced from {row['effective_from']}")
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
