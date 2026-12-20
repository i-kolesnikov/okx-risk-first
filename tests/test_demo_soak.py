"""The demo series runner, against a simulated exchange (no network, no real orders)."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import demo_soak  # noqa: E402
from okx_client import is_read_only  # noqa: E402
from test_execute import CODE, FakeExchange, env  # noqa: E402,F401


class SoakExchange(FakeExchange):
    """Adds positions and pending algo orders on top of the order simulator."""

    def __init__(self, existing=None, stuck=False, no_permission=(), **kw):
        super().__init__(**kw)
        self.no_permission = set(no_permission)
        self.pos: dict[str, dict] = dict(existing or {})
        self.algos: dict[str, list[dict]] = {}
        self.stuck = stuck
        self.max_open = 0

    def run(self, args, allow_write=False):
        words = [a for a in args if not a.startswith("--")]
        inst = self.opt(args, "--instId")
        if words[:2] == ["account", "positions"]:
            self._check(args, allow_write)
            return [dict(p, instId=i) for i, p in self.pos.items()]
        if words[:3] == ["swap", "algo", "orders"]:
            self._check(args, allow_write)
            return [a for a in self.algos.get(inst, [])
                    if not self.opt(args, "--ordType") or a["ordType"] == self.opt(args, "--ordType")]
        if words[:2] == ["swap", "get-leverage"]:
            self._check(args, allow_write)
            return [{"instId": inst, "lever": "3", "mgnMode": "cross", "posSide": "long"},
                    {"instId": inst, "lever": "3", "mgnMode": "cross", "posSide": "short"}]
        if words[:2] == ["market", "candles"] and "4H" in args and words[2] != "SOL-USDT-SWAP":
            return super().run(["market", "candles", words[2], "--bar", "1Dutc", "--limit", "30"])
        if is_read_only(args):
            return super().run(args, allow_write)
        if words[:2] == ["swap", "close"]:
            self._check(args, allow_write)
            self.writes.append(list(args))
            assert self.opt(args, "--aiBuilderCode") == CODE and "--autoCxl" in args
            if not self.stuck:
                self.pos.pop(inst, None)
            return [{"instId": inst}]
        if words[:3] == ["swap", "algo", "cancel"]:
            self._check(args, allow_write)
            self.writes.append(list(args))
            self.algos[inst] = [a for a in self.algos.get(inst, [])
                                if a["algoId"] != self.opt(args, "--algoId")]
            return [{"sCode": "0"}]
        if words[:2] == ["swap", "place"] and inst in self.no_permission:
            self._check(args, allow_write)
            raise demo_soak.OkxError("Error: This API Key does not have trading permission for the Crypto")
        out = super().run(args, allow_write)
        if words[:2] == ["swap", "place"] and out[0].get("sCode") == "0":
            side = self.opt(args, "--posSide", "net")
            self.pos[inst] = {"pos": self.opt(args, "--sz"), "posSide": side, "mgnMode": "cross"}
            self.algos.setdefault(inst, []).append(
                {"algoId": f"s{len(self.writes)}", "instId": inst, "ordType": "conditional", "tag": CODE})
            self.max_open = max(self.max_open, len(self.pos))
        if words[:3] == ["swap", "algo", "place"] and out[0].get("sCode") == "0":
            self.algos.setdefault(inst, []).append(
                {"algoId": f"a{len(self.writes)}", "instId": inst,
                 "ordType": self.opt(args, "--ordType", "conditional"),
                 "tag": self.opt(args, "--aiBuilderCode")})
        return out


INSTS = "SOL-USDT-SWAP,BTC-USDT-SWAP"


def soak(capsys, fx, tmp_path, *extra):
    log = tmp_path / "soak.jsonl"
    code = demo_soak.main(["--insts", INSTS, "--batch", "2", "--pause", "0", "--log", str(log),
                           *extra], client=fx)
    lines = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    return code, json.loads(capsys.readouterr().out), lines


def test_series_opens_a_batch_then_closes_it_and_repeats(env, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(demo_soak.time, "sleep", lambda s: None)
    fx = SoakExchange()
    code, out, lines = soak(capsys, fx, tmp_path, "--count", "6")
    assert code == 0, out
    assert out["ok"] and out["environment"] == "demo" and out["cycles"] == 6 and out["passed"] == 6
    assert fx.max_open == 2 and fx.pos == {} and not any(fx.algos.values())
    assert len(lines) == 6 and [x["batch"] for x in lines] == [1, 1, 2, 2, 3, 3]
    assert all(x["checks"]["builder_code_on_entry"] and x["checks"]["stop_attached"]
               and x["checks"]["builder_code_on_algos"] and x["cleanup"]["flat"] for x in lines)
    assert {x["side"] for x in lines} == {"long", "short"}
    assert len({x["variant"] for x in lines}) == 5
    assert sum(1 for w in fx.writes if w[:2] == ["swap", "close"]) == 6


def test_series_skips_instruments_that_are_in_use(env, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(demo_soak.time, "sleep", lambda s: None)
    mine = {"pos": "39.7", "posSide": "long", "mgnMode": "cross"}
    fx = SoakExchange(existing={"SOL-USDT-SWAP": dict(mine)})
    code, out, lines = soak(capsys, fx, tmp_path, "--count", "3")
    assert code == 0 and out["instruments_busy"] == ["SOL-USDT-SWAP"]
    assert out["instruments_used"] == ["BTC-USDT-SWAP"] and out["max_open_test_positions"] == 1
    assert fx.pos == {"SOL-USDT-SWAP": mine}                     # the owner's position is untouched
    assert not any("SOL-USDT-SWAP" in w for w in fx.writes)

    all_busy = SoakExchange(existing={"SOL-USDT-SWAP": dict(mine), "BTC-USDT-SWAP": dict(mine)})
    code, out, lines = soak(capsys, all_busy, tmp_path, "--count", "3", "--log", "")
    assert code == 1 and "already has a position" in out["error"] and all_busy.writes == []


def test_instrument_without_permission_is_replaced_not_counted(env, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(demo_soak.time, "sleep", lambda s: None)
    fx = SoakExchange(no_permission={"SOL-USDT-SWAP"})
    code, out, lines = soak(capsys, fx, tmp_path, "--count", "4")
    assert code == 0, out
    assert out["cycles"] == 4 and out["sent"] == 4 and out["passed"] == 4
    assert out["instruments_unavailable"] == ["SOL-USDT-SWAP"]
    assert out["instruments_used"] == ["BTC-USDT-SWAP"]
    skipped = [x for x in lines if x["n"] is None]
    assert len(skipped) == 1 and skipped[0]["result"] == "instrument_unavailable"
    assert [x["n"] for x in lines if x["n"]] == [1, 2, 3, 4]


def test_series_stops_when_nothing_can_be_traded(env, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(demo_soak.time, "sleep", lambda s: None)
    fx = SoakExchange(no_permission={"SOL-USDT-SWAP", "BTC-USDT-SWAP"})
    code, out, lines = soak(capsys, fx, tmp_path, "--count", "4")
    assert code == 1 and out["sent"] == 0 and "no candidate instrument" in out["stopped"] and "permission" in out["stopped"]
    assert fx.pos == {}


def test_series_stops_when_a_batch_cannot_be_closed(env, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(demo_soak.time, "sleep", lambda s: None)
    fx = SoakExchange(stuck=True)
    code, out, lines = soak(capsys, fx, tmp_path, "--count", "6")
    assert code == 1 and not out["ok"] and out["cycles"] == 2 and "not fully closed" in out["stopped"]


def test_series_never_runs_on_a_live_client(env, capsys, tmp_path):
    fx = SoakExchange(live=True)
    code, out, lines = soak(capsys, fx, tmp_path, "--count", "2")
    assert code == 1 and "demo account only" in out["error"] and fx.writes == []


def test_series_needs_a_builder_code(env, capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("OKX_AI_BUILDER_CODE")
    fx = SoakExchange()
    code, out, _ = soak(capsys, fx, tmp_path, "--count", "2")
    assert code == 1 and "Builder Code" in out["error"] and fx.writes == []
