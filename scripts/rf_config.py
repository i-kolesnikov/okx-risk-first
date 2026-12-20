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
    "profile": "",
    "default_preset": "swing",
    "presets": {
        # 1R = entry->stop distance = the money at risk. Intraday and swing, not scalping.
        "intraday": {"risk_pct": 0.75, "tp": "30%@2R, 70%@4R", "be_after": "tp1",
                     "min_rr_warn": 2.0, "max_target_atr_daily": 3.0},
        "swing": {"risk_pct": 1.0, "tp": "25%@2R, 25%@4R, 50%@trail2.5atr", "be_after": "2R",
                  "min_rr_warn": 3.0, "max_target_atr_daily": 0.0},
        "runner": {"risk_pct": 0.5, "tp": "20%@3R, 80%@trail3atr", "be_after": "tp1",
                   "min_rr_warn": 3.0, "max_target_atr_daily": 0.0},
    },
    "risk": {
        "risk_per_trade_pct": 1.0,
        "max_risk_per_trade_pct": 3.0,
        "daily_loss_limit_pct": 3.0,
        "max_consecutive_losses": 5,
        "min_rr_block": 1.5,
        "loss_pause_hours": 4,
        "open_positions_warn": 5,       # no cap; warn above this many open positions
        "max_total_open_risk_pct": 5.0,
        "leverage_warn": 10,
        "leverage_block": 20,
        "allow_averaging_down": False,
    },
    "liquidation": {"min_liq_to_stop_ratio": 1.5, "safety_buffer_pct": 10.0},
    "sizing": {"atr_stop_bar": "4H", "equity_ccy": "USDT"},
    "stop": {"default_atr_mult": 1.5, "min_atr_mult_warn": 0.5},
    # Live trading is off unless the user turns it on here AND passes --live per command.
    "live": {"enabled": False, "profile": "", "max_risk_per_trade_pct": 1.0},
}

LIVE_BANNER = "LIVE ACCOUNT. REAL MONEY. Every order needs the user's explicit yes."
PRESET_KEYS = ("risk_pct", "tp", "be_after", "min_rr_warn", "max_target_atr_daily")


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
        m = re.fullmatch(r"\[([A-Za-z0-9_.]+)\]\s*(#.*)?", line)
        if m:
            section = data
            for part in m.group(1).split("."):
                section = section.setdefault(part, {})
            continue
        if "=" not in line:
            raise ConfigError(f"Cannot parse config line: {line}")
        key, value = line.split("=", 1)
        section[key.strip()] = _parse_value(value)
    return data


def _copy(value: Any) -> Any:
    return {k: _copy(v) for k, v in value.items()} if isinstance(value, dict) else value


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value


def normalize_be_after(value: Any) -> str:
    """``tp1`` | ``<k>R`` | ``off``."""
    s = str(value).strip().lower().replace(" ", "")
    if s in ("off", "none", "no", "false", ""):
        return "off"
    if s == "tp1":
        return "tp1"
    m = re.fullmatch(r"(\d+(?:\.\d+)?)r", s)
    if m and Decimal(m.group(1)) > 0:
        return f"{m.group(1)}R"
    raise ConfigError(f"be_after must be tp1, <k>R (e.g. 2R) or off, got '{value}'")


