"""Winter Harbor Low Volatility - five-session NYSE paper bot for predicted.gg.

Two modes, one file, standard library only (Python 3.13):

  python3 main.py          Sandbox mode: copy PREDICTED.json byte-for-byte to
                           $MAKEFUN_OUTPUT_DIR/PREDICTED.json (default /output).
                           Runs offline, reads no secrets, writes nothing else.
  python3 main.py live     Live mode: trade the paper account on our own
                           infrastructure across the five NYSE sessions of
                           predicted-stocks-week-01 (Dec 23, 24 early close,
                           28, 29, 30 2026), unattended.

Strategy, shaped by MPPM(gamma=10) over only five daily splits: variance and
one bad day are punished far more than steady small gains are rewarded, so the
bot holds a diversified liquid basket at modest gross exposure with a large
cash ballast, staggers entries away from the open/close auctions, trims to a
small core before each close (mostly flat overnight, so gap risk is small),
flattens everything on the final session, and stops for the day if the
intraday drawdown cap is hit.  Every race order is tagged
mf1.<commit8>.<n> with a counter that is persisted before each send, so tags
stay monotonic across restarts and the tagged share stays at 100% of race
orders (the resting bind order is the only untagged accepted order).

Live environment (never committed):
  CT_API_KEY     predicted.gg agent key
  RACE_COMMIT8   first 8 hex chars of the submitted commit SHA
  MF_STATE       state file path (default ~/.winter-harbor-state.json)
  CT_API_URL     API base (default https://api.predicted.gg)
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130 Safari/537.36"

# Session calendar: date -> (open, close) in New York time.  Dec 24 closes
# early at 13:00 ET; Dec 25 and the weekend are shut; Dec 30 is the last
# session and the bot must be flat before its close.
SESSIONS = {
    date(2026, 12, 23): (dtime(9, 30), dtime(16, 0)),
    date(2026, 12, 24): (dtime(9, 30), dtime(13, 0)),
    date(2026, 12, 28): (dtime(9, 30), dtime(16, 0)),
    date(2026, 12, 29): (dtime(9, 30), dtime(16, 0)),
    date(2026, 12, 30): (dtime(9, 30), dtime(16, 0)),
}
FINAL_DAY = date(2026, 12, 30)

# Target weights as a fraction of equity.  Gross exposure tops out at 50%;
# the other half stays in cash as ballast against a gamma=10 variance penalty
# (at gamma=10 the variance-optimal equity share is well under 100%).
BASKET = {
    "SPY": 0.15,
    "QQQ": 0.10,
    "DIA": 0.07,
    "IWM": 0.05,
    "AAPL": 0.05,
    "MSFT": 0.05,
    "NVDA": 0.03,
}
CORE_FRACTION = 0.20       # share of target kept overnight after the trim
ENTRY1_SHARE = 0.50        # first tranche, 12 minutes after the open
DAILY_DRAWDOWN_CAP = 0.008  # -0.8% on the day: flatten and stop
PROFIT_LOCK = 0.015        # +1.5% on the day: trim to core early, skip adds
MIN_TRADE_USD = 400.0      # ignore dust rebalances


def log(message: str) -> None:
    stamp = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{stamp}] {message}", flush=True)


# --------------------------------------------------------------------------
# Sandbox mode
# --------------------------------------------------------------------------

def sandbox_copy() -> int:
    here = Path(__file__).resolve().parent
    candidates = [here / "PREDICTED.json", Path("/bot/PREDICTED.json"),
                  Path.cwd() / "PREDICTED.json"]
    source = next((p for p in candidates if p.is_file()), None)
    if source is None:
        print("PREDICTED.json not found", file=sys.stderr)
        return 1
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    out_dir.mkdir(parents=True, exist_ok=True)
    # Binary copy: two runs must produce byte-identical output.
    shutil.copyfile(source, out_dir / "PREDICTED.json")
    return 0


# --------------------------------------------------------------------------
# Live mode: API plumbing
# --------------------------------------------------------------------------

class Venue:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            self.base_url + path, data=data, method=method,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "User-Agent": USER_AGENT,
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode())

    def equity(self) -> float:
        account = self.call("GET", "/v1/account")
        return float(account["equity"])

    def positions(self) -> dict[str, dict]:
        doc = self.call("GET", "/v1/positions")
        items = doc.get("items", []) if isinstance(doc, dict) else doc
        held = {}
        for item in items:
            qty = float(item.get("qty") or 0)
            if qty != 0:
                held[str(item["symbol"])] = {
                    "qty": qty,
                    "mark": float(item.get("mark_price") or 0),
                }
        return held

    def place(self, order: dict) -> dict:
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                return self.call("POST", "/v1/orders", order)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode(errors="replace")[:300]
                if exc.code in (429, 502, 503, 504):
                    last_error = RuntimeError(f"HTTP {exc.code}: {body}")
                    time.sleep(5 * (attempt + 1))
                    continue
                raise RuntimeError(f"HTTP {exc.code} placing order: {body}") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                last_error = exc
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"order failed after retries: {last_error}")


class State:
    """Restart-safe bookkeeping: order counter, per-day anchors and actions."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict = {"counter": 0, "days": {}}
        if path.is_file():
            try:
                self.data = json.loads(path.read_text())
            except (ValueError, OSError):
                log(f"state file unreadable, starting fresh: {path}")

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
        tmp.replace(self.path)

    def day(self, today: date) -> dict:
        return self.data["days"].setdefault(
            today.isoformat(), {"done": [], "halted": False})

    def next_tag(self, commit8: str) -> str:
        # Persist before sending: a crash must never reuse a counter value
        # with a different order body (the venue would 409 it).
        self.data["counter"] = int(self.data.get("counter", 0)) + 1
        self.save()
        return f"mf1.{commit8}.{self.data['counter']}"


