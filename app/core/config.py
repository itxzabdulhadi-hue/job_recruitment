"""Configuration loading: YAML + ${ENV} substitution + validation.

Design rule (spec §6): config over hardcoding. Every knob the operator might
change lives in config/config.yaml; secrets only ever come from the environment.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


class ConfigError(RuntimeError):
    pass


def _substitute(value: Any) -> Any:
    """Recursively replace ${VAR} / ${VAR:-default} with environment values."""
    if isinstance(value, str):
        def repl(m: re.Match[str]) -> str:
            var, default = m.group(1), m.group(2)
            env = os.environ.get(var)
            if env is not None and env != "":
                return env
            if default is not None:
                return default
            raise ConfigError(
                f"Missing required environment variable {var!r} "
                f"(no default given in config.yaml)"
            )
        return _ENV_PATTERN.sub(repl, value)
    if isinstance(value, dict):
        return {k: _substitute(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute(v) for v in value]
    return value


@dataclass(frozen=True)
class Config:
    raw: dict[str, Any]
    path: Path

    # ---- ergonomic accessors -------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def require(self, dotted: str) -> Any:
        sentinel = object()
        value = self.get(dotted, sentinel)
        if value is sentinel:
            raise ConfigError(f"Missing required config key: {dotted}")
        return value

    @property
    def mode(self) -> str:
        return str(self.get("app.mode", "demo")).lower()

    @property
    def is_demo(self) -> bool:
        return self.mode == "demo"

    @property
    def data_dir(self) -> Path:
        p = Path(self.get("app.data_dir", "runtime"))
        p = p if p.is_absolute() else REPO_ROOT / p
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def template(self) -> dict[str, str]:
        return self.get("templates.email", {}) or {}

    def email_template(self, name: str) -> dict[str, str]:
        tpl = self.template.get(name)
        if not tpl:
            raise ConfigError(f"Unknown email template: {name}")
        return tpl


def validate(cfg: Config) -> list[str]:
    """Fail fast on config that would silently produce bad behaviour."""
    problems: list[str] = []

    weights = cfg.get("matching.weights", {})
    required_dims = {"skills", "location", "schedule", "certifications", "salary", "language"}
    missing = required_dims - set(weights)
    if missing:
        problems.append(f"matching.weights missing dimensions: {sorted(missing)}")
    if weights and abs(sum(weights.values()) - 1.0) > 1e-6:
        problems.append(f"matching.weights must sum to 1.0 (got {sum(weights.values()):.4f})")

    stages = cfg.get("crm.pipeline_stages", [])
    if not stages:
        problems.append("crm.pipeline_stages must not be empty")

    for flag in ("flows.flags.employer_email_autosend", "flows.flags.auto_advance_pipeline"):
        if cfg.get(flag) is None:
            problems.append(f"missing safety flag {flag} — human-in-the-loop requires it")

    if cfg.get("privacy.require_consent_before_sharing") is None:
        problems.append("privacy.require_consent_before_sharing must be set")

    providers = {str(cfg.get("crm.provider", "")).lower()}
    if not providers & {"airtable", "hubspot", "demo"}:
        problems.append(f"unsupported crm.provider: {cfg.get('crm.provider')}")

    return problems


_CACHE: Config | None = None


def load(path: str | os.PathLike[str] | None = None, *, force: bool = False) -> Config:
    global _CACHE
    if _CACHE is not None and not force and path is None:
        return _CACHE
    cfg_path = Path(path) if path else REPO_ROOT / "config" / "config.yaml"
    if not cfg_path.is_absolute():
        cfg_path = REPO_ROOT / cfg_path
    if not cfg_path.exists():
        raise ConfigError(f"config file not found: {cfg_path}")
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    cfg = Config(raw=_substitute(raw), path=cfg_path)
    problems = validate(cfg)
    if problems:
        raise ConfigError("Invalid configuration:\n  - " + "\n  - ".join(problems))
    if path is None:
        _CACHE = cfg
    return cfg
