"""
Step 6: live paper trading -- built on the shared engine.

STRATEGY CHANGE (2026-12-01): this used to trade an hourly 24h/72h moving-
average crossover. After 3 months live (and a walk-forward backtest done
earlier in this project) that rule never beat simply holding BTC -- see
runlog/hourly_history.jsonl and relearn_history.csv for the old numbers.
The only rule that beat holding across every test run on this project
(a 2018-2026 walk-forward backtest, and the separate daily_btc paper
experiment running since 2026-11-11) is much simpler: hold BTC while its
price is above its own 100-day average, cash otherwise. This script now
trades that rule instead. The account's cash/BTC balance carries over
unchanged -- the strategy changed, the money didn't reset -- see
migrate_legacy_state() below.

No kill switch: the 100-day-average rule's own backtest had drawdowns
bigger than 20% in normal conditions (this is a slow, patient trend
follower, not a tightly-managed account), so a 20% kill switch would halt
it on ordinary dips. Risk is managed only by the per-trade 10% stop-loss
and by holding cash whenever price is below the average. This matches how
the daily_btc/daily_eth paper experiments in 12_experiments.py are already
configured (see engine/experiment.py).

Runs against live price updates from Kraken's public API instead of a fixed
CSV. No account or API key needed, this only reads public market data and
tracks a simulated ("paper") balance locally in paper_state.json.

Reuses engine.experiment.step(), the EXACT SAME function the daily_btc/
daily_eth paper experiments use, instead of a second hand-written copy of
the stop-loss/buy/sell logic.

Uses Kraken rather than Binance because Binance blocks requests from cloud/
datacenter IP ranges (including GitHub Actions runners, error 451
"restricted location").

Usage:
    python 06_paper_trade.py            # run forever, check every hour (only acts once a day)
    python 06_paper_trade.py --once      # check one time right now and exit (for testing)
"""
import ccxt
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from importlib import import_module

import pandas as pd

from engine.data import validate_ohlcv
from engine.experiment import step as experiment_step
from engine.runlog import RunLogger
from engine.strategies import STRATEGIES

_market_context_mod = import_module("09_market_context")
get_news_sentiment = _market_context_mod.get_news_sentiment
get_fear_greed = _market_context_mod.get_fear_greed

SYMBOL = "BTC/USD"
TIMEFRAME = "1d"
TIMEFRAME_DELTA = pd.Timedelta(days=1)
STRATEGY_NAME = "price_above_sma"
STRATEGY_PARAMS = {"window": 100}
STOP_LOSS_PCT = 0.10
KILL_SWITCH = None  # see module docstring
STARTING_BALANCE = 1000.0
# When this paper account actually began (the old hourly strategy), kept so
# "return since start" still reflects the whole history, not just the part
# since the strategy change.
ORIGINAL_STARTED_AT = "2026-10-11T10:00:00+00:00"
ORIGINAL_START_PRICE = 82989.58

STATE_FILE = "paper_state.json"
LOG_FILE = "paper_trade_log.csv"
CONTEXT_LOG_FILE = "market_context_log.csv"

exchange = ccxt.kraken()


STATE_FIELDS = {
    "cash": (int, float), "btc": (int, float), "in_position": bool,
    "entry_price": (int, float), "stopped": bool, "peak_equity": (int, float),
    "halted": bool, "starting_cash": (int, float), "trades": int,
}


class CorruptStateError(Exception):
    """paper_state.json exists but isn't trustworthy. Never papered over by
    quietly resetting to the starting balance -- that would erase real
    account history because of a read error, not because the account
    actually changed."""