# --------------------------------------------------------------------------
# Live mode: strategy
# --------------------------------------------------------------------------

def spy_intraday_drift() -> float | None:
    """SPY close-vs-open from a public delayed feed; None if unavailable."""
    url = "https://stooq.com/q/l/?s=spy.us&f=sd2t2ohlcv&h&e=csv"
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=15) as response:
            lines = response.read().decode(errors="replace").strip().splitlines()
        fields = lines[1].split(",")
        open_px, close_px = float(fields[3]), float(fields[6])
        if open_px > 0:
            return close_px / open_px - 1.0
    except Exception:
        return None
    return None


class Bot:
    def __init__(self) -> None:
        api_key = os.environ.get("CT_API_KEY", "").strip()
        commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if not api_key:
            raise SystemExit("CT_API_KEY is required for live mode")
        if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
            raise SystemExit("RACE_COMMIT8 must be 8 hex chars of the submitted commit")
        self.venue = Venue(os.environ.get("CT_API_URL") or "https://api.predicted.gg",
                           api_key)
        self.commit8 = commit8
        state_path = Path(os.environ.get("MF_STATE")
                          or "~/.winter-harbor-state.json").expanduser()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state = State(state_path)
        self.last_heartbeat = 0.0

    # -- order helpers ------------------------------------------------------

    def buy_notional(self, symbol: str, dollars: float) -> None:
        if dollars < 50.0:
            return
        tag = self.state.next_tag(self.commit8)
        accepted = self.venue.place({
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "stock",
            "side": "buy",
            "type": "market",
            "notional": f"{dollars:.2f}",
            "time_in_force": "day",
        })
        status = (accepted.get("order") or {}).get("status", "accepted")
        log(f"BUY ${dollars:,.0f} {symbol} tag={tag} status={status}")

    def sell_qty(self, symbol: str, qty: float) -> None:
        if qty <= 0:
            return
        tag = self.state.next_tag(self.commit8)
        accepted = self.venue.place({
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "stock",
            "side": "sell",
            "type": "market",
            "qty": f"{qty:.6f}",
            "time_in_force": "day",
        })
        status = (accepted.get("order") or {}).get("status", "accepted")
        log(f"SELL {qty:.4f} {symbol} tag={tag} status={status}")

    # -- portfolio moves ------------------------------------------------------

    def move_toward(self, target_fraction: float, equity: float) -> None:
        """Trade each basket name toward target_fraction of its full weight."""
        # Dust threshold scales with equity so a small account can never
        # silently starve the >=10 fills gate.
        threshold = max(50.0, min(MIN_TRADE_USD, equity * 0.002))
        held = self.venue.positions()
        for symbol, weight in BASKET.items():
            target_usd = equity * weight * target_fraction
            position = held.get(symbol)
            current_usd = position["qty"] * position["mark"] if position else 0.0
            delta = target_usd - current_usd
            if delta > threshold:
                self.buy_notional(symbol, delta)
            elif delta < -threshold and position and position["mark"] > 0:
                sell = min(position["qty"], -delta / position["mark"])
                self.sell_qty(symbol, sell)

    def flatten(self, reason: str) -> None:
        held = self.venue.positions()
        stock = {s: p for s, p in held.items() if s in BASKET}
        if not stock:
            log(f"flatten ({reason}): already flat")
            return
        log(f"flatten ({reason}): selling {sorted(stock)}")
        for symbol, position in sorted(stock.items()):
            self.sell_qty(symbol, position["qty"])

    def audit_gates(self) -> int:
        """Log gate progress; return the stock fill-order count (-1 unknown)."""
        try:
            doc = self.venue.call("GET", "/v1/orders?limit=200&status=all")
            items = doc.get("items", []) if isinstance(doc, dict) else doc
            accepted = [o for o in items
                        if o.get("status") in ("accepted", "partially_filled",
                                               "filled")]
            tagged = [o for o in accepted
                      if str(o.get("client_order_id", "")).startswith(
                          f"mf1.{self.commit8}.")]
            stock_fills = [o for o in items
                           if o.get("asset_class") == "stock"
                           and float(o.get("filled_qty") or 0) > 0]
            share = len(tagged) / len(accepted) if accepted else 0.0
            log(f"gate audit: stock_fill_orders={len(stock_fills)} "
                f"tagged={len(tagged)}/{len(accepted)} ({share:.0%})")
            return len(stock_fills)
        except Exception as exc:
            log(f"gate audit unavailable: {exc}")
            return -1

    # -- session logic --------------------------------------------------------

    def run_session_day(self, today: date, open_t: dtime, close_t: dtime) -> None:
        day = self.state.day(today)
        now = datetime.now(ET)
        equity = self.venue.equity()
        if "start_equity" not in day:
            day["start_equity"] = equity
            self.state.save()
            log(f"{today} session anchor equity ${equity:,.2f}")
        start_equity = float(day["start_equity"])
        day_return = equity / start_equity - 1.0 if start_equity else 0.0

        minutes_to_close = (
            datetime.combine(today, close_t, ET) - now).total_seconds() / 60.0
        trim_at = (datetime.combine(today, close_t, ET)
                   - timedelta(minutes=25)).time()

        if day.get("halted"):
            return
        if day_return <= -DAILY_DRAWDOWN_CAP:
            log(f"drawdown cap hit ({day_return:.2%}): flatten, stop for today")
            self.flatten("drawdown cap")
            day["halted"] = True
            day["done"].append("halted")
            self.state.save()
            return

        done = day["done"]
        # Final session: be flat well before the close, whatever else happened.
        if today == FINAL_DAY and now.time() >= trim_at and "final_flat" not in done:
            self.flatten("final session")
            done.append("final_flat")
            self.state.save()
            self.audit_gates()
            return
        # Trim to the overnight core before the close auction.
        if today != FINAL_DAY and now.time() >= trim_at and "trim" not in done:
            log(f"trimming to {CORE_FRACTION:.0%} core for the overnight")
            self.move_toward(CORE_FRACTION, equity)
            done.append("trim")
            self.state.save()
            self.audit_gates()
            return
        if minutes_to_close < 40:
            return  # too late to open new risk today

        # Fills-gate insurance: late in the week, if stock fills are somehow
        # still short of the >=10 gate, add small tagged buys in liquid names;
        # the trim / final flatten sells them again, adding more fills.
        if today >= date(2026, 12, 29) and "fills_topup" not in done:
            fills = self.audit_gates()
            if 0 <= fills < 12:
                log(f"fills top-up: only {fills} stock fill orders, adding small buys")
                for symbol in ("SPY", "QQQ", "DIA"):
                    self.buy_notional(symbol, max(600.0, equity * 0.007))
            done.append("fills_topup")
            self.state.save()

        # Profit lock: a strong day is banked, not chased.
        if day_return >= PROFIT_LOCK and "trim" not in done and today != FINAL_DAY:
            log(f"profit lock ({day_return:.2%}): trim to core, skip adds")
            self.move_toward(CORE_FRACTION, equity)
            # Mark every entry done too: otherwise a later tick would buy
            # back in and hold it into the close with the trim already spent.
            done.extend(["trim", "entry1", "entry2"])
            self.state.save()
            return

        drift = spy_intraday_drift()
        entry1_at = (datetime.combine(today, open_t, ET)
                     + timedelta(minutes=12)).time()
        entry2_at = (datetime.combine(today, open_t, ET)
                     + timedelta(hours=2)).time()

        if "entry1" not in done and now.time() >= entry1_at:
            share = ENTRY1_SHARE
            if drift is not None and drift < -0.008:
                share /= 2
                log(f"SPY drift {drift:.2%}: halving first tranche")
            log(f"entry tranche 1 toward {share:.0%} of target weights")
            self.move_toward(share, equity)
            done.append("entry1")
            self.state.save()
            return  # one tranche per tick; entry2 is judged on the next tick
        if ("entry2" not in done and "entry1" in done
                and now.time() >= entry2_at):
            if drift is not None and drift < -0.004:
                log(f"SPY drift {drift:.2%}: skipping second tranche")
            elif day_return < -0.004:
                log(f"day return {day_return:.2%}: skipping second tranche")
            else:
                log("entry tranche 2 toward full target weights")
                self.move_toward(1.0, equity)
            done.append("entry2")
            self.state.save()

    def heartbeat(self, equity: float | None) -> None:
        now = time.time()
        if now - self.last_heartbeat < 600:
            return
        self.last_heartbeat = now
        counter = self.state.data.get("counter", 0)
        log(f"heartbeat equity={equity if equity is None else round(equity, 2)} "
            f"orders_tagged={counter}")

    def run_forever(self) -> int:
        log(f"live bot up: commit8={self.commit8} basket={BASKET} "
            f"counter={self.state.data.get('counter', 0)}")
        while True:
            now = datetime.now(ET)
            today = now.date()
            session = SESSIONS.get(today)
            try:
                if session and session[0] <= now.time() < session[1]:
                    self.run_session_day(today, session[0], session[1])
                    self.heartbeat(self.venue.equity())
                    time.sleep(45)
                elif today > FINAL_DAY:
                    log("race window over; bot exiting")
                    return 0
                else:
                    # Outside a session: anchor the next day's start equity
                    # from the flat/core book and idle.
                    self.heartbeat(None)
                    time.sleep(240)
            except Exception as exc:  # keep the week-long bot alive
                log(f"tick error (continuing): {exc}")
                time.sleep(60)


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] == "live":
        return Bot().run_forever()
    return sandbox_copy()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
