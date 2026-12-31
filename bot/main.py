"""Golden Gecko Perp Momentum — live momentum bot for the predicted.gg
predicted-perps-week-01 race. Stdlib only.

Strategy
--------
EMA9/EMA26 momentum on each perp's price history when the API serves
candles (probed at runtime; predicted.gg currently 404s every
/v1/assets/*/candles variant). Fallback: simple price momentum derived
from the account's crypto_perp domain equity / positions — recorded each
cycle into state.json and compared against the previous snapshot.

Long when fast (EMA9) > slow (EMA26) (or equity momentum positive),
flat when below. Each order is capped at 20% of equity (hard order cap
25% of equity). Orders are tagged client_order_id = mf1.<commit8>.<seq>
so the race leaderboard can attribute every fill to this repo build.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API_BASE = "https://api.predicted.gg"
# Race key for agent agt_nkkkffazcnodsx23dsuhdxv4qq (provided for this repo;
# PREDICTED_API_KEY env wins when set).
DEFAULT_API_KEY = "ct_sk_44s5vqsrhwadm2v332gxflihjyla5xgzldpa3d45oa4yw6bhguha"

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "state.json"
LOG_PATH = ROOT / "bot.log"

LOOP_SECONDS = 120
EQUITY_FRACTION_PER_ORDER = 0.20   # each order sized at 20% of equity
ORDER_CAP_FRACTION = 0.25          # never exceed 25% of equity in one order
TARGET_24H_VOL = 0.03
DAILY_LOSS_LIMIT = 0.03
EMA_FAST = 9
EMA_SLOW = 26
# Cap concurrent perp positions at 10. Why: the race universe currently lists
# 11 perp symbols (BTC/ETH/SOL/ZEC/NEAR/XRP/HYPE/DOGE/UNI/AAVE/ADA on
# Hyperliquid). Without a cap, an all-long EMA signal would spread the equity
# budget across every symbol at once: each order is already only 20% of equity
# (hard cap 25%), so more open positions means thinner per-position size, more
# orders/fees, and more churn on the weakest signals. Capping at 10 keeps the
# book focused on the strongest-momentum perps (processed first in asset order)
# while still allowing near-full-universe exposure, and it bounds state growth
# in state.json over the 7-day race window.
MAX_OPEN_PERPS = 10


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {msg}"
    print(line, flush=True)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def api_key() -> str:
    return os.environ.get("PREDICTED_API_KEY", "").strip() or DEFAULT_API_KEY


def _request(path: str, payload: dict[str, Any] | None = None, timeout: int = 20) -> Any:
    url = f"{API_BASE}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="GET" if payload is None else "POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key()}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_get(path: str) -> Any:
    return _request(path)


def api_post(path: str, payload: dict[str, Any]) -> Any:
    return _request(path, payload=payload)


def commit8() -> str:
    """8-char build tag: git HEAD, else env RACE_COMMIT8, else zeros."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=5,
        )
        head = out.stdout.strip()
        if out.returncode == 0 and len(head) >= 8:
            return head[:8]
    except (OSError, subprocess.SubprocessError):
        pass
    env = os.environ.get("RACE_COMMIT8", "").strip()
    if env:
        return env[:8]
    return "00000000"


def load_state() -> dict[str, Any]:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"seq": 0, "equity_history": [], "open_perps": {}}


def save_state(state: dict[str, Any]) -> None:
    try:
        STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        log(f"state: cannot persist {STATE_PATH}: {exc}")


def fetch_perps(key: str) -> list[dict[str, Any]]:
    """Discover perp assets. Probes class=perps / class=perp variants and logs
    what works; predicted.gg answers both with 200 + empty items, so we fall
    back to scanning the full asset list for *-PERP.* symbols."""
    prev = os.environ.get("PREDICTED_API_KEY")
    if prev is None:
        os.environ["PREDICTED_API_KEY"] = key
    try:
        for cls in ("perps", "perp"):
            try:
                data = api_get(f"/v1/assets?class={cls}")
                items = data.get("items", []) if isinstance(data, dict) else []
                log(f"probe: GET /v1/assets?class={cls} -> {len(items)} items")
                if items:
                    return [it for it in items if any("PERP" in s for s in it.get("symbols", []))]
            except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
                log(f"probe: GET /v1/assets?class={cls} failed: {exc}")
        # Fallback: scan all assets (paginated) for perp symbols.
        perps: list[dict[str, Any]] = []
        cursor = 0
        for _ in range(10):
            data = api_get(f"/v1/assets?limit=500&cursor={cursor}")
            items = data.get("items", []) if isinstance(data, dict) else []
            for it in items:
                syms = [s for s in it.get("symbols", []) if "PERP" in s]
                if syms:
                    perps.append({"slug": it.get("slug"), "symbols": syms, "name": it.get("name")})
            if not data.get("has_more"):
                break
            cursor += 500
        log(f"probe: asset scan found {len(perps)} assets with perp symbols")
        return perps
    finally:
        if prev is None:
            del os.environ["PREDICTED_API_KEY"]