def validate_state(state):
    if not isinstance(state, dict):
        raise CorruptStateError(f"expected a JSON object, got {type(state).__name__}")
    for field, types in STATE_FIELDS.items():
        if field not in state:
            raise CorruptStateError(f"missing required field '{field}'")
        if not isinstance(state[field], types) or isinstance(state[field], bool) != (types is bool):
            raise CorruptStateError(f"field '{field}' is {type(state[field]).__name__}, expected {types}")
    if state["cash"] < 0:
        raise CorruptStateError(f"cash is negative ({state['cash']})")
    if state["btc"] < 0:
        raise CorruptStateError(f"btc is negative ({state['btc']})")
    if state["in_position"] and state["btc"] <= 0:
        raise CorruptStateError("in_position is true but btc holding is zero")
    return state


def migrate_legacy_state(state):
    """One-time migration from the old hourly MA-crossover account shape
    (cash/btc/in_position/entry_price/peak_equity/trading_halted) to the
    daily trend-following shape used by engine.experiment.step(). Carries
    the real cash/btc/peak_equity forward: the strategy changed, the
    account didn't reset. Safe because the old account was flat (not
    holding BTC) at the moment of the switch, so there's no open position
    whose entry price would need reinterpreting under the new rule."""
    if state["in_position"]:
        raise CorruptStateError(
            "refusing to auto-migrate: the old strategy still has an open BTC "
            "position. Close it under the old logic first, or migrate by hand."
        )
    return {
        "cash": state["cash"], "btc": state["btc"], "in_position": False,
        "entry_price": 0.0, "stopped": False, "peak_equity": state["peak_equity"],
        "halted": False, "last_candle_ts": None,
        "start_price": ORIGINAL_START_PRICE, "started_at": ORIGINAL_STARTED_AT,
        "starting_cash": STARTING_BALANCE, "trades": 0,
    }


def load_state():
    """Load paper_state.json, or start a fresh account if (and only if) the
    file has genuinely never existed. A file that exists but fails to parse
    or validate is a bug or a disk problem, never treated the same as "no
    account yet" -- that distinction is what stops a corrupted file from
    silently erasing real trade history back to $1,000.
    """
    if not os.path.exists(STATE_FILE):
        return {
            "cash": STARTING_BALANCE, "btc": 0.0, "in_position": False,
            "entry_price": 0.0, "stopped": False, "peak_equity": STARTING_BALANCE,
            "halted": False, "last_candle_ts": None,
            "start_price": ORIGINAL_START_PRICE, "started_at": ORIGINAL_STARTED_AT,
            "starting_cash": STARTING_BALANCE, "trades": 0,
        }
    with open(STATE_FILE) as f:
        try:
            state = json.load(f)
        except json.JSONDecodeError as e:
            raise CorruptStateError(f"{STATE_FILE} is not valid JSON: {e}") from e
    if "stopped" not in state:
        state = migrate_legacy_state(state)
    return validate_state(state)


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def append_csv(path, header, row):
    """Append one row with proper quoting, notes like "SELL at 83000, pnl +1%" contain commas."""
    header_needed = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        writer = csv.writer(f)
        if header_needed:
            writer.writerow(header)
        writer.writerow(row)


def fetch_candles():
    """Kraken's daily candles: the closed ones, plus the open of the one still forming."""
    rows = exchange.fetch_ohlcv(SYMBOL, timeframe=TIMEFRAME, limit=500)
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    closed = df[df["timestamp"] + TIMEFRAME_DELTA <= now].reset_index(drop=True)
    forming = df[df["timestamp"] + TIMEFRAME_DELTA > now]
    if forming.empty:
        raise RuntimeError(f"Kraken returned no {TIMEFRAME} candle for the current period")
    return closed, forming


HOURLY_STEPS = [
    ("fetch_prices", "price_fetcher", "Pull the latest daily BTC/USD candles from Kraken"),
    ("check_data", "data_checker", "Check the candles for gaps, duplicates and bad prices"),
    ("compute_indicators", "indicator_analyst", "Compute the 100-day average price"),
    ("check_signal", "signal_watcher", "Check whether price is above or below its average"),
    ("check_risk", "risk_officer", "Check the stop-loss distance (no kill switch on this strategy)"),
    ("read_news", "news_reader", "Read crypto headlines and score their sentiment"),
    ("read_mood", "mood_analyst", "Read the Crypto Fear & Greed index"),
    ("decide_trade", "trader", "Decide buy / sell / hold and update the paper portfolio"),
    ("save_state", "record_keeper", "Save the portfolio and logs for GitHub to commit"),
]


