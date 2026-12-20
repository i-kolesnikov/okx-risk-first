import json
from decimal import Decimal as Dec

import pytest

import execute
from conftest import FIXTURES
from execute import new_run_id, split_sizes
from okx_client import OkxClient, OkxError, OkxSafetyError, is_read_only

NOW = 1797775200000
CODE = "TESTCODE01"


class FakeExchange(OkxClient):
    """Reads come from the recorded fixtures; writes are simulated in memory."""

    def __init__(self, fill="full", pos_mode="long_short_mode", reject=None, bids=None,
                 reject_ord_type=None, live=False, profile="demo"):
        super().__init__(profile=profile, replay_dir=FIXTURES, live=live)
        self.fill, self.pos_mode, self.reject = fill, pos_mode, reject or {}
        self.reject_ord_type = reject_ord_type or {}
        self.writes: list[list[str]] = []
        self.orders: dict[str, dict] = {}
        self.bids = list(bids or [])
        self.n = 0

    @staticmethod
    def opt(args, name, default=None):
        for i, a in enumerate(args):
            if a == name:
                return args[i + 1]
            if a.startswith(name + "="):
                return a.split("=", 1)[1]
        return default

    def run(self, args, allow_write=False):
        self._check(args, allow_write)
        words = [a for a in args if not a.startswith("--")]
        if is_read_only(args):
            if words[:2] in (["swap", "get"], ["spot", "get"]):
                cl = self.opt(args, "--clOrdId")
                if cl not in self.orders:
                    raise OkxError("Order does not exist")
                return [dict(self.orders[cl])]
            if words[:2] == ["account", "config"]:
                row = super().run(args)[0]
                return [{**row, "acctLv": "2", "posMode": self.pos_mode}]
            if words[:2] == ["market", "ticker"] and self.bids:
                row = super().run(args)[0]
                bid = self.bids.pop(0) if len(self.bids) > 1 else self.bids[0]
                return [{**row, "bidPx": bid, "askPx": str(Dec(bid) + Dec("0.01"))}]
            return super().run(args)
        self.writes.append(list(args))
        kind = " ".join(words[:3] if words[1] == "algo" else words[:2])
        if kind in self.reject:
            return [{"sCode": "51000", "sMsg": self.reject[kind]}]
        if self.opt(args, "--ordType") in self.reject_ord_type:
            return [{"sCode": "51000", "sMsg": self.reject_ord_type[self.opt(args, "--ordType")]}]
        if kind in ("swap place", "spot place"):
            self.n += 1
            cl, sz, ord_type = self.opt(args, "--clOrdId"), self.opt(args, "--sz"), self.opt(args, "--ordType")
            filled = sz if ord_type == "market" or self.fill == "full" else (
                "0" if self.fill == "none" else str(Dec(sz) / 2))
            self.orders[cl] = {
                "ordId": str(1000 + self.n), "clOrdId": cl, "sz": sz, "px": self.opt(args, "--px", ""),
                "accFillSz": filled, "avgPx": self.opt(args, "--px", "61.31"),
                "state": "filled" if filled == sz else ("live" if filled == "0" else "partially_filled"),
                "tag": self.opt(args, "--aiBuilderCode"),
                "attachAlgoOrds": [{"slTriggerPx": self.opt(args, "--slTriggerPx"),
                                    "slOrdPx": self.opt(args, "--slOrdPx"),
                                    "tpTriggerPx": self.opt(args, "--tpTriggerPx", "")}],
            }
            return [{"ordId": self.orders[cl]["ordId"], "clOrdId": cl, "sCode": "0", "sMsg": ""}]
        if kind == "swap amend":
            for o in self.orders.values():
                if o["ordId"] == self.opt(args, "--ordId"):
                    o["px"] = self.opt(args, "--newPx")
            return [{"sCode": "0"}]
        if kind == "swap cancel":
            for o in self.orders.values():
                if o["ordId"] == self.opt(args, "--ordId"):
                    o["state"] = "canceled"
            return [{"sCode": "0"}]
        return [{"sCode": "0", "algoId": "9", "algoClOrdId": self.opt(args, "--clOrdId", "")}]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("OKX_AI_BUILDER_CODE", CODE)
    monkeypatch.setenv("OKX_RF_REPLAY_DIR", str(FIXTURES))
    monkeypatch.delenv("OKX_RF_CONFIG", raising=False)


BASE = ["--inst", "SOL-USDT-SWAP", "--side", "long", "--stop", "-2%", "--risk", "1%"]