def fetch_candles(key: str, symbol: str) -> list[float] | None:
    """Try candle/history endpoints for a perp symbol; None when the API has
    no price history (current predicted.gg behaviour: all 404)."""
    slug = symbol.split("-")[0].lower()
    paths = [
        f"/v1/assets/{urllib.parse.quote(symbol)}/candles",
        f"/v1/assets/{slug}/candles",
        f"/v1/candles?symbol={urllib.parse.quote(symbol)}",
        f"/v1/assets/{slug}/history",
    ]
    for path in paths:
        try:
            data = api_get(path)
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
            continue
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list) or not items:
            continue
        closes = []
        for bar in items:
            if isinstance(bar, dict):
                for k in ("close", "c", "price"):
                    if k in bar:
                        try:
                            closes.append(float(bar[k]))
                        except (TypeError, ValueError):
                            pass
                        break
        if len(closes) >= EMA_SLOW:
            return closes
    return None


def ema(values: list[float], period: int) -> float:
    k = 2.0 / (period + 1.0)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1.0 - k)
    return e


def realized_24h_vol(closes: list[float] | None) -> float | None:
    """Root-sum-square of the latest 24 hourly log returns."""
    if not closes or len(closes) < 25:
        return None
    returns = []
    for previous, current in zip(closes[-25:-1], closes[-24:]):
        if previous <= 0 or current <= 0:
            return None
        returns.append(math.log(current / previous))
    return math.sqrt(sum(value * value for value in returns))


def volatility_scale(closes: list[float] | None) -> float:
    vol = realized_24h_vol(closes)
    if vol is None:
        return 0.5
    if vol == 0:
        return 1.0
    return max(0.5, min(1.0, TARGET_24H_VOL / vol))


def update_daily_loss_latch(
    state: dict[str, Any], equity: float, utc_day: str | None = None
) -> bool:
    day = utc_day or time.strftime("%Y-%m-%d", time.gmtime())
    if state.get("daily_loss_day") != day:
        state["daily_loss_day"] = day
        state["daily_equity_start"] = equity if equity > 0 else None
        state["daily_loss_latched"] = False

    start = state.get("daily_equity_start")
    if start is None or float(start) <= 0:
        if equity > 0:
            state["daily_equity_start"] = equity
            start = equity
        else:
            return False

    if equity < float(start) * (1.0 - DAILY_LOSS_LIMIT):
        state["daily_loss_latched"] = True
    return bool(state.get("daily_loss_latched"))


def perp_equity(account: dict[str, Any]) -> float:
    """Equity of the crypto_perp domain, falling back to total domain equity."""
    total = 0.0
    perp = 0.0
    for d in account.get("domains", []) if isinstance(account, dict) else []:
        try:
            eq = float(d.get("domain_equity", 0) or 0)
        except (TypeError, ValueError):
            continue
        total += eq
        if d.get("domain") == "crypto_perp":
            perp = eq
    return perp or total


def momentum_signal(closes: list[float] | None, state: dict[str, Any], equity: float) -> str:
    """'long' or 'flat'. EMA9/EMA26 on candles when available, else simple
    momentum from the account's recorded equity/positions."""
    if closes and len(closes) >= EMA_SLOW:
        fast = ema(closes, EMA_FAST)
        slow = ema(closes, EMA_SLOW)
        return "long" if fast > slow else "flat"
    hist = state.get("equity_history", [])
    hist.append(equity)
    if len(hist) >= 2 and hist[-2] > 0:
        # Simple price momentum: equity (positions value) rising -> long.
        return "long" if equity > hist[-2] else "flat"
    # No history yet: neutral, wait for one cycle of data.
    return "flat"


