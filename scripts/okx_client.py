"""Thin wrapper around the OKX Agent Trade Kit CLI (``okx``).

This module is the single point where the skill talks to the exchange.
Every call runs ``okx [--profile <profile>] --demo <command...> --json`` in a
subprocess and returns the parsed JSON (the OKX ``data`` array). A client built
with ``live=True`` sends ``--live`` instead of ``--demo``.

Safety rules enforced here:

* Demo by default. ``--demo`` is always passed, so even a mis-named profile
  cannot reach the live exchange. The live exchange is reached only by a client
  created with ``live=True``; the scripts create one only when the config has
  ``[live] enabled = true`` and the command carries ``--live``
  (see ``rf_config.select_environment``). Callers can never pass ``--live`` or
  ``--demo`` as a command argument.
* Read-only by default. Write commands (orders, leverage changes, ...) are
  refused unless the caller passes ``allow_write=True``. Only ``execute.py``
  and ``close.py`` do that, and only after the user confirmed the preview.
* The client never reads ``~/.okx/config.toml`` and never calls
  ``okx config show``. Credentials stay inside the CLI.

Offline replay: set ``OKX_RF_REPLAY_DIR`` (or pass ``replay_dir``) to a folder
with recorded responses. The file name is the command without option names,
joined with ``_``: ``market ticker SOL-USDT-SWAP`` -> ``market_ticker_SOL-USDT-SWAP.json``.
Tests use this, so they need neither network nor credentials.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

REPLAY_ENV = "OKX_RF_REPLAY_DIR"

# (module, action) pairs that only read data.
_READ_ACTIONS = {
    "market": None,  # every market command is read-only
    "account": {
        "balance", "balance-all", "asset-balance", "positions", "positions-history",
        "bills", "fees", "config", "max-size", "max-avail-size", "max-withdrawal",
    },
    "swap": {"positions", "orders", "get", "fills", "get-leverage"},
    "futures": {"positions", "orders", "get", "fills", "get-leverage"},
    "spot": {"orders", "get", "fills"},
    "option": {"orders", "get", "positions", "fills", "instruments", "greeks"},
}
_READ_ALGO_ACTIONS = {"orders"}

# Commands the skill must never run, whatever the caller asks for.
_FORBIDDEN = {
    ("config",), ("auth",), ("account", "transfer"), ("account", "set-position-mode"),
}


class OkxError(RuntimeError):
    """The okx CLI failed or returned something that is not JSON."""


class OkxSafetyError(OkxError):
    """The command was refused by the client's own safety rules."""


def inst_type_of(inst_id: str) -> str:
    """Infer the OKX instType from an instrument id."""
    parts = inst_id.upper().split("-")
    if len(parts) == 2:
        return "SPOT"
    if len(parts) == 3 and parts[2] == "SWAP":
        return "SWAP"
    if len(parts) == 3 and re.fullmatch(r"\d{6}", parts[2]):
        return "FUTURES"
    if len(parts) == 5 and parts[4] in ("C", "P"):
        return "OPTION"
    raise OkxError(f"Cannot infer instrument type from '{inst_id}'")


def is_read_only(args: Sequence[str]) -> bool:
    words = [a for a in args if not a.startswith("--")]
    if not words:
        return False
    module = words[0]
    if module not in _READ_ACTIONS:
        return False
    allowed = _READ_ACTIONS[module]
    if allowed is None:
        return True
    if len(words) < 2:
        return False
    if words[1] == "algo":
        return len(words) >= 3 and words[2] in _READ_ALGO_ACTIONS
    return words[1] in allowed


def replay_name(args: Sequence[str]) -> str:
    """File name used for a recorded response of ``args``."""
    return "_".join(a for a in args if not a.startswith("--")) + ".json"


