"""Immutable runtime settings and paper-mode guard."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from turbo_edge.money import usd_to_micro

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "turbo_edge.db"
DEFAULT_LOG_DIR = PROJECT_ROOT / "logs"
DEFAULT_DASHBOARD_PORT = 8502
DEFAULT_STARTING_EQUITY_USDC = Decimal("40.00")
PORT = 8502


class ConfigError(ValueError):
    """Raised when configuration would violate the paper-only contract."""


@dataclass(frozen=True, slots=True)
class Settings:
    db_path: Path
    log_dir: Path
    dashboard_port: int = DEFAULT_DASHBOARD_PORT
    starting_equity_usdc: int = 40_000_000
    seed: int = 42
    paper_mode: bool = True


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def load_settings(
    env: Mapping[str, str] | None = None,
    *,
    db_path: str | os.PathLike[str] | None = None,
) -> Settings:
    """Load settings from the environment, failing closed unless paper mode is on."""
    source = os.environ if env is None else env
    paper_raw = source.get("TURBO_EDGE_PAPER_MODE", "true")
    if not _parse_bool(paper_raw):
        raise ConfigError(
            "turbo-edge is strictly paper-only: TURBO_EDGE_PAPER_MODE must be true"
        )

    port = int(source.get("TURBO_EDGE_DASHBOARD_PORT", str(DEFAULT_DASHBOARD_PORT)))
    if port != DEFAULT_DASHBOARD_PORT:
        raise ConfigError(f"dashboard port is isolated to {DEFAULT_DASHBOARD_PORT}, got {port}")

    equity_raw = source.get("TURBO_EDGE_STARTING_EQUITY_USDC", str(DEFAULT_STARTING_EQUITY_USDC))
    try:
        equity = usd_to_micro(Decimal(equity_raw))
    except (InvalidOperation, ValueError) as exc:
        raise ConfigError(f"invalid TURBO_EDGE_STARTING_EQUITY_USDC: {equity_raw!r}") from exc
    if equity <= 0:
        raise ConfigError("starting equity must be positive")

    seed_raw = source.get("TURBO_EDGE_SEED", "42")
    try:
        seed = int(seed_raw)
    except ValueError as exc:
        raise ConfigError(f"invalid TURBO_EDGE_SEED: {seed_raw!r}") from exc

    chosen_db = Path(db_path or source.get("TURBO_EDGE_DB_PATH") or DEFAULT_DB_PATH).expanduser()
    log_dir = Path(source.get("TURBO_EDGE_LOG_DIR") or DEFAULT_LOG_DIR).expanduser()

    return Settings(
        db_path=chosen_db,
        log_dir=log_dir,
        dashboard_port=port,
        starting_equity_usdc=equity,
        seed=seed,
        paper_mode=True,
    )
