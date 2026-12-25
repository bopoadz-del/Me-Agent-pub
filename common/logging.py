"""Structured JSON logging factory (spec Section 9.1 / 10)."""
from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

from common.models.schemas import INPUT_BOUNDS, LogEntry

OPERATIONAL_CONSTRAINTS = {
    "max_disk_gb": 10,
    "log_rotate_mb": 100,
    "log_backups": 5,
    "solo_mode_threshold_days": 7,
    "max_subagent_processes": 8,
    "subagent_default_timeout_sec": 60,
    "mission_queue_max_depth": 100,
    # Boots that may put one unfinished mission back on the queue. A mission
    # the agent dies on every time must not hold the queue for ever.
    "max_mission_resumes": 3,
    "min_secret_length": 32,
    # What one plan step costs, in USD, for the cost gate (a mission whose
    # steps cost more than its max_cost_usd is refused). The agent runs on the
    # owner's own model server, so a step costs nothing unless the owner
    # prices it: STEP_COST_USD overrides this.
    "step_cost_usd": 0.0,
    **INPUT_BOUNDS,
}


class _JsonFormatter(logging.Formatter):
    def __init__(self, component: str) -> None:
        super().__init__()
        self.component = component

    def format(self, record: logging.LogRecord) -> str:
        level = record.levelname
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            level = "INFO"
        trace_id = getattr(record, "trace_id", "-")
        metrics = getattr(record, "metrics", None)
        entry = LogEntry(
            level=level,  # type: ignore[arg-type]
            component=self.component,
            trace_id=str(trace_id),
            message=record.getMessage(),
            metrics=metrics,
        )
        return entry.model_dump_json()


def data_dir() -> Path:
    """Where this process keeps its files: DATA_DIR, read at call time."""
    configured = os.environ.get("DATA_DIR", "").strip()
    return Path(configured or "/data")


def require_secret(name: str, value: Optional[str]) -> str:
    """``value`` when it is a secret long enough to use; RuntimeError naming
    ``name`` otherwise. The length is data (min_secret_length)."""
    floor = int(OPERATIONAL_CONSTRAINTS["min_secret_length"])
    if value is None or not str(value).strip() or len(str(value)) < floor:
        raise RuntimeError(f"{name} must be at least {floor} characters (set and non-empty)")
    return str(value)


def get_logger(component: str) -> logging.Logger:
    """Return a logger emitting one JSON LogEntry line per event."""
    logger = logging.getLogger(f"self-agent.{component}")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    log_dir = data_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    rotate_mb = int(os.environ.get("LOG_ROTATE_MB", OPERATIONAL_CONSTRAINTS["log_rotate_mb"]))
    backups = int(os.environ.get("LOG_BACKUPS", OPERATIONAL_CONSTRAINTS["log_backups"]))
    handler = RotatingFileHandler(
        log_dir / f"{component.replace('.', '_')}.log",
        maxBytes=max(1024, rotate_mb * 1024),
        backupCount=backups,
        encoding="utf-8",
    )
    handler.setFormatter(_JsonFormatter(component))
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def log_event(
    logger: logging.Logger,
    level: str,
    message: str,
    *,
    trace_id: str = "-",
    metrics: Optional[dict[str, float]] = None,
) -> None:
    extra: dict[str, Any] = {"trace_id": trace_id}
    if metrics is not None:
        extra["metrics"] = metrics
    logger.log(getattr(logging, level.upper(), logging.INFO), message, extra=extra)
