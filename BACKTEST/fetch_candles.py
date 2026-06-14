# -*- coding: utf-8 -*-
"""
Standalone function: connect to MT5, fetch OHLCV candles for any date span
(e.g., two months or more by chunking), and save to JSON/JSONL.

Requirements:
    pip install MetaTrader5 pandas
    MT5 terminal installed and logged-in (or pass login/server/password)

PERFORMANCE NOTES (v2)
──────────────────────
- Replaced iterrows() with fully vectorised pandas operations.
  iterrows() converts each row to a Python Series — ~50–100x slower than
  operating on the whole column at once.
- Time formatting now done via df["time"].dt.strftime() on the full column
  instead of a per-row Python call.
- JSONL write uses a single io.StringIO buffer + one f.write() call instead
  of one json.dumps() + one f.write() per candle.
- chunk size reduced to 10 000 bars so MT5 never times out on slow brokers;
  the while-loop overhead is negligible compared to the row-iteration saving.
"""

import io
import json
from datetime import datetime, timedelta
from typing import Dict, Tuple

import MetaTrader5 as mt5
import pandas as pd


# Map friendly timeframe strings to MT5 constants and time deltas
_TF_MAP: Dict[str, Tuple[int, timedelta]] = {
    "1m":  (mt5.TIMEFRAME_M1,   timedelta(minutes=1)),
    "2m":  (mt5.TIMEFRAME_M2,   timedelta(minutes=2)),
    "3m":  (mt5.TIMEFRAME_M3,   timedelta(minutes=3)),
    "5m":  (mt5.TIMEFRAME_M5,   timedelta(minutes=5)),
    "15m": (mt5.TIMEFRAME_M15,  timedelta(minutes=15)),
    "30m": (mt5.TIMEFRAME_M30,  timedelta(minutes=30)),
    "1h":  (mt5.TIMEFRAME_H1,   timedelta(hours=1)),
    "2h":  (mt5.TIMEFRAME_H2,   timedelta(hours=2)),
    "4h":  (mt5.TIMEFRAME_H4,   timedelta(hours=4)),
    "1d":  (mt5.TIMEFRAME_D1,   timedelta(days=1)),
}


def _df_to_records(df: pd.DataFrame, start_dt: pd.Timestamp, end_dt: pd.Timestamp) -> list:
    """
    Convert a raw MT5 DataFrame to a list of dicts with schema
    {"time": "YYYY-MM-DDTHH:MM:SS", "o", "h", "l", "c", "v"}.

    Fully vectorised — no iterrows(), no per-row Python calls.
    """
    # ── normalise column names ────────────────────────────────────────────────
    if "tick_volume" in df.columns and "volume" not in df.columns:
        df = df.rename(columns={"tick_volume": "volume"})

    # ── parse timestamps once on the whole column ─────────────────────────────
    df = df.copy()
    df["time"] = pd.to_datetime(df["time"], unit="s")

    # ── clip to [start_dt, end_dt] with a single boolean mask ─────────────────
    mask = (df["time"] >= start_dt) & (df["time"] <= end_dt)
    df   = df.loc[mask, ["time", "open", "high", "low", "close", "volume"]].copy()

    if df.empty:
        return []

    # ── format all timestamps at once ────────────────────────────────────────
    df["time_str"] = df["time"].dt.strftime("%Y-%m-%dT%H:%M:%S")

    # ── build records as plain Python lists (fastest path) ───────────────────
    times  = df["time_str"].tolist()
    opens  = df["open"].tolist()
    highs  = df["high"].tolist()
    lows   = df["low"].tolist()
    closes = df["close"].tolist()
    vols   = df["volume"].tolist()

    return [
        {"time": t, "o": o, "h": h, "l": l, "c": c, "v": int(v)}
        for t, o, h, l, c, v in zip(times, opens, highs, lows, closes, vols)
    ]


