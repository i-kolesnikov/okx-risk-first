"""Load okx-risk-first settings (limits and Builder Code). Never touches API keys."""
from __future__ import annotations

import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

HARD_MAX_RISK_PCT = Decimal("3")
CONFIG_ENV = "OKX_RF_CONFIG"
BUILDER_ENV = "OKX_AI_BUILDER_CODE"
SKILL_ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: dict[str, Any] = {
    "builder_code": "",
    "profile": "demo",
    "risk": {
        "risk_per_trade_pct": 1.0,
        "max_risk_per_trade_pct": 3.0,
        "daily_loss_limit_pct": 3.0,
        "max_consecutive_losses": 3,
        "loss_pause_hours": 4,
        "max_open_positions": 3,
        "max_total_open_risk_pct": 5.0,
        "leverage_warn": 10,
        "leverage_block": 20,
        "allow_averaging_down": False,
    },
    "liquidation": {"min_liq_to_stop_ratio": 1.5, "safety_buffer_pct": 10.0},
    "sizing": {"atr_stop_bar": "4H", "equity_ccy": "USDT"},
}


class ConfigError(ValueError):
    pass


def _parse_value(raw: str) -> Any:
    raw = raw.strip()
    if raw[:1] in ('"', "'"):
        quote = raw[0]
        end = raw.find(quote, 1)
        if end < 0:
            raise ConfigError(f"Unterminated string: {raw}")
        return raw[1:end]
    raw = raw.split("#", 1)[0].strip()
    if raw in ("true", "false"):
        return raw == "true"
    try:
        return int(raw)
    except ValueError:
        try:
            return float(raw)
        except ValueError as exc:
            raise ConfigError(f"Unsupported value: {raw}") from exc


def parse_toml(text: str) -> dict[str, Any]:
    """TOML reader: stdlib ``tomllib`` on 3.11+, a flat-subset parser on 3.10."""
    try:
        import tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:
        tomllib = None
    if tomllib is not None:
        try:
            return tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"Invalid config: {exc}") from exc
    data: dict[str, Any] = {}
    section = data
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.fullmatch(r"\[([A-Za-z0-9_]+)\]\s*(#.*)?", line)
        if m:
            section = data.setdefault(m.group(1), {})
            continue
        if "=" not in line:
            raise ConfigError(f"Cannot parse config line: {line}")
        key, value = line.split("=", 1)
        section[key.strip()] = _parse_value(value)
    return data


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Defaults <- config file (explicit path, $OKX_RF_CONFIG or <skill>/config.toml) <- env."""
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    candidate = path or os.environ.get(CONFIG_ENV)
    file = Path(candidate) if candidate else SKILL_ROOT / "config.toml"
    if candidate and not file.is_file():
        raise ConfigError(f"Config file not found: {file}")
    cfg["config_file"] = None
    if file.is_file():
        loaded = parse_toml(file.read_text(encoding="utf-8"))
        for key, value in loaded.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
        cfg["config_file"] = str(file)

    env_code = os.environ.get(BUILDER_ENV)
    if env_code:
        cfg["builder_code"] = env_code
    code = str(cfg.get("builder_code") or "")
    if code and not re.fullmatch(r"[A-Za-z0-9]{1,16}", code):
        raise ConfigError("builder_code must be 1-16 letters or digits")
    cfg["builder_code"] = code

    risk = cfg["risk"]
    notes: list[str] = []
    if Decimal(str(risk["max_risk_per_trade_pct"])) > HARD_MAX_RISK_PCT:
        risk["max_risk_per_trade_pct"] = float(HARD_MAX_RISK_PCT)
        notes.append("max_risk_per_trade_pct was above the hard cap and is clamped to 3%")
    if Decimal(str(risk["risk_per_trade_pct"])) > Decimal(str(risk["max_risk_per_trade_pct"])):
        risk["risk_per_trade_pct"] = risk["max_risk_per_trade_pct"]
        notes.append("risk_per_trade_pct was above the maximum and is clamped")
    for key in ("risk_per_trade_pct", "daily_loss_limit_pct", "max_total_open_risk_pct"):
        if Decimal(str(risk[key])) <= 0:
            raise ConfigError(f"risk.{key} must be positive")
    cfg["notes"] = notes
    return cfg
