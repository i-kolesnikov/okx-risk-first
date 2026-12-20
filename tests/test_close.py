"""close.py: closing orders carry the Builder Code and need --confirm (simulated exchange)."""
import json

import pytest

import close
from okx_client import is_read_only
from test_execute import CODE, FakeExchange, env  # noqa: F401

INST = "SOL-USDT-SWAP"


class CloseExchange(FakeExchange):
    def __init__(self, positions, algos=(), stuck=False, **kw):
        super().__init__(**kw)
        self.positions, self.algos, self.stuck = list(positions), list(algos), stuck

    def run(self, args, allow_write=False):
        words = [a for a in args if not a.startswith("--")]
        if words[:2] == ["account", "positions"]:
            return [dict(p) for p in self.positions]
        if words[:3] == ["swap", "algo", "orders"]:
            return [a for a in self.algos if a["ordType"] == self.opt(args, "--ordType")]
        if is_read_only(args):
            return super().run(args, allow_write)
        self._check(args, allow_write)
        self.writes.append(list(args))
        if words[:2] == ["swap", "close"]:
            side = self.opt(args, "--posSide", "net")
            if not self.stuck:
                self.positions = [p for p in self.positions if p["posSide"] != side]
            return [{"instId": INST, "posSide": side}]
        if words[:3] == ["swap", "algo", "cancel"]:
            self.algos = [a for a in self.algos if a["algoId"] != self.opt(args, "--algoId")]
            return [{"sCode": "0"}]
        raise AssertionError(f"unexpected write {args}")


def pos(side="long", sz="39.7"):
    return {"instId": INST, "posSide": side, "pos": sz, "avgPx": "59.8", "upl": "12.3",
            "mgnMode": "isolated"}


def algo(algo_id, side="long", ord_type="conditional"):
    return {"algoId": algo_id, "instId": INST, "posSide": side, "ordType": ord_type}


def run(capsys, fx, *argv):
    code = close.main(["--inst", INST, *argv], client=fx)
    return code, json.loads(capsys.readouterr().out)


def test_preview_sends_nothing_and_shows_the_command(env, capsys):
    fx = CloseExchange([pos()])
    code, out = run(capsys, fx)
    assert code == 0 and out["stage"] == "preview" and out["sent"] is False and not fx.writes
    assert out["environment"] == "demo" and out["builder_code"] == CODE
    cmd = out["positions"][0]["command"]
    assert " --demo swap close " in cmd and f"--aiBuilderCode {CODE}" in cmd and "--posSide long" in cmd


def test_confirm_closes_with_builder_code_and_cancels_pending_algos(env, capsys):
    fx = CloseExchange([pos()], [algo("1"), algo("2", ord_type="move_order_stop"), algo("3", side="short")])
    code, out = run(capsys, fx, "--confirm")
    assert code == 0 and out["ok"] and out["sent"] and out["algos_cancelled"] == 2
    closes = [w for w in fx.writes if w[:2] == ["swap", "close"]]
    assert len(closes) == 1 and fx.opt(closes[0], "--aiBuilderCode") == CODE
    assert fx.opt(closes[0], "--mgnMode") == "isolated" and "--autoCxl" in closes[0]
    assert [a["algoId"] for a in fx.algos] == ["3"]


def test_side_filter_closes_one_side_only(env, capsys):
    fx = CloseExchange([pos("long"), pos("short", "5")])
    code, out = run(capsys, fx, "--side", "short", "--confirm")
    assert code == 0 and out["closed"] == [{"side": "short", "pos": "5"}]
    assert [p["posSide"] for p in fx.positions] == ["long"]


def test_net_mode_omits_pos_side(env, capsys):
    fx = CloseExchange([pos("net", "-3")])
    code, out = run(capsys, fx, "--confirm")
    assert code == 0 and out["closed"][0]["side"] == "short"
    assert "--posSide" not in fx.writes[0]


def test_no_position_or_no_code_blocks(env, capsys, monkeypatch):
    fx = CloseExchange([])
    code, out = run(capsys, fx, "--confirm")
    assert code == 2 and out["block_reasons"][0]["code"] == "no_open_position" and not fx.writes
    monkeypatch.delenv("OKX_AI_BUILDER_CODE")
    fx = CloseExchange([pos()])
    code, out = run(capsys, fx, "--confirm")
    assert code == 2 and out["block_reasons"][0]["code"] == "builder_code_missing" and not fx.writes


def test_position_still_open_is_reported_as_failure(env, capsys):
    fx = CloseExchange([pos()], stuck=True)
    code, out = run(capsys, fx, "--confirm")
    assert code == 1 and not out["ok"] and out["still_open"] == ["39.7"]


def test_live_flag_without_opt_in_sends_nothing(env, capsys):
    fx = CloseExchange([pos()], live=True)
    code, out = run(capsys, fx, "--live", "--confirm")
    assert code == 1 and "Live mode is not enabled" in out["error"] and not fx.writes


def test_spot_is_refused(env, capsys):
    fx = CloseExchange([])
    code = close.main(["--inst", "SOL-USDT", "--confirm"], client=fx)
    assert code == 1 and "swap and futures" in json.loads(capsys.readouterr().out)["error"]