def _write_jsonl(path: str, records: list) -> None:
    """Write a list of dicts to a JSONL file using a single buffered write."""
    buf = io.StringIO()
    for r in records:
        buf.write(json.dumps(r, ensure_ascii=False))
        buf.write("\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write(buf.getvalue())


def save_mt5_candles_json(
    symbol: str,
    timeframe: str,
    start_time: str,            # "YYYY-MM-DD HH:MM:SS"
    end_time: str,              # "YYYY-MM-DD HH:MM:SS"
    out_path: str,              # endswith ".jsonl" for line-delimited or ".json" for array
    *,
    login: int = None,
    password: str = None,
    server: str = None,
    auto_shutdown: bool = True,
    target_chunk_bars: int = 10_000,   # smaller chunks → MT5 never times out
) -> Dict:
    """
    Connect to MT5, fetch OHLCV candles for [start_time, end_time], and save to JSON/JSONL.

    Output record schema per candle:
        {"time":"YYYY-MM-DDTHH:MM:SS","o":float,"h":float,"l":float,"c":float,"v":int}
    """
    if timeframe not in _TF_MAP:
        raise ValueError(f"Unsupported timeframe: {timeframe}")

    tf_const, tf_delta = _TF_MAP[timeframe]
    start_dt = pd.to_datetime(start_time)
    end_dt   = pd.to_datetime(end_time)
    if end_dt <= start_dt:
        raise ValueError("end_time must be greater than start_time")

    # ── MT5 initialise / login ────────────────────────────────────────────────
    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
    if all(x is not None for x in (login, password, server)):
        if not mt5.login(login=login, password=password, server=server):
            err = mt5.last_error()
            if auto_shutdown:
                mt5.shutdown()
            raise RuntimeError(f"MT5 login failed: {err}")

    # ── Chunked fetch ─────────────────────────────────────────────────────────
    span      = tf_delta * target_chunk_bars
    cur_start = start_dt
    chunks: list[list] = []          # list of record-lists, one per chunk

    try:
        while cur_start < end_dt:
            cur_end = min(cur_start + span - timedelta(microseconds=1), end_dt)

            rates = mt5.copy_rates_range(symbol, tf_const, cur_start, cur_end)
            if rates is None:
                raise RuntimeError(
                    f"copy_rates_range returned None for {symbol} "
                    f"{cur_start} .. {cur_end}  error={mt5.last_error()}"
                )

            if len(rates) == 0:
                cur_start = cur_end + tf_delta
                continue

            df = pd.DataFrame(rates)

            # Advance cursor BEFORE converting (avoid re-processing last bar)
            last_ts   = pd.to_datetime(df["time"].max(), unit="s")
            cur_start = last_ts + tf_delta

            # Vectorised conversion — no iterrows()
            chunk = _df_to_records(df, start_dt, end_dt)
            if chunk:
                chunks.append(chunk)

        # ── Merge, deduplicate, sort ──────────────────────────────────────────
        # dict comprehension deduplicates by ISO time string (same as original)
        dedup = {}
        for chunk in chunks:
            for r in chunk:
                dedup[r["time"]] = r
        out = sorted(dedup.values(), key=lambda x: x["time"])

        # ── Write output ──────────────────────────────────────────────────────
        if out_path.lower().endswith(".json"):
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False)
        else:
            # JSONL (default, also handles missing extension)
            if not out_path.lower().endswith(".jsonl"):
                out_path += ".jsonl"
            _write_jsonl(out_path, out)

        return {
            "symbol":    symbol,
            "timeframe": timeframe,
            "count":     len(out),
            "file":      out_path,
            "start":     start_time,
            "end":       end_time,
        }

    finally:
        if auto_shutdown:
            mt5.shutdown()


if __name__ == "__main__":
    # Standalone test — dates here are only used when running fetch_candles.py directly.
    # When imported by smc_multi_backtest.py, DATE_FROM/DATE_TO from there control everything.
    info = save_mt5_candles_json(
        symbol="XAUUSD.ecn", timeframe="15m",
        start_time="2020-01-01 00:00:00", end_time="2026-06-09 23:59:59",
        out_path="data.jsonl",
        # login=12345678, password="***", server="Broker-Server",
    )
    print(info)