def run(capsys, client, *extra, base=BASE):
    code = execute.main([*base, *extra, "--poll", "0", "--timeout", "0.05"], client=client)
    return code, json.loads(capsys.readouterr().out)


def argv_of(out, purpose):
    return [c["argv"] for c in out["commands"] if c["purpose"] == purpose]


# ── helpers ──────────────────────────────────────────────────────────────────
def test_run_id_and_split():
    rid = new_run_id(NOW)
    assert rid.startswith("rf") and rid.isalnum() and len(rid) <= 12
    assert len(rid + "e1") <= 32
    lot = Dec("0.01")
    assert split_sizes(Dec("38.73"), [Dec("0.5"), Dec("0.5")], lot) == [Dec("19.36"), Dec("19.37")]
    assert sum(split_sizes(Dec("10"), [Dec(1) / 3] * 3, lot)) == Dec("10")
    assert split_sizes(Dec("10"), [Dec("0.3")], lot) == [Dec("3.00")]


# ── preview: nothing is sent without --confirm ───────────────────────────────
def test_preview_sends_nothing(env, capsys):
    fx = FakeExchange()
    code, out = run(capsys, fx, "--tp", "50%@+5%, 50%@2R")
    assert code == 0 and out["stage"] == "preview" and out["confirm_required"] and not out["sent"]
    assert fx.writes == []
    assert out["builder_code"] == CODE and out["demo"] is True
    assert [c["purpose"] for c in out["commands"]] == ["entry", "take_profit", "take_profit"]
    assert out["guard"]["open"]["count"] == 0 and out["plan"]["size"]["sz"] == 38.73


def test_entry_command_has_stop_builder_code_and_rf_id(env, capsys):
    _, out = run(capsys, FakeExchange(), "--tp", "50%@+5%, 50%@2R")
    entry = argv_of(out, "entry")[0]
    opt = FakeExchange.opt
    assert entry[:2] == ["swap", "place"]
    assert opt(entry, "--slTriggerPx") == "60.08" and "--slOrdPx=-1" in entry
    assert opt(entry, "--slTriggerPxType") == "mark"
    assert opt(entry, "--aiBuilderCode") == CODE
    assert opt(entry, "--clOrdId").startswith("rf") and opt(entry, "--clOrdId").isalnum()
    assert opt(entry, "--posSide") == "long" and opt(entry, "--tdMode") == "cross"
    assert opt(entry, "--ordType") == "market" and opt(entry, "--sz") == "38.73"
    assert "--tpTriggerPx" not in entry                      # several TPs go as separate orders
    assert out["commands"][0]["command"].startswith("okx --profile demo --demo swap place")
    for tp in argv_of(out, "take_profit"):
        assert tp[:3] == ["swap", "algo", "place"] and opt(tp, "--side") == "sell"
        assert opt(tp, "--aiBuilderCode") == CODE and opt(tp, "--clOrdId").startswith("rf")
        assert opt(tp, "--posSide") == "long" and "--reduceOnly" not in tp
    assert [opt(t, "--sz") for t in argv_of(out, "take_profit")] == ["19.36", "19.37"]


def test_single_take_profit_rides_on_the_entry(env, capsys):
    _, out = run(capsys, FakeExchange(pos_mode="net_mode"), "--tp", "2R")
    assert [c["purpose"] for c in out["commands"]] == ["entry"]
    entry = argv_of(out, "entry")[0]
    assert FakeExchange.opt(entry, "--tpTriggerPx") == "63.77" and "--tpOrdPx=-1" in entry
    assert "--posSide" not in entry                          # one-way mode


def test_net_mode_take_profits_are_reduce_only(env, capsys):
    _, out = run(capsys, FakeExchange(pos_mode="net_mode"), "--tp", "50%@+5%, 50%@2R")
    assert all("--reduceOnly" in tp and "--posSide" not in tp for tp in argv_of(out, "take_profit"))


def test_short_and_leverage_change(env, capsys):
    base = ["--inst", "BTC-USDT-SWAP", "--side", "short", "--stop", "-1.5%", "--mgn-mode", "isolated"]
    _, out = run(capsys, FakeExchange(), "--tp", "50%roe", "--leverage", "5", base=base)
    assert [c["purpose"] for c in out["commands"]] == ["set_leverage", "entry"]
    lev = out["commands"][0]["argv"]
    assert lev == ["swap", "leverage", "--instId", "BTC-USDT-SWAP", "--lever", "5",
                   "--mgnMode", "isolated", "--posSide", "short"]
    entry = argv_of(out, "entry")[0]
    opt = FakeExchange.opt
    assert opt(entry, "--side") == "sell" and opt(entry, "--posSide") == "short"
    assert opt(entry, "--tpTriggerPx") == "42300.9" and opt(entry, "--slTriggerPx") == "47706"
    assert out["liquidation_tier"]["source"].startswith("fallback")      # no BTC tiers recorded
    same, out2 = run(capsys, FakeExchange(), "--tp", "50%roe", "--leverage", "3", base=base)
    assert [c["purpose"] for c in out2["commands"]] == ["entry"]         # already 3x