class OkxClient:
    def __init__(
        self,
        profile: str = "",
        okx_bin: str = "okx",
        replay_dir: str | os.PathLike[str] | None = None,
        timeout: float = 30.0,
        live: bool = False,
    ) -> None:
        # Empty profile = the CLI's default profile (plain ``okx --demo ...``).
        profile = profile or ""
        if profile and not re.fullmatch(r"[A-Za-z0-9_.-]+", profile):
            raise OkxSafetyError(f"Invalid profile name '{profile}'")
        self.profile = profile
        self.live = bool(live)
        self.okx_bin = okx_bin
        self.timeout = timeout
        replay = replay_dir if replay_dir is not None else os.environ.get(REPLAY_ENV)
        self.replay_dir = Path(replay) if replay else None

    # ── low level ────────────────────────────────────────────────────────────
    def _check(self, args: Sequence[str], allow_write: bool) -> None:
        if not args or any(not isinstance(a, str) for a in args):
            raise OkxSafetyError("Command must be a non-empty list of strings")
        if any(a in ("--profile", "--demo", "--live", "--json") for a in args):
            raise OkxSafetyError(
                "--profile/--demo/--live/--json are set by the client, do not pass them")
        words = tuple(a for a in args if not a.startswith("--"))
        for bad in _FORBIDDEN:
            if words[: len(bad)] == bad:
                raise OkxSafetyError(f"'okx {' '.join(bad)}' is never run by this skill")
        if not is_read_only(args) and not allow_write:
            raise OkxSafetyError(
                f"'okx {' '.join(words[:3])}' changes state; it needs allow_write=True "
                "(only execute.py and close.py do that, after user confirmation)"
            )

    def command_line(self, args: Sequence[str]) -> list[str]:
        head = [self.okx_bin, "--profile", self.profile] if self.profile else [self.okx_bin]
        return [*head, "--live" if self.live else "--demo", *args, "--json"]

    @property
    def environment(self) -> str:
        return "live" if self.live else "demo"

    def run(self, args: Sequence[str], allow_write: bool = False) -> Any:
        """Run one okx command and return its parsed JSON output."""
        self._check(args, allow_write)

        if self.replay_dir is not None:
            if not is_read_only(args):
                raise OkxSafetyError("Replay mode cannot run write commands")
            path = self.replay_dir / replay_name(args)
            if not path.is_file():
                raise OkxError(f"No recorded response for 'okx {' '.join(args)}' ({path.name})")
            return json.loads(path.read_text(encoding="utf-8"))

        if shutil.which(self.okx_bin) is None:
            raise OkxError(
                f"'{self.okx_bin}' not found. Install it: npm install -g @okx_ai/okx-trade-cli"
            )
        try:
            proc = subprocess.run(
                self.command_line(args), capture_output=True, text=True, timeout=self.timeout
            )
        except subprocess.TimeoutExpired as exc:
            raise OkxError(f"okx {' '.join(args[:2])} timed out after {self.timeout:.0f}s") from exc
        out = proc.stdout.strip()
        if proc.returncode != 0 or not out or out.startswith("Error:"):
            detail = (out or proc.stderr.strip()).splitlines()
            raise OkxError(detail[0] if detail else f"okx exited with code {proc.returncode}")
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise OkxError(f"okx returned non-JSON output: {out[:200]}") from exc

    # ── typed read helpers ───────────────────────────────────────────────────
    def instrument(self, inst_id: str) -> dict[str, Any]:
        inst_type = inst_type_of(inst_id)
        rows = self.run(["market", "instruments", "--instType", inst_type, "--instId", inst_id])
        for row in rows or []:
            if row.get("instId") == inst_id:
                return row
        raise OkxError(f"Instrument {inst_id} not found")

    def ticker(self, inst_id: str) -> dict[str, Any]:
        rows = self.run(["market", "ticker", inst_id])
        if not rows:
            raise OkxError(f"No ticker for {inst_id}")
        return rows[0]

    def candles(self, inst_id: str, bar: str, limit: int = 30) -> list[list[str]]:
        return self.run(["market", "candles", inst_id, "--bar", bar, "--limit", str(limit)])

    def fees(self, inst_type: str) -> dict[str, Any]:
        rows = self.run(["account", "fees", "--instType", inst_type])
        if not rows:
            raise OkxError(f"No fee data for {inst_type}")
        return rows[0]

    def balance(self) -> dict[str, Any]:
        rows = self.run(["account", "balance"])
        if not rows:
            raise OkxError("No balance data")
        return rows[0]

    def account_config(self) -> dict[str, Any]:
        rows = self.run(["account", "config"])
        if not rows:
            raise OkxError("No account config")
        return rows[0]

    def leverage(self, inst_id: str, mgn_mode: str, pos_side: str | None = None) -> Decimal | None:
        """Current leverage setting; None for spot."""
        inst_type = inst_type_of(inst_id)
        if inst_type not in ("SWAP", "FUTURES"):
            return None
        module = "swap" if inst_type == "SWAP" else "futures"
        rows = self.run([module, "get-leverage", "--instId", inst_id, "--mgnMode", mgn_mode])
        if not rows:
            raise OkxError(f"No leverage info for {inst_id}")
        for row in rows:
            if pos_side and row.get("posSide") == pos_side:
                return Decimal(row["lever"])
        return Decimal(rows[0]["lever"])