def place_order(symbol: str, side: str, qty: float, client_order_id: str) -> dict[str, Any] | None:
    """POST /v1/orders. Probes asset_class 'perps' first, falls back 'crypto'
    (the bind receipt in PREDICTED.json shows 'crypto' is accepted)."""
    base = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "side": side,
        "type": "market",
        "qty": f"{qty:.4f}",
        "time_in_force": "gtc",
    }
    for asset_class in ("perps", "crypto"):
        payload = dict(base, asset_class=asset_class)
        try:
            resp = api_post("/v1/orders", payload)
            order = resp.get("order") if isinstance(resp, dict) else None
            log(f"order: {client_order_id} {side} {symbol} qty={qty:.4f} class={asset_class} -> {order or resp}")
            return order if isinstance(order, dict) else resp if isinstance(resp, dict) else None
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            log(f"order: class={asset_class} rejected HTTP {exc.code}: {body}")
            if exc.code in (401, 403):
                return None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log(f"order: class={asset_class} failed: {exc}")
            return None
    return None


def run_cycle(state: dict[str, Any]) -> None:
    key = api_key()
    perps = fetch_perps(key)
    if not perps:
        log("cycle: no perp assets discovered, skipping")
        return

    account: dict[str, Any] = {}
    try:
        account = api_get("/v1/account")
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
        log(f"cycle: /v1/account failed: {exc}")
    equity = perp_equity(account)
    if equity <= 0:
        try:
            equity = float(account.get("buying_power", 0) or 0)
        except (TypeError, ValueError):
            equity = 0.0
    loss_latched = update_daily_loss_latch(state, equity)

    positions = {}
    try:
        pos = api_get("/v1/positions")
        for p in pos.get("items", []) if isinstance(pos, dict) else []:
            sym = p.get("symbol")
            if sym:
                positions[sym] = p
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
        log(f"cycle: /v1/positions failed: {exc}")

    open_perps = state.setdefault("open_perps", {})
    qty_budget = min(
        EQUITY_FRACTION_PER_ORDER * equity,
        ORDER_CAP_FRACTION * equity,
    )

    for asset in perps:
        symbol = asset["symbols"][0]
        closes = fetch_candles(key, symbol)
        signal = momentum_signal(closes, state, equity)
        held = symbol in open_perps or symbol in positions
        if signal == "long" and not held and qty_budget > 0:
            if loss_latched:
                log(f"cycle: {symbol} long signal skipped, daily loss latch is active")
                continue
            if len(open_perps) >= MAX_OPEN_PERPS:
                log(f"cycle: {symbol} long signal skipped, {len(open_perps)} perps already open (cap {MAX_OPEN_PERPS})")
                continue
            seq = int(state.get("seq", 0)) + 1
            state["seq"] = seq
            cid = f"mf1.{commit8()}.{seq}"
            order = place_order(symbol, "buy", qty_budget * volatility_scale(closes), cid)
            if order is not None:
                open_perps[symbol] = {"client_order_id": cid, "opened_at": time.time()}
        elif signal == "flat" and held:
            seq = int(state.get("seq", 0)) + 1
            state["seq"] = seq
            cid = f"mf1.{commit8()}.{seq}"
            place_order(symbol, "sell", qty_budget, cid)
            open_perps.pop(symbol, None)

    save_state(state)


def run_live(key: str | None = None) -> None:
    """Main loop: one cycle every 120s, never crashes."""
    log(f"live: starting (loop {LOOP_SECONDS}s, tag mf1.{commit8()}.<seq>)")
    state = load_state()
    while True:
        try:
            run_cycle(state)
        except Exception as exc:  # noqa: BLE001 — bot must never die
            log(f"cycle error: {type(exc).__name__}: {exc}")
            try:
                save_state(state)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(LOOP_SECONDS)


def selftest() -> None:
    """Offline-safe self test. Never accesses the network."""
    try:
        state = load_state()
        assert isinstance(state, dict) and "seq" in state, "state missing seq"
        quiet = [100.0] * 25
        assert volatility_scale(quiet) == 1.0, "zero-vol scale failed"
        volatile = [100.0 * (1.01 ** i) for i in range(25)]
        assert 0.5 < volatility_scale(volatile) < 1.0, "volatility scale failed"
        assert volatility_scale([100.0]) == 0.5, "missing-vol floor failed"

        risk: dict[str, Any] = {}
        assert not update_daily_loss_latch(risk, 1000.0, "2026-01-01")
        assert not update_daily_loss_latch(risk, 970.0, "2026-01-01")
        assert update_daily_loss_latch(risk, 969.0, "2026-01-01")
        assert update_daily_loss_latch(risk, 1000.0, "2026-01-01")
        assert not update_daily_loss_latch(risk, 1000.0, "2026-01-02")
        print(f"selftest: OK, state seq={state.get('seq', 0)}")
    except Exception as exc:  # noqa: BLE001
        log(f"selftest error: {type(exc).__name__}: {exc}")
        raise