# ── blocks are never sent ────────────────────────────────────────────────────
def test_missing_builder_code_blocks(env, capsys, monkeypatch):
    monkeypatch.delenv("OKX_AI_BUILDER_CODE")
    monkeypatch.setattr(execute, "load_config", lambda path=None: {
        **__import__("rf_config").load_config(path), "builder_code": "", "config_file": None})
    fx = FakeExchange()
    code, out = run(capsys, fx, "--confirm")
    assert code == 2 and "builder_code_missing" in [b["code"] for b in out["block_reasons"]]
    assert fx.writes == [] and out["commands"] == []


@pytest.mark.parametrize("extra,expected", [
    (["--risk", "5%"], "risk_above_hard_max"),
    (["--leverage", "25", "--mgn-mode", "isolated"], "leverage_above_block"),
    (["--leverage", "20", "--mgn-mode", "isolated", "--stop", "-4.5%"], "liquidation_before_stop"),
])
def test_blocked_plans_are_not_sent_even_with_confirm(env, capsys, extra, expected):
    fx = FakeExchange()
    base = ["--inst", "SOL-USDT-SWAP", "--side", "long", "--stop", "-2%"]
    code, out = run(capsys, fx, *extra, "--confirm", base=base)
    assert code == 2 and out["blocked"] and not out["sent"]
    assert expected in [b["code"] for b in out["block_reasons"]]
    assert fx.writes == []


def test_stop_is_mandatory(env, capsys):
    # no --stop: the default ATR stop is used, never "no stop"
    code, out = run(capsys, FakeExchange(), base=["--inst", "SOL-USDT-SWAP", "--side", "long"])
    assert code == 0 and "default 1.5 x ATR" in out["plan"]["stop"]["basis"]
    assert FakeExchange.opt(out["commands"][0]["argv"], "--slTriggerPx")
    code, out = run(capsys, FakeExchange(), base=["--inst", "SOL-USDT-SWAP", "--side", "long", "--stop", "70"])
    assert code == 1 and "profit side" in out["error"]


def test_client_refuses_writes_without_allow_write(env):
    with pytest.raises(OkxSafetyError):
        FakeExchange().run(["swap", "place", "--instId", "SOL-USDT-SWAP"])


# ── sending ──────────────────────────────────────────────────────────────────
def test_market_with_two_take_profits(env, capsys):
    fx = FakeExchange()
    code, out = run(capsys, fx, "--tp", "50%@+5%, 50%@2R, move_sl_to_be_after_tp1", "--confirm")
    assert code == 0 and out["ok"] and out["sent"] and out["fully_filled"]
    kinds = [" ".join(w[:3]) if w[1] == "algo" else " ".join(w[:2]) for w in fx.writes]
    assert kinds == ["swap place", "swap algo place", "swap algo place"]
    order = out["orders"][0]
    assert order["builder_code_on_order"] and order["stop_attached"] and order["clOrdId_has_rf_prefix"]
    assert order["tag"] == CODE and order["state"] == "filled"
    assert all(FakeExchange.opt(w, "--aiBuilderCode") == CODE for w in fx.writes)
    assert out["follow_up"] and "Break-even (tp1)" in out["follow_up"][0]


def test_entry_rejection_stops_everything(env, capsys):
    fx = FakeExchange(reject={"swap place": "Insufficient margin"})
    code, out = run(capsys, fx, "--tp", "50%@+5%, 50%@2R", "--confirm")
    assert code == 1 and not out["ok"] and "Insufficient margin" in out["errors"][0]
    assert len(fx.writes) == 1                               # no take-profits after a failed entry


def test_take_profit_failure_is_reported_but_stop_stays(env, capsys):
    fx = FakeExchange(reject={"swap algo place": "Trigger price too close"})
    code, out = run(capsys, fx, "--tp", "50%@+5%, 50%@2R", "--confirm")
    assert code == 1 and len(out["errors"]) == 2
    assert "still protected by the stop-loss" in out["errors"][0]
    assert out["orders"][0]["stop_attached"]


