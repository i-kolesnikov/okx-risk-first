import pytest

import rf_config
from rf_config import ConfigError, load_config, parse_toml


def test_defaults_without_a_file(monkeypatch, tmp_path):
    monkeypatch.delenv("OKX_RF_CONFIG", raising=False)
    monkeypatch.delenv("OKX_AI_BUILDER_CODE", raising=False)
    monkeypatch.setattr(rf_config, "SKILL_ROOT", tmp_path)
    cfg = load_config()
    assert cfg["config_file"] is None and cfg["profile"] == "demo" and cfg["builder_code"] == ""
    assert cfg["risk"]["risk_per_trade_pct"] == 1.0 and cfg["risk"]["max_open_positions"] == 3


def test_example_config_matches_defaults(monkeypatch):
    monkeypatch.delenv("OKX_AI_BUILDER_CODE", raising=False)
    cfg = load_config(rf_config.SKILL_ROOT / "config.example.toml")
    for section in ("risk", "liquidation", "sizing"):
        assert cfg[section] == rf_config.DEFAULTS[section]
    assert cfg["builder_code"] == "" and not cfg["notes"]


def test_file_overrides_and_hard_cap(tmp_path, monkeypatch):
    monkeypatch.delenv("OKX_AI_BUILDER_CODE", raising=False)
    path = tmp_path / "config.toml"
    path.write_text('builder_code = "Abc123"\n[risk]\nrisk_per_trade_pct = 4\n'
                    'max_risk_per_trade_pct = 10.0\nmax_open_positions = 5\n')
    cfg = load_config(path)
    assert cfg["builder_code"] == "Abc123" and cfg["risk"]["max_open_positions"] == 5
    assert cfg["risk"]["max_risk_per_trade_pct"] == 3.0            # cannot be raised above 3
    assert cfg["risk"]["risk_per_trade_pct"] == 3.0 and len(cfg["notes"]) == 2
    assert cfg["risk"]["daily_loss_limit_pct"] == 3.0              # untouched keys keep defaults


def test_env_builder_code_wins_and_is_validated(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('builder_code = "fromfile"\n')
    monkeypatch.setenv("OKX_AI_BUILDER_CODE", "FromEnv9")
    assert load_config(path)["builder_code"] == "FromEnv9"
    monkeypatch.setenv("OKX_AI_BUILDER_CODE", "bad-code!")
    with pytest.raises(ConfigError, match="1-16"):
        load_config(path)


def test_missing_explicit_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")


def test_fallback_parser_for_python_310(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def no_tomllib(name, *a, **k):
        if name == "tomllib":
            raise ModuleNotFoundError(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_tomllib)
    text = (rf_config.SKILL_ROOT / "config.example.toml").read_text()
    data = parse_toml(text)
    assert data["profile"] == "demo" and data["builder_code"] == ""
    assert data["risk"]["allow_averaging_down"] is False and data["risk"]["leverage_block"] == 20
    assert data["sizing"]["atr_stop_bar"] == "4H" and data["liquidation"]["safety_buffer_pct"] == 10.0
    with pytest.raises(ConfigError):
        parse_toml("just words")