def _note_for(events):
    if not events:
        return "hold"
    parts = []
    for e in events:
        if e["action"] == "BUY":
            parts.append(f"BUY at {e['price']:.2f}")
        elif e["action"] == "SELL" and e["reason"] == "stop_loss":
            parts.append(f"STOP-LOSS exit, pnl {e['pnl_pct']:+.2f}%")
        elif e["action"] == "SELL" and e["reason"] == "halt":
            parts.append(f"KILL_SWITCH exit, pnl {e['pnl_pct']:+.2f}%")
        elif e["action"] == "SELL":
            parts.append(f"SELL at {e['price']:.2f}, pnl {e['pnl_pct']:+.2f}%")
        elif e["action"] == "HALT":
            parts.append(f"KILL_SWITCH triggered ({e['reason']})")
    return "; ".join(parts) if parts else "hold"


def run_once(state, run_type="hourly"):
    log = RunLogger(run_type, HOURLY_STEPS)
    try:
        state = _run_steps(log, state)
    finally:
        # The workflow runs every 15 minutes but a new candle only appears once
        # a day. "Nothing new" runs aren't written, so they don't create commits.
        if log.run["status"] != "skipped":
            log.write()
    return state


def _run_steps(log, state):
    with log.step("fetch_prices") as s:
        closed, forming = fetch_candles()
        s.output(source=f"Kraken {SYMBOL}", closed_candles=len(closed),
                 latest_closed_candle=closed["timestamp"].iloc[-1] if len(closed) else None,
                 latest_close=closed["close"].iloc[-1] if len(closed) else None,
                 note="The day still in progress is left out until it closes")

    with log.step("check_data") as s:
        closed, warnings = validate_ohlcv(closed, timeframe_hours=24, source="Kraken live fetch")
        s.output(rows_checked=len(closed), warnings=[f"{w.kind}: {w.detail}" for w in warnings],
                 verdict="clean" if not warnings else "warnings found")

    latest_ts = str(closed["timestamp"].iloc[-1])
    last_seen = state["last_candle_ts"]
    if last_seen == latest_ts:
        reason = f"No new daily candle since the last run ({latest_ts}), nothing to decide"
        print(f"[{datetime.now(timezone.utc).isoformat()}] {reason}. Skipping.")
        log.skip_remaining(reason)
        log.finish("skipped", reason)
        return state

    strat = STRATEGIES[STRATEGY_NAME]
    target = strat["fn"](closed, **STRATEGY_PARAMS)

    with log.step("compute_indicators") as s:
        window = STRATEGY_PARAMS["window"]
        avg = closed["close"].rolling(window).mean().iloc[-1]
        close = closed["close"].iloc[-1]
        s.output(candle=latest_ts, close=close, average_100d=round(avg, 2) if pd.notna(avg) else None,
                 pct_above_average=round((close - avg) / avg * 100, 2) if pd.notna(avg) else None,
                 window=f"{window} days")

    with log.step("check_signal") as s:
        trend_up = bool(target.iloc[-1] == 1)
        was_in_position = state["in_position"]
        meaning = ("Price is above its 100-day average: hold BTC" if trend_up else
                   "Price is below its 100-day average: stay in cash")
        s.output(trend="above 100-day average" if trend_up else "below 100-day average",
                 what_it_means=meaning, currently_holding=was_in_position)

    with log.step("check_risk") as s:
        price = forming["open"].iloc[-1]
        equity = state["cash"] + state["btc"] * price
        peak = max(state["peak_equity"], equity)
        drawdown_pct = (equity - peak) / peak * 100
        risk = {"equity": round(equity, 2), "peak_equity": round(peak, 2),
                "drawdown_pct": round(drawdown_pct, 2),
                "kill_switch": "disabled for this strategy -- see module docstring"}
        if state["in_position"]:
            stop_price = state["entry_price"] * (1 - STOP_LOSS_PCT)
            risk.update(entry_price=round(state["entry_price"], 2), stop_loss_price=round(stop_price, 2),
                        distance_to_stop_pct=round((price - stop_price) / price * 100, 2))
        else:
            risk["position"] = "flat, no stop-loss to watch"
        s.output(**risk)

    with log.step("read_news") as s:
        news = get_news_sentiment()
        s.output(headlines=news["headline_count"], sentiment=news["label"],
                 score=news["avg_compound"], sample=news["sample"][:3],
                 feeds_failed=news.get("feeds_failed", []),
                 used_for_decisions="no, logged for future research only")

    with log.step("read_mood") as s:
        mood = get_fear_greed()
        s.output(value=mood["value"], label=mood["label"],
                 used_for_decisions="no, logged for future research only")

    with log.step("decide_trade") as s:
        before = {"cash": state["cash"], "btc": state["btc"]}
        forming_open = float(forming["open"].iloc[-1])
        state, events, n_new = experiment_step(state, closed, target, forming_open,
                                               stop_loss=STOP_LOSS_PCT, kill_switch=KILL_SWITCH)
        note = _note_for(events)
        equity_now = state["cash"] + state["btc"] * forming_open
        s.output(decision=note, price=forming_open, cash_before=round(before["cash"], 2),
                 cash_after=round(state["cash"], 2), btc_after=round(state["btc"], 8),
                 equity=round(equity_now, 2), in_position=state["in_position"], new_candles_checked=n_new)
        print(f"[{latest_ts}] price={forming_open:.2f} equity=${equity_now:.2f} "
              f"in_position={state['in_position']} | {note}")

    with log.step("save_state") as s:
        append_csv(CONTEXT_LOG_FILE, ["timestamp", "news_label", "news_score", "fear_greed", "fear_greed_label"],
                   [latest_ts, news["label"], news["avg_compound"], mood["value"], mood["label"]])
        note_with_context = f"{note} | news={news['label']} fear_greed={mood['value']}"
        append_csv(LOG_FILE, ["timestamp", "event", "price", "cash", "btc", "equity", "note"],
                   [latest_ts, "tick", forming_open, state["cash"], state["btc"], equity_now, note_with_context])
        save_state(state)
        s.output(files=[STATE_FILE, LOG_FILE, CONTEXT_LOG_FILE],
                 pushed_by="GitHub Actions, right after this run")

    log.finish("done", note)
    return state