def test_post_only_unfilled_is_cancelled(env, capsys):
    fx = FakeExchange(fill="none")
    code, out = run(capsys, fx, "--mode", "post_only", "--tp", "50%@+5%, 50%@2R", "--confirm")
    kinds = [" ".join(w[:2]) for w in fx.writes]
    assert kinds == ["swap place", "swap cancel"]
    assert code == 1 and out["filled_sz"] == "0" and "not filled" in out["note"]
    entry = fx.writes[0]
    assert FakeExchange.opt(entry, "--ordType") == "post_only"
    assert FakeExchange.opt(entry, "--px") == "61.3"          # best bid: a maker price for a long
    assert out["plan"]["fees"]["entry_rate"] == 0.0002


def test_post_only_partial_fill_scales_take_profits(env, capsys):
    fx = FakeExchange(fill="half")
    code, out = run(capsys, fx, "--mode", "post_only", "--tp", "50%@+5%, 50%@2R", "--confirm")
    filled = Dec(out["filled_sz"])
    tps = [w for w in fx.writes if w[:3] == ["swap", "algo", "place"]]
    assert 0 < filled < Dec(out["planned_sz"]) and not out["fully_filled"]
    assert sum(Dec(FakeExchange.opt(t, "--sz")) for t in tps) == filled


def test_post_only_fallback_market_completes_the_size(env, capsys):
    fx = FakeExchange(fill="none")
    code, out = run(capsys, fx, "--mode", "post_only", "--tp", "2R", "--fallback-market", "--confirm")
    kinds = [" ".join(w[:2]) for w in fx.writes]
    assert kinds == ["swap place", "swap cancel", "swap place"]
    market = fx.writes[-1]
    opt = FakeExchange.opt
    assert opt(market, "--ordType") == "market" and opt(market, "--slTriggerPx") and opt(market, "--aiBuilderCode") == CODE
    assert opt(market, "--clOrdId").endswith("m1") and out["fully_filled"] and code == 0


def test_ladder_places_three_maker_orders_and_follows_price(env, capsys):
    fx = FakeExchange(fill="none", bids=["61.30", "61.36", "61.36"])
    code, out = execute.main([*BASE, "--mode", "ladder", "--tp", "2R", "--confirm",
                              "--poll", "0", "--timeout", "0.2"], client=fx), None
    out = json.loads(capsys.readouterr().out)
    places = [w for w in fx.writes if w[:2] == ["swap", "place"]]
    opt = FakeExchange.opt
    assert [opt(p, "--px") for p in places] == ["61.3", "61.28", "61.26"]
    assert all(opt(p, "--ordType") == "post_only" and opt(p, "--slTriggerPx") for p in places)
    assert sum(Dec(opt(p, "--sz")) for p in places) == Dec(out["planned_sz"])
    assert len({opt(p, "--clOrdId") for p in places}) == 3
    amends = [w for w in fx.writes if w[:2] == ["swap", "amend"]]
    assert amends and opt(amends[0], "--newPx") == "61.36"    # followed the bid up
    assert [w[:2] for w in fx.writes][-3:] == [["swap", "cancel"]] * 3   # timeout: cancel the rest


def test_ladder_never_chases_beyond_the_limit(env, capsys):
    fx = FakeExchange(fill="none", bids=["61.30", "65.00", "65.00"])
    execute.main([*BASE, "--mode", "ladder", "--confirm", "--poll", "0", "--timeout", "0.2",
                  "--max-chase-pct", "0.3"], client=fx)
    capsys.readouterr()
    amends = [w for w in fx.writes if w[:2] == ["swap", "amend"]]
    top = max(Dec(FakeExchange.opt(a, "--newPx")) for a in amends)
    assert top <= Dec("61.30") * Dec("1.003")


def test_ladder_preview_shape(env, capsys):
    _, out = run(capsys, FakeExchange(), "--mode", "ladder", "--ladder-steps", "2")
    assert out["ladder"]["steps"] == 2 and len(argv_of(out, "entry")) == 2
    code, out = run(capsys, FakeExchange(), "--mode", "ladder", "--ladder-steps", "5")
    assert code == 1 and "2 or 3" in out["error"]


def test_rejected_entry_is_not_reported_as_sent(env, capsys):
    fx = FakeExchange(reject={"swap place": "This API Key does not have trading permission"})
    code, out = run(capsys, fx, "--tp", "2R", "--preset", "none", "--confirm")
    assert code == 1 and out["ok"] is False and out["sent"] is False
    assert out["steps"] == [] and "Entry failed" in out["errors"][0]
    assert [w[:2] for w in fx.writes] == [["swap", "place"]]      # one attempt, no exits placed