def resolve_preset(
    cfg: dict[str, Any], name: str | None = None, *, risk: str | None = None,
    tp: str | None = None, be_after: str | None = None,
) -> dict[str, Any]:
    """Pick a preset and apply command-line overrides (any explicit value wins)."""
    chosen = (name or cfg.get("default_preset") or "").strip().lower()
    presets = cfg.get("presets", {})
    if chosen in ("", "none", "off"):
        base: dict[str, Any] = {"risk_pct": cfg["risk"]["risk_per_trade_pct"], "tp": None,
                                "be_after": "off", "min_rr_warn": 0.0,
                                "max_target_atr_daily": 3.0}
        chosen = "none"
    elif chosen in presets:
        base = dict(presets[chosen])
        for key in PRESET_KEYS:
            if key not in base:
                raise ConfigError(f"Preset '{chosen}' has no '{key}'")
    else:
        raise ConfigError(f"Unknown preset '{chosen}' (available: {', '.join(sorted(presets))})")
    max_pct = Decimal(str(cfg["risk"]["max_risk_per_trade_pct"]))
    if Decimal(str(base["risk_pct"])) > max_pct:
        raise ConfigError(f"Preset '{chosen}' risks more than the {max_pct}% per-trade maximum")
    overridden = [k for k, v in (("risk", risk), ("tp", tp), ("be_after", be_after)) if v]
    return {
        "name": chosen,
        "risk": risk or f"{base['risk_pct']}%",
        "risk_pct": float(base["risk_pct"]),
        "tp": tp or base["tp"],
        "be_after": normalize_be_after(be_after if be_after else base["be_after"]),
        "be_after_explicit": bool(be_after),
        "min_rr_warn": float(base["min_rr_warn"]),
        "max_target_atr_daily": float(base["max_target_atr_daily"]),
        "overridden": overridden,
    }


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Defaults <- config file (explicit path, $OKX_RF_CONFIG or <skill>/config.toml) <- env."""
    cfg = _copy(DEFAULTS)
    candidate = path or os.environ.get(CONFIG_ENV)
    file = Path(candidate) if candidate else SKILL_ROOT / "config.toml"
    if candidate and not file.is_file():
        raise ConfigError(f"Config file not found: {file}")
    cfg["config_file"] = None
    if file.is_file():
        loaded = parse_toml(file.read_text(encoding="utf-8"))
        _merge(cfg, loaded)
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
    for name, preset in cfg["presets"].items():
        if Decimal(str(preset.get("risk_pct", 0))) <= 0:
            raise ConfigError(f"presets.{name}.risk_pct must be positive")
        if Decimal(str(preset["risk_pct"])) > Decimal(str(risk["max_risk_per_trade_pct"])):
            preset["risk_pct"] = risk["max_risk_per_trade_pct"]
            notes.append(f"presets.{name}.risk_pct was above the maximum and is clamped")
        normalize_be_after(preset.get("be_after", "off"))
    cfg["notes"] = notes
    return cfg


def select_environment(cfg: dict[str, Any], live: bool = False,
                       profile: str | None = None) -> dict[str, Any]:
    """Pick demo (default) or live and return the keyword arguments for OkxClient.

    Live needs two explicit steps by the user: ``[live] enabled = true`` in config.toml and
    ``--live`` on the command. In live mode the per-trade risk cap is lowered to
    ``live.max_risk_per_trade_pct`` (never above the normal cap). ``cfg`` is updated in place.
    """
    live_cfg = cfg["live"]
    if not live:
        cfg["environment"] = "demo"
        return {"profile": profile if profile is not None else cfg["profile"], "live": False}
    if live_cfg.get("enabled") is not True:
        raise ConfigError(
            "Live mode is not enabled. The user turns it on themselves: set `enabled = true` "
            "under [live] in config.toml. Without it every command runs on the demo account."
        )
    risk = cfg["risk"]
    cap = Decimal(str(live_cfg.get("max_risk_per_trade_pct", 1.0)))
    if cap <= 0:
        raise ConfigError("live.max_risk_per_trade_pct must be positive")
    cap = min(cap, Decimal(str(risk["max_risk_per_trade_pct"])))
    risk["max_risk_per_trade_pct"] = float(cap)
    if Decimal(str(risk["risk_per_trade_pct"])) > cap:
        risk["risk_per_trade_pct"] = float(cap)
    for name, preset in cfg["presets"].items():
        if Decimal(str(preset["risk_pct"])) > cap:
            preset["risk_pct"] = float(cap)
            cfg["notes"].append(f"presets.{name}.risk_pct is clamped to the live cap of {cap}%")
    cfg["environment"] = "live"
    chosen = profile if profile is not None else (live_cfg.get("profile") or cfg["profile"])
    return {"profile": chosen, "live": True}


def environment_fields(live: bool) -> dict[str, Any]:
    """Fields every script adds to its JSON so the account in use is never ambiguous."""
    if live:
        return {"environment": "live", "banner": LIVE_BANNER}
    return {"environment": "demo"}


def check_client_environment(client: Any, live: bool) -> None:
    if bool(getattr(client, "live", False)) != bool(live):
        raise ConfigError("Client environment does not match the --live flag")