def seconds_until_next_hour():
    now = datetime.now(timezone.utc)
    return 3600 - (now.minute * 60 + now.second)


def report_corrupt_state(exc):
    """A corrupt/malformed paper_state.json has to be as visible as any other
    run failure, not a silent crash the city never hears about. Writes a
    minimal error run log (no steps could even start) and re-raises so the
    workflow step still fails and nothing gets committed over the real file."""
    log = RunLogger("hourly", HOURLY_STEPS)
    log.run["status"] = "error"
    log.run["summary"] = f"Refused to run: {type(exc).__name__}: {exc}"
    log.skip_remaining("Never started: paper_state.json failed validation before any step ran")
    log.write()
    print(f"FATAL: {STATE_FILE} failed validation, refusing to trade on it: {exc}", file=sys.stderr)


if __name__ == "__main__":
    run_forever = "--once" not in sys.argv
    try:
        state = load_state()
    except CorruptStateError as exc:
        report_corrupt_state(exc)
        sys.exit(1)
    print(f"Starting paper trader. Current state: {state}")

    if not run_forever:
        run_once(state)
    else:
        while True:
            state = run_once(state)
            wait = seconds_until_next_hour() + 5  # small buffer past the hour
            print(f"Sleeping {wait}s until next candle check...\n")
            time.sleep(wait)
