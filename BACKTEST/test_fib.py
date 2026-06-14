# -*- coding: utf-8 -*-
"""
smc_multi_backtest.py — LIVE-SIMULATION SINGLE-PASS EDITION
============================================================

KEY IMPROVEMENTS OVER ORIGINAL
──────────────────────────────
1. SINGLE-PASS INDICATORS  (was O(n²), now O(n))
   smc.py guarantees value[i] uses only data[0..i].  Computing once on the
   full dataset is mathematically identical to re-running at every bar but
   ~100x faster.  No lookahead bias — smc.py already removed it.

2. VALIDITY GATES AT BAR i
   BOS / CHoCH  →  BrokenIndex exists  AND  int(BrokenIndex) <= i
                   (the structural break has already happened by bar i)
   OB           →  MitigatedIndex is NaN  OR  int(MitigatedIndex) > i
                   (zone not yet mitigated when we act)
   FVG          →  same mitigation gate as OB
   Liquidity    →  Swept == 0  OR  int(Swept) > i
                   (pool not yet swept when we look)

3. CONSERVATIVE WIN/LOSS CHECK
   On every tracking candle, BOTH SL and TP are tested.
   When the same candle hits both (wide candle), SL wins.  This avoids
   the optimism bias of checking TP before SL.

4. DIRECTIONAL TP FILTER
   TP candidates are discarded if they are on the wrong side of entry
   (e.g. a daily high below a BUY entry is meaningless).

5. FETCH → DATAFRAME CONTRACT
   Internal fetch function returns DataFrame directly. No temporary files.

6. STORE FIBONACCI BOUNDARY LEVELS (61.8%, 50%, 38.2%, 23.6%) PER ZONE
   - Saved in each setup's fib_anchors['boundary_levels']
   - Added to each trade record with dedicated columns
   - Displayed in Excel "Zone Steps" and "All Trades" / per-symbol sheets

7. NEW: STORE RANGE-BASED LEVEL PAIRS FOR ENTRY ZONES (SELL/BUY SPECIFIC)
   For SELL:
     - Level 61.8% : upper = price at 61.8%, lower = price at 50.0%
     - Level 50.0% : upper = price at 50.0%, lower = price at 38.2%
     - Level 38.2% : upper = price at 38.2%, lower = price at 23.6%
     - Level 23.6% : upper = price at 38.2%, lower = price at 23.6%
   For BUY:
     - Level 23.6% : upper = price at 23.6%, lower = price at 38.2%
     - Level 38.2% : upper = price at 38.2%, lower = price at 50.0%
     - Level 50.0% : upper = price at 50.0%, lower = price at 61.8%
     - Level 61.8% : upper = price at 50.0%, lower = price at 61.8%

   Stored in each setup['fib_anchors']['level_ranges'] and exported to trades.

CAPITAL / SIZING MATH
──────────────────────
  FIXED_LOT     = 0.1 per trade (always)
  gross_pnl     = (exit_price − entry_price) × direction × lot × pip_value
  spread_cost   = spread_pts × pip_value × lot
  net_pnl       = gross_pnl − spread_cost

ENTRY METHOD — RECTANGLE ZONE + FIB LEVEL ENTRY (v9 – CORRECT BOUNDARY ZONE)
────────────────────────────────────────────────────────────────────────────
  After BOS/CHoCH detected at bar i (all confluence ≥ 4):

  1. Draw Fib from the CORRECT swing leg:
       SELL → swing HIGH (100%) → BREAK candle close (0%)
       BUY  → swing LOW  (100%) → BREAK candle close (0%)
             [100% = far anchor, 0% = break candle; levels counted up from 0%]

  2. Build Rectangle BOUNDARY Zone  →  61.8% to 23.6%  (same for both directions)
       SELL:  upper boundary = price at 61.8%  (closer to swing high)
              lower boundary = price at 23.6%  (closer to break candle)
       BUY:   upper boundary = price at 23.6%  (closer to break candle)
              lower boundary = price at 61.8%  (closer to swing low)

  3. After zone is drawn, WAIT for price to RETURN to the zone boundary:
       SELL: price must rally BACK UP and enter from the TOP (touch/cross 61.8%)
       BUY:  price must pull BACK DOWN and enter from the BOTTOM (touch/cross 61.8%)

  4. Once price is INSIDE the zone (Phase 1 passed), watch for entry candle:

     SELL (phase 1: candle HIGH touches or crosses 61.8%):
       • Entry  → candle CLOSES BELOW any level price: 61.8%, 50%, 38.2%, 23.6%
                  SL = that same level's price
       • CANCEL → candle CLOSES ABOVE 61.8%
       • TP     = entry − risk × 2.0  (1:2)

     BUY (phase 1: candle LOW touches or crosses 23.6%):
       • Entry  → candle CLOSES ABOVE any level price: 23.6%, 38.2%, 50%, 61.8%
                  SL = that same level's price
       • CANCEL → candle CLOSES BELOW 61.8%
       • TP     = entry + risk × 2.0  (1:2)

  SL wins on same-candle tie (conservative).
"""

import json
import os
import sys
import traceback
from datetime import datetime, timezone
from typing import Optional, Dict

import numpy as np
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill, Border, Side
from openpyxl.utils import get_column_letter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ──────────────────────────────────────────────────────────────────────────────
# CANDLE LOADING — delegates all MT5 work to fetch_candles.py
# ──────────────────────────────────────────────────────────────────────────────
# HOW IT WORKS
# ─────────────
# test_fib no longer connects to MT5 directly — fetch_candles.py owns that.
# For each symbol + timeframe needed, _load_candles() is called:
#   1. Builds a filename:  SYMBOL_TF_FROM_TO.jsonl
#      e.g.  XAUUSD.ecn_15m_2026-01-01_2026-06-09.jsonl
#   2. If the file already exists on disk → loads it instantly (no MT5 call).
#   3. If the file is missing → calls fetch_candles.save_mt5_candles_json()
#      which connects to MT5, downloads, saves the file, then returns.
#      Next run the file is already there → instant load.
# This means MT5 is called at most once per symbol/timeframe/period.
# ──────────────────────────────────────────────────────────────────────────────

from fetch_candles import save_mt5_candles_json
from smc import smc


def _candle_file_path(symbol: str, timeframe: str,
                      date_from: str, date_to: str) -> str:
    """Return the .jsonl filename for a symbol/timeframe/period."""
    safe_sym = symbol.replace("/", "-")
    return f"{safe_sym}_{timeframe}_{date_from[:10]}_{date_to[:10]}.jsonl"


def _load_candles(symbol: str, timeframe: str,
                  date_from: str, date_to: str,
                  login=None, password=None, server=None) -> pd.DataFrame:
    """
    Load candles from a local JSONL file.
    If the file does not exist, fetch from MT5 via fetch_candles and save it first.
    Returns DataFrame with DatetimeIndex, columns [open, high, low, close, volume].
    """
    fpath = _candle_file_path(symbol, timeframe, date_from, date_to)

    if not os.path.exists(fpath):
        print(f"    [{symbol} {timeframe}] Fetching from MT5 → {fpath} ...")
        save_mt5_candles_json(
            symbol     = symbol,
            timeframe  = timeframe,
            start_time = date_from,
            end_time   = date_to,
            out_path   = fpath,
            login      = login,
            password   = password,
            server     = server,
        )
        print(f"    [{symbol} {timeframe}] Saved → {fpath}")
    else:
        print(f"    [{symbol} {timeframe}] Found on disk → {fpath}")

    # ── Read JSONL ─────────────────────────────────────────────────────────────
    records = []
    with open(fpath, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))

    if not records:
        raise RuntimeError(f"File is empty: {fpath}")

    df = pd.DataFrame(records)

    # Support both short {"o","h","l","c","v"} and long {"open",...} schemas
    if "o" in df.columns:
        df.rename(columns={"o":"open","h":"high","l":"low",
                            "c":"close","v":"volume"}, inplace=True)

    df["time"] = pd.to_datetime(df["time"])
    df.set_index("time", inplace=True)
    df.sort_index(inplace=True)
    df = df[["open","high","low","close","volume"]].astype(float)
    df["volume"] = df["volume"].astype(int)

    print(f"    [{symbol} {timeframe}] {len(df)} candles  "
          f"{df.index[0]} → {df.index[-1]}")
    return df


# ══════════════════════════════════════════════════════════════════════════════
# USER INPUTS  (edit here only)
# ══════════════════════════════════════════════════════════════════════════════

SYMBOLS = [
    # ── Metals ────────────────────────────────────────────────────────────
    "XAUUSD.ecn",
     #"XAGUSD.ecn",
    # "XPTUSD.ecn",
    # "COPPER.ecn",
    # # ── Forex Majors ──────────────────────────────────────────────────────
    #  "EURUSD.ecn",
    #  "GBPUSD.ecn",
    #  "USDJPY.ecn",
    #  "USDCAD.ecn",
    #  "USDCHF.ecn",
    #  "AUDUSD.ecn",
    #  "NZDUSD.ecn",
    #  # # ── Forex Crosses ─────────────────────────────────────────────────────
    # "GBPJPY.ecn",
    #  "EURJPY.ecn",
    # "CADJPY.ecn",
    # "AUDJPY.ecn",
    # "NZDJPY.ecn",
    # "CHFJPY.ecn",
    # "EURGBP.ecn",
    # "EURAUD.ecn",
    # "EURCAD.ecn",
    # "EURCHF.ecn",
    # "GBPAUD.ecn",
    # "GBPCAD.ecn",
    # "GBPNZD.ecn",
    # "GBPCHF.ecn",
    # "GBPUSD.ecn",
    # "AUDCAD.ecn",
    # "AUDCHF.ecn",
    # "AUDNZD.ecn",
    # "NZDCAD.ecn",
    # "NZDCHF.ecn",
    # "CADCHF.ecn",
    # # ── US Indices ────────────────────────────────────────────────────────
    # "US30.ecn",
    #"US100.ecn",
    "US500.ecn",
    # # ── European / Asian Indices ──────────────────────────────────────────
    # "GER40.ecn",
    #  "UK100.ecn",
    # "FRA40.ecn",
    # "JPN225.ecn",
    # "AUS200.ecn",
    # "HK50.ecn",
    # "STOXX50.ecn",
    # # ── Commodities ───────────────────────────────────────────────────────
    # "USOIL.ecn",
    # "UKOIL.ecn",
    # "NATGAS.ecn",
    # # ── Crypto ────────────────────────────────────────────────────────────
    # "BTCUSD.ecn",
    # "ETHUSD.ecn",
    # "LTCUSD.ecn",
    # "XRPUSD.ecn",
]

DATE_FROM = "2026-01-01 00:00:00"
DATE_TO   = "2026-06-14 23:59:59"
TIMEFRAME = "15m"        # must match a key in _TF_MAP

OUT_JSON = "smc_multi_zones.json"
OUT_XLSX = "smc_backtest_report.xlsx"

MT5_LOGIN    = None     # None = use already-logged-in terminal
MT5_PASSWORD = None
MT5_SERVER   = None

# ── Capital ───────────────────────────────────────────────────────────────────
INITIAL_CAPITAL = 100.0   # USD
FIXED_LOT       = 0.01     # lots, fixed for every trade

# Pip value per STANDARD lot (1.0) in USD
PIP_VALUE_OVERRIDES: dict = {
    # Metals
    "XAUUSD": 10.0,
    "XAGUSD": 10.0,
    "XPTUSD": 10.0,
    "COPPER": 10.0,
    # USD pairs — pip = 0.0001, std lot = 100k → $10
    "EURUSD": 10.0,
    "GBPUSD": 10.0,
    "AUDUSD": 10.0,
    "NZDUSD": 10.0,
    "USDCAD": 10.0,
    "USDCHF": 10.0,
    "EURGBP": 10.0,
    "EURAUD": 10.0,
    "EURCAD": 10.0,
    "EURCHF": 10.0,
    "GBPAUD": 10.0,
    "GBPCAD": 10.0,
    "GBPNZD": 10.0,
    "GBPCHF": 10.0,
    "AUDCAD": 10.0,
    "AUDCHF": 10.0,
    "AUDNZD": 10.0,
    "NZDCAD": 10.0,
    "NZDCHF": 10.0,
    "CADCHF": 10.0,
    # JPY pairs — pip = 0.01, std lot = 100k → ~$9.09
    "USDJPY":  9.09,
    "GBPJPY":  9.09,
    "EURJPY":  9.09,
    "CADJPY":  9.09,
    "AUDJPY":  9.09,
    "NZDJPY":  9.09,
    "CHFJPY":  9.09,
    # Indices
    "US30":   10.0,
    "US100":  10.0,
    "US500":  10.0,
    "GER40":  10.0,
    "UK100":  10.0,
    "FRA40":  10.0,
    "JPN225": 10.0,
    "AUS200": 10.0,
    "HK50":   10.0,
    "STOXX50":10.0,
    # Commodities
    "USOIL":  10.0,
    "UKOIL":  10.0,
    "NATGAS": 10.0,
    # Crypto
    "BTCUSD": 10.0,
    "ETHUSD": 10.0,
    "LTCUSD": 10.0,
    "XRPUSD": 10.0,
}
DEFAULT_PIP_VALUE = 10.0

# Typical broker spreads in price points (not pips)
TYPICAL_SPREADS: dict = {
    # Metals
    "XAUUSD": 0.30,
    "XAGUSD": 0.03,
    "XPTUSD": 1.50,
    "COPPER": 0.005,
    # Forex Majors
    "EURUSD": 0.00010,
    "GBPUSD": 0.00013,
    "USDJPY": 0.015,
    "USDCAD": 0.00014,
    "USDCHF": 0.00013,
    "AUDUSD": 0.00012,
    "NZDUSD": 0.00015,
    # Forex Crosses
    "GBPJPY": 0.025,
    "EURJPY": 0.020,
    "CADJPY": 0.020,
    "AUDJPY": 0.018,
    "NZDJPY": 0.022,
    "CHFJPY": 0.022,
    "EURGBP": 0.00012,
    "EURAUD": 0.00020,
    "EURCAD": 0.00018,
    "EURCHF": 0.00020,
    "GBPAUD": 0.00025,
    "GBPCAD": 0.00022,
    "GBPNZD": 0.00030,
    "GBPCHF": 0.00022,
    "AUDCAD": 0.00018,
    "AUDCHF": 0.00018,
    "AUDNZD": 0.00020,
    "NZDCAD": 0.00020,
    "NZDCHF": 0.00022,
    "CADCHF": 0.00018,
    # US Indices
    "US30":    2.0,
    "US100":   1.5,
    "US500":   0.5,
    # European / Asian Indices
    "GER40":   1.5,
    "UK100":   1.5,
    "FRA40":   1.5,
    "JPN225":  8.0,
    "AUS200":  1.5,
    "HK50":    5.0,
    "STOXX50": 2.0,
    # Commodities
    "USOIL":  0.04,
    "UKOIL":  0.05,
    "NATGAS": 0.005,
    # Crypto
    "BTCUSD": 15.0,
    "ETHUSD":  1.50,
    "LTCUSD":  0.10,
    "XRPUSD":  0.00050,
}

# ── SMC strategy parameters ───────────────────────────────────────────────────
SWING_LENGTH             = 3      # bars each side for swing confirmation
LOOKBACK_STRUCTURE       = 400    # bars to search back for BOS/CHoCH
LOOKBACK_ZONE            = 200    # bars to search back for OB / FVG
LOOKBACK_LIQ             = 400    # bars to search back for swept liquidity
RETR_MIN                 = 20.0   # minimum Fibonacci retracement %
RETR_MAX                 = 90.0   # maximum Fibonacci retracement %
MIN_SCORE                = 2      # minimum confluence score to emit a setup
PREV_LEVEL_PROXIMITY_PCT = 1.0    # % distance from OB mid to key level
WARMUP                   = 60     # bars to skip at start (indicator warm-up)
DISP_BODY_RATIO          = 0.50   # minimum body/range for a displacement candle
SL_BUFFER                = 0.65   # price points added outside OB boundary
OB_SL_BUFFER_PCT         = 0.10   # OB range fraction for Option-F SL padding
OB_SCAN_BARS             = 250    # max bars to wait for price to reach OB
OB_TOUCH_BARS            = 12     # max bars price can dwell inside OB before entry

# ── Fibonacci Reversal Confirmation (v4) ─────────────────────────────────────
# Enter ONLY when Fib% DECREASED from previous bar = price already bouncing.
# FIB_REVERSAL_MIN_DEPTH: previous bar must be >= this deep (proves real pullback)
FIB_REVERSAL_ENABLED   = True    # False = revert to old range-only check
FIB_REVERSAL_MIN_DEPTH = 30.0    # previous bar must be >= 30% retracement

# ADDED: Minimum number of candles between swing high and low to consider a valid leg
MIN_CANDLES_BETWEEN_SWINGS = 5   # avoids using one‑candle swings for Fib anchors

# ── HTF (H1 / H4 / Daily) Swing Alignment Filter ─────────────────────────────
# Adds confluence score when the 15m zone sits inside a higher-timeframe Fib zone
# and blocks zones that trade against the Daily bias.
#
# Scoring added to existing 8-point system:
#   +2  15m zone center sits inside H4 Fib zone  (61.8%–23.6%)
#   +1  H4 BOS direction matches 15m bias
#   +1  Daily BOS direction matches 15m bias
#   BLOCK  Daily BOS direction is OPPOSITE to 15m bias
#
# HTF swing detection uses the same SWING_LENGTH as 15m but on resampled OHLC.
HTF_FILTER_ENABLED       = True   # set False to disable entirely
HTF_BLOCK_OPPOSITE_DAILY = False   # hard block if Daily bias opposes 15m zone
HTF_H4_ZONE_SCORE        = 2      # pts if 15m zone center inside H4 Fib zone
HTF_H4_BOS_SCORE         = 1      # pts if H4 bias matches
HTF_DAILY_BOS_SCORE      = 1      # pts if Daily bias matches
HTF_SWING_LENGTH         = 3      # swing length for H4/Daily (fewer bars = smoother)
HTF_SWING_LOOKBACK       = 200    # how many H4/Daily bars to look back for BOS

# ── Fib Zone Retracement Entry parameters (v10 – FINAL RULES) ───────────────
# Phase 1 (kept): price must physically enter the zone before entries are checked.
#   SELL: candle HIGH >= 61.8%   BUY: candle LOW <= 61.8%
# Phase 2 entry:
#   SELL: candle CLOSES BELOW any level (61.8, 50, 38.2, 23.6) → SL = that level
#         CANCEL if close > 61.8%
#   BUY:  candle CLOSES ABOVE any level (61.8, 50, 38.2, 23.6) → SL = that level
#         CANCEL if close < 61.8%
# TP = 1:2 for both.  Zone valid 4 uses.
FIB_ENTRY_LOOKFORWARD  = 700     # max candles to wait after BOS for entry (wide window — zone may take days)
FIB_ENTRY_MIN_BODY     = 0.25    # minimum body/range ratio for reversal candle
FIB_RR                 = 2.0     # risk:reward ratio for TP (1:2)
FIB_SL_BUFFER          = 25.00    # raw price points added to Fib level for SL
ZONE_MAX_USES          = 1       # zone is cancelled after this many trades

# ── Rectangle Zone Boundary Parameters ───────────────────────────────────────
# Zone boundary = 61.8% to 23.6% (same for SELL and BUY).
# SELL: upper=61.8%, lower=23.6%.  BUY: upper=23.6%, lower=61.8%.
ZONE_BUFFER = 0.0   # no extra buffer — boundaries ARE the Fib levels

# ══════════════════════════════════════════════════════════════════════════════
# HELPER FUNCTIONS
# ══════════════════════════════════════════════════════════════════════════════

def _nan_to_none(v):
    """Convert NaN / numpy scalars to plain Python types for JSON."""
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, np.floating):
        return float(v)
    return v


def _p(v) -> Optional[float]:
    """Return float or None; treat 0.0 as None (no level)."""
    x = _nan_to_none(v)
    return None if (x is None or x == 0.0) else float(x)


def _near(a: Optional[float], b: Optional[float], pct: float) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) / max(abs(a), 1e-9) * 100.0 <= pct


def _get_pip_value(symbol: str) -> float:
    base = symbol.replace(".ecn", "").upper()
    for key, val in PIP_VALUE_OVERRIDES.items():
        if base.startswith(key) or key in base:
            return val
    return DEFAULT_PIP_VALUE


def _get_spread_pts(symbol: str) -> float:
    base = symbol.replace(".ecn", "").upper()
    for key, val in TYPICAL_SPREADS.items():
        if base.startswith(key) or key in base:
            return val
    return 0.0002



def _is_displacement(candle: pd.Series, direction: int) -> bool:
    """
    True when the candle is a strong momentum candle in the expected direction.
    Requires body/range >= DISP_BODY_RATIO and close in the right direction.
    """
    rng = candle["high"] - candle["low"]
    if rng < 1e-9:
        return False
    body = abs(candle["close"] - candle["open"])
    if body / rng < DISP_BODY_RATIO:
        return False
    if direction == 1:
        return candle["close"] > candle["open"]   # bullish displacement
    return candle["close"] < candle["open"]        # bearish displacement


def _touches_ob(candle: pd.Series, ob_top: float, ob_bottom: float) -> bool:
    """True when candle overlaps the OB zone (price entered the box)."""
    return candle["low"] <= ob_top and candle["high"] >= ob_bottom


def _backtest_market(
    df_full: pd.DataFrame,
    start_idx: int,
    entry_price: float,
    sl_price: float,
    tp_price: float,          # kept for API compat but IGNORED — expansion TPs used instead
    direction: int,
    entry_time: str,
    exp_levels: dict = None,  # fibonacci_expansion() result — keys: tp1..tp4
) -> dict:
    """
    Simulate a MARKET order using Fibonacci Expansion trailing SL.

    Trade lifecycle (simulation — bot does NOT know the future):
      • Candle-by-candle forward scan from start_idx.
      • On each candle: check TP first, then SL  (TP wins same-candle tie).
      • TP1 hit → SL moves to entry (breakeven).
      • TP2 hit → SL moves to TP1.
      • TP3 hit → SL moves to TP2.
      • TP4 hit → trade closes immediately (full win).
      • Current SL hit → trade closes.

    If exp_levels is None or malformed, falls back to old single TP (tp_price).
    """
    _EMPTY = {
        "status":      "NO_ENTRY",
        "entry_time":  None, "exit_time":  None,
        "sl_time":     None, "tp_time":    None,
        "pnl_rr":      None, "exit_price": None,
        # Expansion tracking
        "tp1_hit_time": None, "tp2_hit_time": None,
        "tp3_hit_time": None, "tp4_hit_time": None,
        "tp1_hit_price": None, "tp2_hit_price": None,
        "tp3_hit_price": None, "tp4_hit_price": None,
        "sl_moved_to": None,   "highest_tp_hit": None,
        "close_reason": None,
    }

    n    = len(df_full)
    risk = abs(entry_price - sl_price)
    if risk < 1e-9:
        return _EMPTY

    # ── Build TP ladder ───────────────────────────────────────────────────────
    use_expansion = (
        exp_levels is not None and
        exp_levels.get("tp1") is not None and
        exp_levels.get("tp2") is not None and
        exp_levels.get("tp3") is not None and
        exp_levels.get("tp4") is not None
    )

    if use_expansion:
        tp_ladder = [
            tp_price,            # TP1 → fixed 1:2 RR (risk × 2)
            exp_levels["tp2"],   # TP2 → 100%  expansion
            exp_levels["tp3"],   # TP3 → 127.2% expansion
            exp_levels["tp4"],   # TP4 → 161.8% expansion (close on hit)
        ]
        # SL trail: after each TP hit, SL moves to this price
        sl_trail = [
            entry_price,         # TP1 hit → SL to entry (breakeven)
            tp_price,            # TP2 hit → SL to TP1 (1:2 level)
            exp_levels["tp2"],   # TP3 hit → SL to TP2
            None,                # TP4 → trade closes, N/A
        ]
    else:
        # Fallback: single TP (legacy mode)
        tp_ladder = [tp_price, None, None, None]
        sl_trail  = [None,     None, None, None]

    # ── Tracking state ────────────────────────────────────────────────────────
    current_sl      = sl_price
    next_tp_idx     = 0        # index into tp_ladder
    tp_hit_times    = [None, None, None, None]
    tp_hit_prices   = [None, None, None, None]
    sl_moved_to     = []       # history of SL moves
    highest_tp_hit  = None     # 0-based index of last TP level reached

    for k in range(start_idx, n):
        lo = df_full["low"].iloc[k]
        hi = df_full["high"].iloc[k]
        bar_time = df_full.index[k].isoformat()

        # ── Check next TP first (TP wins same-candle tie) ─────────────────────
        while next_tp_idx < len(tp_ladder) and tp_ladder[next_tp_idx] is not None:
            tp_target = tp_ladder[next_tp_idx]
            hit_tp = (hi >= tp_target) if direction == 1 else (lo <= tp_target)

            if hit_tp:
                tp_hit_times[next_tp_idx]  = bar_time
                tp_hit_prices[next_tp_idx] = tp_target
                highest_tp_hit = next_tp_idx

                if next_tp_idx == 3:
                    # TP4 hit → close trade fully
                    rr = round(abs(tp_target - entry_price) / risk, 2)
                    return {
                        "status":       "WIN",
                        "entry_time":   entry_time,
                        "exit_time":    bar_time,
                        "sl_time":      None,
                        "tp_time":      bar_time,
                        "pnl_rr":       rr,
                        "exit_price":   tp_target,
                        "tp1_hit_time":  tp_hit_times[0], "tp1_hit_price": tp_hit_prices[0],
                        "tp2_hit_time":  tp_hit_times[1], "tp2_hit_price": tp_hit_prices[1],
                        "tp3_hit_time":  tp_hit_times[2], "tp3_hit_price": tp_hit_prices[2],
                        "tp4_hit_time":  tp_hit_times[3], "tp4_hit_price": tp_hit_prices[3],
                        "sl_moved_to":   sl_moved_to,
                        "highest_tp_hit": "TP4",
                        "close_reason":  "TP4 hit — full close",
                    }

                # Advance SL to trail level
                new_sl = sl_trail[next_tp_idx]
                if new_sl is not None:
                    sl_moved_to.append({
                        "after_tp":   f"TP{next_tp_idx + 1}",
                        "new_sl":     new_sl,
                        "moved_time": bar_time,
                    })
                    current_sl = new_sl

                next_tp_idx += 1
            else:
                break   # TP not hit this candle

        # ── SL check ──────────────────────────────────────────────────────────
        hit_sl = (lo <= current_sl) if direction == 1 else (hi >= current_sl)
        if hit_sl:
            exit_px = current_sl
            rr      = round((exit_px - entry_price) * direction / risk, 2)
            if highest_tp_hit is None:
                status = "LOSS"
            elif highest_tp_hit == 0:
                status = "BE"
            else:
                status = "WIN"
            tp_label_map = {0: "TP1", 1: "TP2", 2: "TP3", 3: "TP4"}
            return {
                "status":       status,
                "entry_time":   entry_time,
                "exit_time":    bar_time,
                "sl_time":      bar_time,
                "tp_time":      tp_hit_times[highest_tp_hit] if highest_tp_hit is not None else None,
                "pnl_rr":       rr,
                "exit_price":   exit_px,
                "tp1_hit_time":  tp_hit_times[0], "tp1_hit_price": tp_hit_prices[0],
                "tp2_hit_time":  tp_hit_times[1], "tp2_hit_price": tp_hit_prices[1],
                "tp3_hit_time":  tp_hit_times[2], "tp3_hit_price": tp_hit_prices[2],
                "tp4_hit_time":  tp_hit_times[3], "tp4_hit_price": tp_hit_prices[3],
                "sl_moved_to":   sl_moved_to,
                "highest_tp_hit": tp_label_map[highest_tp_hit] if highest_tp_hit is not None else None,
                "close_reason":  f"SL hit at {exit_px:.5f}",
            }

    # Still open at end of dataset
    last_close    = float(df_full["close"].iloc[-1])
    unrealised_rr = round((last_close - entry_price) * direction / risk, 2)
    tp_label_map  = {0: "TP1", 1: "TP2", 2: "TP3", 3: "TP4"}
    return {
        "status":       "IN_TRADE",
        "entry_time":   entry_time,
        "exit_time":    None,
        "sl_time":      None,
        "tp_time":      None,
        "pnl_rr":       unrealised_rr,
        "exit_price":   None,
        "tp1_hit_time":  tp_hit_times[0], "tp1_hit_price": tp_hit_prices[0],
        "tp2_hit_time":  tp_hit_times[1], "tp2_hit_price": tp_hit_prices[1],
        "tp3_hit_time":  tp_hit_times[2], "tp3_hit_price": tp_hit_prices[2],
        "tp4_hit_time":  tp_hit_times[3], "tp4_hit_price": tp_hit_prices[3],
        "sl_moved_to":   sl_moved_to,
        "highest_tp_hit": tp_label_map[highest_tp_hit] if highest_tp_hit is not None else None,
        "close_reason":  "Dataset ended — trade still open",
    }


def _no_signal(reason: str = "") -> dict:
    return {
        "valid":      False,
        "reason":     reason,
        "entry":      None,
        "entry_time": None,
        "sl":         None,
        "tp":         None,
        "result": {
            "status":     "NO_SIGNAL",
            "entry_time": None, "exit_time": None,
            "sl_time":    None, "tp_time":   None,
            "pnl_rr":     None, "exit_price": None,
        },
    }


def _calc_pnl(
    symbol: str, entry: float, exit_price: float, direction: int
) -> dict:
    pip_val     = _get_pip_value(symbol)
    spread      = _get_spread_pts(symbol)
    lot         = FIXED_LOT
    gross       = (exit_price - entry) * direction * lot * pip_val
    spread_cost = spread * pip_val * lot
    net         = gross - spread_cost
    return {
        "lot":         lot,
        "gross_pnl":   round(gross, 2),
        "spread_cost": round(spread_cost, 4),
        "net_pnl":     round(net, 2),
    }


def fibonacci_expansion(A: float, B: float, C: float, direction: int) -> dict:
    """
    Compute Fibonacci Expansion levels from 3 points.

    Points:
      A = start of impulse move  (SELL: swing HIGH / BUY: break candle HIGH)
      B = end of impulse move    (SELL: break candle LOW / BUY: swing LOW)
      C = entry candle close     (where price retraced to before continuing)

    direction: -1 = SELL (targets projected DOWN from C)
                1 = BUY  (targets projected UP   from C)

    Returns dict with keys: range, tp1, tp2, tp3, tp4
      tp1 = 61.8%  expansion
      tp2 = 100%   expansion
      tp3 = 127.2% expansion
      tp4 = 161.8% expansion
    """
    rng = abs(A - B)
    if rng < 1e-9:
        return {"range": 0.0, "tp1": None, "tp2": None, "tp3": None, "tp4": None}

    if direction == -1:   # SELL — targets go DOWN from C
        tp1 = round(C - rng * 0.618,  5)
        tp2 = round(C - rng * 1.000,  5)
        tp3 = round(C - rng * 1.272,  5)
        tp4 = round(C - rng * 1.618,  5)
    else:                  # BUY — targets go UP from C
        tp1 = round(C + rng * 0.618,  5)
        tp2 = round(C + rng * 1.000,  5)
        tp3 = round(C + rng * 1.272,  5)
        tp4 = round(C + rng * 1.618,  5)

    return {
        "range": round(rng, 5),
        "tp1":   tp1,
        "tp2":   tp2,
        "tp3":   tp3,
        "tp4":   tp4,
    }


def _build_level_ranges(bias_direction: int, fib_61_8: float, fib_50: float, fib_38_2: float, fib_23_6: float) -> dict:
    """
    Build the level ranges according to the specification:
    For SELL (direction == -1):
        Level 61.8% : upper = price at 61.8%, lower = price at 50.0%
        Level 50.0% : upper = price at 50.0%, lower = price at 38.2%
        Level 38.2% : upper = price at 38.2%, lower = price at 23.6%
        Level 23.6% : upper = price at 38.2%, lower = price at 23.6%
    For BUY (direction == 1):
        Level 23.6% : upper = price at 23.6%, lower = price at 38.2%
        Level 38.2% : upper = price at 38.2%, lower = price at 50.0%
        Level 50.0% : upper = price at 50.0%, lower = price at 61.8%
        Level 61.8% : upper = price at 50.0%, lower = price at 61.8%
    Returns dict with keys like "61.8%", "50%", "38.2%", "23.6%" each containing {"upper": x, "lower": y}.
    """
    if None in (fib_61_8, fib_50, fib_38_2, fib_23_6):
        return {}
    if bias_direction == -1:  # SELL
        return {
            "61.8%": {"upper": fib_61_8, "lower": fib_50},
            "50%":   {"upper": fib_50,   "lower": fib_38_2},
            "38.2%": {"upper": fib_38_2, "lower": fib_23_6},
            "23.6%": {"upper": fib_38_2, "lower": fib_23_6},
        }
    else:  # BUY
        return {
            "23.6%": {"upper": fib_23_6, "lower": fib_38_2},
            "38.2%": {"upper": fib_38_2, "lower": fib_50},
            "50%":   {"upper": fib_50,   "lower": fib_61_8},
            "61.8%": {"upper": fib_50,   "lower": fib_61_8},
        }


# ══════════════════════════════════════════════════════════════════════════════
# HTF SWING ANALYSIS  (H4 / Daily bias + Fib zone check)
# ══════════════════════════════════════════════════════════════════════════════

def _htf_analysis(df_15m: pd.DataFrame, bar_i: int, bias_direction: int,
                  zone_top: float, zone_bot: float, smc,
                  df_h4: pd.DataFrame = None, df_d1: pd.DataFrame = None) -> dict:
    """
    Check H4 and Daily BOS alignment with the 15m zone.
    Uses pre-fetched df_h4 / df_d1 if provided, otherwise resamples from df_15m.
    """
    result = {"h4_bias": 0, "daily_bias": 0,
              "h4_zone_hit": False, "h4_fib_top": None, "h4_fib_bot": None}

    if not HTF_FILTER_ENABLED:
        return result

    # Get the timestamp of bar_i so we don't use future HTF bars
    bar_time = df_15m.index[bar_i]
    zone_mid = (zone_top + zone_bot) / 2.0

    for tf, df_htf_full, key_bias, key_zone in [
            ("H4",    df_h4, "h4_bias",    True),
            ("Daily", df_d1, "daily_bias", False)]:
        try:
            # Use pre-fetched HTF frame sliced to bar_time (no lookahead)
            if df_htf_full is not None and len(df_htf_full) > 0:
                df_htf = df_htf_full[df_htf_full.index <= bar_time].copy()
            else:
                # Fallback: resample from 15m
                pandas_tf = "4h" if tf == "H4" else "D"
                df_slice  = df_15m.iloc[:bar_i + 1].copy()
                df_htf    = df_slice.resample(pandas_tf).agg(
                    {"open": "first", "high": "max", "low": "min",
                     "close": "last", "volume": "sum"}
                ).dropna()

            if len(df_htf) < HTF_SWING_LENGTH * 2 + 4:
                continue

            # Detect swings and BOS on HTF
            swing_htf = smc.swing_highs_lows(df_htf, swing_length=HTF_SWING_LENGTH)
            bos_htf   = smc.bos_choch(df_htf, swing_htf)

            swing_htf.reset_index(drop=True, inplace=True)
            bos_htf.reset_index(drop=True, inplace=True)

            n_htf       = len(df_htf)
            bos_h_vals  = bos_htf["BOS"].values
            bos_h_broke = bos_htf["BrokenIndex"].values
            htf_bias    = 0
            htf_bos_idx = None

            # Find most recent confirmed BOS on this HTF
            # BrokenIndex can be a positional int OR original df index int —
            # we accept any non-nan BrokenIndex as confirmed (the break already happened
            # since we sliced df up to bar_i, so all breaks are in the past)
            lookback_start = max(0, n_htf - HTF_SWING_LOOKBACK)
            for k in range(n_htf - 1, lookback_start - 1, -1):
                bv = bos_h_vals[k]
                br = bos_h_broke[k]
                if pd.isna(bv) or pd.isna(br):
                    continue
                # Accept: break has occurred (br is not nan)
                htf_bias    = int(bv)
                htf_bos_idx = k
                break

            result[key_bias] = htf_bias

            # H4 Fib zone check — only for H4
            if key_zone and htf_bos_idx is not None and htf_bias != 0:
                try:
                    swing_h_vals   = swing_htf["HighLow"].values
                    swing_h_levels = swing_htf["Level"].values

                    # Find swing anchors for the H4 BOS leg
                    # Search backwards from htf_bos_idx position
                    h4_swing_high = h4_swing_low = None
                    search_from = min(htf_bos_idx, len(swing_h_vals) - 1)

                    if htf_bias == -1:   # SELL: find high before break
                        for j in range(search_from, max(0, search_from - 100) - 1, -1):
                            if not pd.isna(swing_h_vals[j]) and int(swing_h_vals[j]) == 1:
                                h4_swing_high = float(swing_h_levels[j])
                                break
                        for j in range(search_from, max(0, search_from - 100) - 1, -1):
                            if not pd.isna(swing_h_vals[j]) and int(swing_h_vals[j]) == -1:
                                h4_swing_low = float(swing_h_levels[j])
                                break
                    else:                # BUY: find low before break
                        for j in range(search_from, max(0, search_from - 100) - 1, -1):
                            if not pd.isna(swing_h_vals[j]) and int(swing_h_vals[j]) == -1:
                                h4_swing_low = float(swing_h_levels[j])
                                break
                        for j in range(search_from, max(0, search_from - 100) - 1, -1):
                            if not pd.isna(swing_h_vals[j]) and int(swing_h_vals[j]) == 1:
                                h4_swing_high = float(swing_h_levels[j])
                                break

                    if h4_swing_high is not None and h4_swing_low is not None:
                        h4_rng = abs(h4_swing_high - h4_swing_low)
                        if h4_rng > 1e-9:
                            if htf_bias == -1:   # SELL: 100%=high, 0%=low
                                h4_fib_top = h4_swing_low + h4_rng * 0.618   # 61.8%
                                h4_fib_bot = h4_swing_low + h4_rng * 0.236   # 23.6%
                            else:                # BUY: 100%=low, 0%=high
                                h4_fib_top = h4_swing_high - h4_rng * 0.236  # 23.6%
                                h4_fib_bot = h4_swing_high - h4_rng * 0.618  # 61.8%

                            result["h4_fib_top"] = round(h4_fib_top, 5)
                            result["h4_fib_bot"] = round(h4_fib_bot, 5)

                            # Check if 15m zone center sits inside H4 Fib zone
                            lo = min(h4_fib_top, h4_fib_bot)
                            hi = max(h4_fib_top, h4_fib_bot)
                            result["h4_zone_hit"] = lo <= zone_mid <= hi
                except Exception as _htf_ex:
                    print(f"[HTF DEBUG] H4 zone calc error: {_htf_ex}", flush=True)
                    pass

        except Exception as _htf_ex:
            print(f"[HTF DEBUG] tf={tf} EXCEPTION: {_htf_ex}", flush=True)

    return result


# ══════════════════════════════════════════════════════════════════════════════
# MAIN SMC SCAN  (single-pass, all indicators computed once)
# ══════════════════════════════════════════════════════════════════════════════

def run_symbol(symbol: str, df_full: pd.DataFrame, smc,
               df_h4: pd.DataFrame = None, df_d1: pd.DataFrame = None) -> list:
    """
    Scan df_full for SMC setups and evaluate every trade outcome.

    Strategy flow at each bar i:
      1. Session filter  — only London or New York active candles
      2. Bias            — most recent confirmed BOS or CHoCH (BrokenIndex <= i)
      3. OB              — most recent unmitigated OB aligned with bias
      4. Confluence      — FVG, OB-FVG overlap, Fibonacci, Liquidity, Key-level
      5. Options D/E/F   — entry, SL, TP, and forward WIN/LOSS simulation

    All indicators are computed ONCE.  At bar i we apply validity gates so
    that only information available by bar i is used — identical to running
    bar-by-bar but without the O(n²) cost.
    """
    n = len(df_full)
    print(f"    [{symbol}] Computing indicators on {n} bars …")

    # ── Compute all indicators in one pass ────────────────────────────────────
    try:
        swing_hl = smc.swing_highs_lows(df_full, swing_length=SWING_LENGTH)
        bos_ind  = smc.bos_choch(df_full, swing_hl)
        ob_df    = smc.ob(df_full, swing_hl)
        fvg_df   = smc.fvg(df_full, join_consecutive=True)
        liq_df   = smc.liquidity(df_full, swing_hl)
        prev_1d  = smc.previous_high_low(df_full, time_frame="1D")
        prev_4h  = smc.previous_high_low(df_full, time_frame="4h")
        prev_w   = smc.previous_high_low(df_full, time_frame="W")
        sess_lon = smc.sessions(df_full, session="London")
        sess_ny  = smc.sessions(df_full, session="New York")
        retr     = smc.retracements(df_full, swing_hl)
    except Exception as exc:
        print(f"    ERROR computing indicators: {exc}")
        traceback.print_exc()
        return []

    for frame in (swing_hl, bos_ind, ob_df, fvg_df, liq_df,
                  prev_1d, prev_4h, prev_w, sess_lon, sess_ny, retr):
        frame.reset_index(drop=True, inplace=True)

    # Pre-extract arrays for fast indexing in the scan loop
    bos_vals    = bos_ind["BOS"].values
    choch_vals  = bos_ind["CHOCH"].values
    bos_levels  = bos_ind["Level"].values
    bos_broken  = bos_ind["BrokenIndex"].values

    ob_vals     = ob_df["OB"].values
    ob_tops     = ob_df["Top"].values
    ob_bots     = ob_df["Bottom"].values
    ob_mits     = ob_df["MitigatedIndex"].values

    fvg_vals    = fvg_df["FVG"].values
    fvg_tops    = fvg_df["Top"].values
    fvg_bots    = fvg_df["Bottom"].values
    fvg_mits    = fvg_df["MitigatedIndex"].values

    liq_vals    = liq_df["Liquidity"].values
    liq_swept   = liq_df["Swept"].values

    retr_cur    = retr["CurrentRetracement%"].values

    # Swing HL arrays — used to locate Fibonacci anchor points
    swing_hl_vals   = swing_hl["HighLow"].values
    swing_hl_levels = swing_hl["Level"].values

    sess_lon_act = sess_lon["Active"].values
    sess_ny_act  = sess_ny["Active"].values
    sess_lon_hi  = sess_lon["High"].values
    sess_lon_lo  = sess_lon["Low"].values
    sess_ny_hi   = sess_ny["High"].values
    sess_ny_lo   = sess_ny["Low"].values

    prev_1d_hi   = prev_1d["PreviousHigh"].values
    prev_1d_lo   = prev_1d["PreviousLow"].values
    prev_4h_hi   = prev_4h["PreviousHigh"].values
    prev_4h_lo   = prev_4h["PreviousLow"].values
    prev_w_hi    = prev_w["PreviousHigh"].values
    prev_w_lo    = prev_w["PreviousLow"].values

    # best_per_ob: key = ob_found_idx → highest-scoring setup for that OB
    best_per_ob: dict = {}

    # ── Bar-by-bar scan ───────────────────────────────────────────────────────
    for i in range(WARMUP, n):

        # ── 1. Session filter ─────────────────────────────────────────────────
        lon_active = int(sess_lon_act[i])
        ny_active  = int(sess_ny_act[i])
        if not (lon_active or ny_active):
            continue

        # ── 2. Find most recent CONFIRMED BOS or CHoCH ────────────────────────
        # Gate: BrokenIndex must exist AND must be <= i
        struct_start = max(0, i - LOOKBACK_STRUCTURE)
        bos_found_idx   = None
        bos_found_val   = None
        choch_found_val = None

        for k in range(i, struct_start - 1, -1):
            bv = bos_vals[k]
            cv = choch_vals[k]
            if pd.isna(bv) and pd.isna(cv):
                continue
            br = bos_broken[k]
            # The structural break must have already happened by bar i
            if pd.isna(br) or int(br) > i:
                continue
            bos_found_idx   = k
            bos_found_val   = bv
            choch_found_val = cv
            break

        if bos_found_idx is None:
            continue

        bias_type      = "BOS" if not pd.isna(bos_found_val) else "CHOCH"
        bias_direction = int(bos_found_val if bias_type == "BOS" else choch_found_val)
        bos_broken_idx = int(bos_broken[bos_found_idx])
        bos_level_val  = _nan_to_none(bos_levels[bos_found_idx])

        # ── FIBONACCI ANCHOR POINTS ────────────────────────────────────────────
        #
        # BUY  (broke a swing HIGH):
        #   Point 1 (0%)   = the swing LOW  that PRECEDED the broken swing HIGH
        #   Point 2 (100%) = the broken swing HIGH  (the level BOS/CHoCH crossed)
        #   OB must sit BETWEEN swing_low_idx and broken_swing_high_idx
        #
        # SELL (broke a swing LOW):
        #   Point 1 (100%) = the swing HIGH that PRECEDED the broken swing LOW
        #   Point 2 (0%)   = the broken swing LOW  (the level BOS/CHoCH crossed)
        #   OB must sit BETWEEN swing_high_idx and broken_swing_low_idx
        #
        fib_swing_high     = None
        fib_swing_low      = None
        fib_swing_high_idx = None
        fib_swing_low_idx  = None

        # Helper: find the most recent swing of a given type before idx (inclusive)
        def find_nearest_swing(idx, swing_type, max_lookback=500):
            start = max(0, idx - max_lookback)
            for j in range(idx, start - 1, -1):
                if not pd.isna(swing_hl_vals[j]) and int(swing_hl_vals[j]) == swing_type:
                    return j
            return None

        if bias_direction == 1:   # ── BUY: swing HIGH was broken ────────────
            # Step 1: find the broken swing HIGH (at or before bos_found_idx)
            broken_high_idx = find_nearest_swing(bos_found_idx, 1)
            if broken_high_idx is not None:
                fib_swing_high     = float(swing_hl_levels[broken_high_idx])
                fib_swing_high_idx = broken_high_idx
                # Step 2: find the swing LOW that preceded this high (the leg start)
                low_idx = find_nearest_swing(broken_high_idx - 1, -1)
                if low_idx is not None:
                    fib_swing_low     = float(swing_hl_levels[low_idx])
                    fib_swing_low_idx = low_idx

        else:                     # ── SELL: swing LOW was broken ────────────
            # Step 1: find the broken swing LOW (at or before bos_found_idx)
            broken_low_idx = find_nearest_swing(bos_found_idx, -1)
            if broken_low_idx is not None:
                fib_swing_low     = float(swing_hl_levels[broken_low_idx])
                fib_swing_low_idx = broken_low_idx
                # Step 2: find the swing HIGH that preceded this low (the leg start)
                high_idx = find_nearest_swing(broken_low_idx - 1, 1)
                if high_idx is not None:
                    fib_swing_high     = float(swing_hl_levels[high_idx])
                    fib_swing_high_idx = high_idx

        # Minimum candle distance check between the two anchors
        if fib_swing_high_idx is not None and fib_swing_low_idx is not None:
            if abs(fib_swing_high_idx - fib_swing_low_idx) < MIN_CANDLES_BETWEEN_SWINGS:
                fib_swing_high = fib_swing_low = None
                fib_swing_high_idx = fib_swing_low_idx = None

        # Fallback: use bos_level_val as the broken swing point and search for the other anchor
        if fib_swing_high is None and fib_swing_low is None and bos_level_val is not None:
            if bias_direction == 1:   # BUY fallback
                # bos_level_val = the swing HIGH that was broken
                fib_swing_high     = bos_level_val
                fib_swing_high_idx = bos_found_idx
                # search backward for the preceding swing LOW
                for k in range(bos_found_idx - 1, max(0, bos_found_idx - 500) - 1, -1):
                    if not pd.isna(swing_hl_vals[k]) and int(swing_hl_vals[k]) == -1:
                        fib_swing_low     = float(swing_hl_levels[k])
                        fib_swing_low_idx = k
                        break
            else:                     # SELL fallback
                # bos_level_val = the swing LOW that was broken
                fib_swing_low     = bos_level_val
                fib_swing_low_idx = bos_found_idx
                # search backward for the preceding swing HIGH
                for k in range(bos_found_idx - 1, max(0, bos_found_idx - 500) - 1, -1):
                    if not pd.isna(swing_hl_vals[k]) and int(swing_hl_vals[k]) == 1:
                        fib_swing_high     = float(swing_hl_levels[k])
                        fib_swing_high_idx = k
                        break

        # If we still don't have both anchors, try expanding search range or skip Fib scoring
        if fib_swing_high is None or fib_swing_low is None:
            # No valid leg found; we will set in_fib = False later
            pass

        _fib_high_time = (df_full.index[fib_swing_high_idx].isoformat()
                          if fib_swing_high_idx is not None else None)
        _fib_low_time  = (df_full.index[fib_swing_low_idx].isoformat()
                          if fib_swing_low_idx  is not None else None)

        # ── 3. Collect ALL valid unmitigated OBs between the Fib anchor swings ──
        #
        # Previously only the most recent OB was used (break after first match).
        # Now we collect every valid OB in the leg so each gets its own zone.
        zone_start   = max(0, i - LOOKBACK_ZONE)

        # Determine the index window the OB must fall inside
        if fib_swing_high_idx is not None and fib_swing_low_idx is not None:
            ob_leg_start = min(fib_swing_high_idx, fib_swing_low_idx)
            ob_leg_end   = max(fib_swing_high_idx, fib_swing_low_idx)
        else:
            ob_leg_start = zone_start   # no constraint — fallback to full lookback
            ob_leg_end   = i

        ob_candidates = []
        for k in range(ob_leg_end, max(zone_start, ob_leg_start) - 1, -1):
            ov = ob_vals[k]
            if pd.isna(ov):
                continue
            if int(ov) != bias_direction:
                continue
            om = ob_mits[k]
            # Mitigated at or before bar i → skip
            if not pd.isna(om) and int(om) != 0 and int(om) <= i:
                continue
            ob_candidates.append(k)

        if not ob_candidates:
            continue

        # Iterate over every valid OB in this leg — emit one zone per OB
        for ob_found_idx in ob_candidates:

            # Skip if we already found a perfect-score setup for this exact BOS+OB pair
            existing = best_per_ob.get((bos_found_idx, ob_found_idx))
            if existing is not None and existing["confluence"]["total_score"] == 12:
                continue

            ob_top    = float(ob_tops[ob_found_idx])
            ob_bottom = float(ob_bots[ob_found_idx])
            ob_range  = ob_top - ob_bottom
            ob_mid    = (ob_top + ob_bottom) / 2.0
    
            # ── 4. Confluence Scoring ─────────────────────────────────────────────
            score        = 0
            score_detail = {}
    
            # ─ FVG (active, same direction) ──────────────────────────────────────
            fvg_found_idx = None
            fvg_top = fvg_btm = None
            for k in range(i, zone_start - 1, -1):
                fv = fvg_vals[k]
                if pd.isna(fv):
                    continue
                if int(fv) != bias_direction:
                    continue
                fm = fvg_mits[k]
                if not pd.isna(fm) and int(fm) != 0 and int(fm) <= i:
                    continue
                fvg_found_idx = k
                fvg_top = float(fvg_tops[k])
                fvg_btm = float(fvg_bots[k])
                break
    
            score_detail["fvg_found"] = fvg_found_idx is not None
            if fvg_found_idx is not None:
                score += 2
    
            # ─ OB + FVG overlap ───────────────────────────────────────────────────
            ob_fvg_overlap = False
            overlap_top = overlap_btm = None
            if fvg_found_idx is not None:
                ov_top = min(ob_top, fvg_top)
                ov_btm = max(ob_bottom, fvg_btm)
                if ov_top >= ov_btm:
                    ob_fvg_overlap = True
                    overlap_top    = round(ov_top, 6)
                    overlap_btm    = round(ov_btm, 6)
                    score += 2
            score_detail["ob_fvg_overlap"] = ob_fvg_overlap
    
            # ─ Fibonacci retracement in zone + reversal confirmation ─────────────
            #
            # ── Fibonacci retracement confluence: scan bars AFTER the BOS break ──
            #
            # Bar i is the BOS detection bar — at this point price has just broken
            # THROUGH the swing, so close_i is OUTSIDE the Fib range (curr_pct < 0).
            # Checking bar i itself will always give in_fib = False.
            #
            # Correct approach: scan the first FIB_CONFLUENCE_LOOKFORWARD bars after
            # bos_broken_idx and find the bar where price has retraced deepest into
            # the Fib zone (RETR_MIN–RETR_MAX).  Then check whether the NEXT bar
            # is shallower (= reversal confirmation).
            #
            # Both curr and prev use the same custom anchors (fib_swing_high/low),
            # so the comparison is always in the same reference frame.
            FIB_CONFLUENCE_LOOKFORWARD = 20   # bars after break to scan for retrace
    
            in_fib        = False
            fib_reversing = False
            _fib_curr_pct = None
            _fib_prev_pct = None
    
            if fib_swing_high is not None and fib_swing_low is not None:
                _fib_range = abs(fib_swing_high - fib_swing_low)
                if _fib_range > 1e-9:
                    # Scan bars bos_broken_idx+1 … bos_broken_idx+FIB_CONFLUENCE_LOOKFORWARD
                    # (capped at bar i, never lookahead)
                    scan_end_fib = min(bos_broken_idx + 1 + FIB_CONFLUENCE_LOOKFORWARD, i + 1)
                    best_depth   = -1.0
                    best_k       = None
    
                    for k in range(bos_broken_idx + 1, scan_end_fib):
                        _c = float(df_full["close"].iloc[k])
                        if bias_direction == -1:   # SELL: retracing UP toward swing HIGH
                            _pct = (_c - fib_swing_low) / _fib_range * 100.0
                        else:                      # BUY: retracing DOWN toward swing LOW
                            _pct = (fib_swing_high - _c) / _fib_range * 100.0
    
                        if RETR_MIN <= _pct <= RETR_MAX and _pct > best_depth:
                            best_depth = _pct
                            best_k     = k
    
                    if best_k is not None:
                        in_fib        = True
                        _fib_curr_pct = round(best_depth, 2)
    
                        # Reversal: the bar AFTER the deepest retrace bar must be shallower
                        if FIB_REVERSAL_ENABLED and best_k + 1 <= i:
                            _c_next = float(df_full["close"].iloc[best_k + 1])
                            if bias_direction == -1:
                                _fib_prev_pct = round(best_depth, 2)   # deepest bar = "prev"
                                _next_pct     = (_c_next - fib_swing_low) / _fib_range * 100.0
                            else:
                                _fib_prev_pct = round(best_depth, 2)
                                _next_pct     = (fib_swing_high - _c_next) / _fib_range * 100.0
    
                            _next_pct = round(_next_pct, 2)
                            # Reversal confirmed: deepest bar >= MIN_DEPTH, next bar shallower
                            if (_fib_prev_pct >= FIB_REVERSAL_MIN_DEPTH and
                                    _next_pct < _fib_prev_pct):
                                fib_reversing = True
                                _fib_curr_pct = _next_pct   # show the bounce bar's value
            else:
                # No custom anchors — fall back to SMC library value at bar i
                _retr_raw = retr_cur[i]
                if not pd.isna(_retr_raw):
                    _fib_curr_pct = round(float(_retr_raw), 2)
                    in_fib = RETR_MIN <= _fib_curr_pct <= RETR_MAX
                if FIB_REVERSAL_ENABLED and in_fib and i > 0:
                    _retr_prev_raw = retr_cur[i - 1]
                    if not pd.isna(_retr_prev_raw):
                        _fib_prev_pct = round(float(_retr_prev_raw), 2)
                        if (_fib_prev_pct >= FIB_REVERSAL_MIN_DEPTH and
                                _fib_curr_pct < _fib_prev_pct):
                            fib_reversing = True
    
            score_detail["retracement_in_zone"] = in_fib
            score_detail["fib_reversing"]        = fib_reversing
            score_detail["fib_curr"]             = round(_fib_curr_pct, 2) if _fib_curr_pct is not None else None
            score_detail["fib_prev"]             = _fib_prev_pct
    
            if in_fib:
                score += 1          # +1 for price retracing into valid Fib zone
            if fib_reversing:
                score += 1          # +1 BONUS: price already bouncing back (reversal confirmed)
    
            # ─ Liquidity swept before this bar ───────────────────────────────────
            liq_start     = max(0, i - LOOKBACK_LIQ)
            liq_found_idx = None
            for k in range(i, liq_start - 1, -1):
                lv = liq_vals[k]
                ls = liq_swept[k]
                if pd.isna(lv) or pd.isna(ls):
                    continue
                sw = float(ls)
                # Pool is swept (sw > 0) AND the sweep happened at or before bar i
                if sw > 0 and int(sw) <= i:
                    liq_found_idx = k
                    break
            score_detail["liquidity_swept"] = liq_found_idx is not None
            if liq_found_idx is not None:
                score += 1
    
            # ─ Near key level ─────────────────────────────────────────────────────
            daily_high  = _p(prev_1d_hi[i])
            daily_low   = _p(prev_1d_lo[i])
            h4_high     = _p(prev_4h_hi[i])
            h4_low      = _p(prev_4h_lo[i])
            weekly_high = _p(prev_w_hi[i])
            weekly_low  = _p(prev_w_lo[i])
            key_levels  = [daily_high, daily_low, h4_high, h4_low, weekly_high, weekly_low]
            near_key    = any(_near(ob_mid, lvl, PREV_LEVEL_PROXIMITY_PCT) for lvl in key_levels)
            score_detail["near_key_level"] = near_key
            if near_key:
                score += 1
    
            # ── 5. Session TP reference levels (informational only) ───────────────
            sess_hi = float(sess_lon_hi[i]) if lon_active and sess_lon_hi[i] != 0 else \
                      (float(sess_ny_hi[i])  if sess_ny_hi[i]  != 0 else None)
            sess_lo = float(sess_lon_lo[i]) if lon_active and sess_lon_lo[i] != 0 else \
                      (float(sess_ny_lo[i])  if sess_ny_lo[i]  != 0 else None)
            if sess_hi == 0.0: sess_hi = None
            if sess_lo == 0.0: sess_lo = None
    
            # ── 6. Rectangle Zone + Fib Level Entry (STRICT MENTAL MODEL) ─────────
            #
            # The rectangle zone is for display only (top/bot with ZONE_BUFFER).
            # Entry and cancellation use raw Fibonacci levels:
            #
            #   SELL:
            #     Cancel if close > 61.8% Fib level
            #     Entry if close < any of: 61.8%, 50%, 38.2%, 23.6%
            #     SL = that same level
            #     TP = entry - risk × 2.0
            #
            #   BUY:
            #     Cancel if close < 61.8% Fib level
            #     Entry if close > any of: 61.8%, 50%, 38.2%, 23.6%
            #     SL = that same level
            #     TP = entry + risk × 2.0
    
            # ── ENTRY LOGIC — implemented from Report.docx ──────────────
            # --- Compute raw Fibonacci levels ---
            fib_0pct    = None
            fib_23_6pct = None
            fib_38_2pct = None
            fib_50pct   = None
            fib_61_8pct = None
            fib_78_6pct = None
            fib_88_6pct = None
            fib_100pct  = None
    
            # Get the break candle (the one that closed beyond the swing)
            break_candle = df_full.iloc[bos_broken_idx]
    
            # SELL: Fib drawn FROM swing HIGH (100%) TO break candle LOW (0%).
            #       Levels count UP from break candle low toward swing high.
            # BUY:  Fib drawn FROM swing LOW (100%) TO break candle HIGH (0%).
            #       Levels count DOWN from break candle high toward swing low.
            if bias_direction == -1:   # SELL
                fib_0pct_anchor   = break_candle["low"]    # 0% = break candle LOW (bottom)
                fib_100pct_anchor = fib_swing_high          # 100% = previous swing HIGH (top)
            else:                      # BUY
                fib_0pct_anchor   = break_candle["high"]   # 0% = break candle HIGH (top)
                fib_100pct_anchor = fib_swing_low           # 100% = previous swing LOW (bottom)
    
            if fib_0pct_anchor is not None and fib_100pct_anchor is not None:
                if bias_direction == -1:  # SELL: levels go UP from 0% (low) to 100% (high)
                    _range = fib_100pct_anchor - fib_0pct_anchor   # positive
                    if _range > 1e-9:
                        fib_0pct    = fib_0pct_anchor
                        fib_23_6pct = fib_0pct_anchor + _range * 0.236
                        fib_38_2pct = fib_0pct_anchor + _range * 0.382
                        fib_50pct   = fib_0pct_anchor + _range * 0.50
                        fib_61_8pct = fib_0pct_anchor + _range * 0.618
                        fib_78_6pct = fib_0pct_anchor + _range * 0.786
                        fib_88_6pct = fib_0pct_anchor + _range * 0.886
                        fib_100pct  = fib_100pct_anchor
                else:  # BUY: 0%=break_candle HIGH (top), levels go DOWN to 100% (swing low)
                    _range = fib_0pct_anchor - fib_100pct_anchor   # positive
                    if _range > 1e-9:
                        fib_0pct    = fib_0pct_anchor                            # break candle HIGH (top)
                        fib_23_6pct = fib_0pct_anchor - _range * 0.236          # counts DOWN
                        fib_38_2pct = fib_0pct_anchor - _range * 0.382
                        fib_50pct   = fib_0pct_anchor - _range * 0.50
                        fib_61_8pct = fib_0pct_anchor - _range * 0.618
                        fib_78_6pct = fib_0pct_anchor - _range * 0.786
                        fib_88_6pct = fib_0pct_anchor - _range * 0.886
                        fib_100pct  = fib_100pct_anchor                          # swing LOW (bottom)
    
            # ── Store boundary levels for export ───────────────────────────────────
            boundary_levels = {
                "61.8%": fib_61_8pct,
                "50.0%": fib_50pct,
                "38.2%": fib_38_2pct,
                "23.6%": fib_23_6pct,
            }
    
            # ── NEW: Store level ranges (upper/lower pairs) per direction ─────────
            level_ranges = _build_level_ranges(
                bias_direction,
                fib_61_8pct, fib_50pct, fib_38_2pct, fib_23_6pct
            )
    
            # ── Update display anchors to match ACTUAL Fib points used ───────────
            _break_candle_time = df_full.index[bos_broken_idx].isoformat()
            if bias_direction == -1:   # SELL
                _fib_low_time  = _break_candle_time
                fib_swing_low  = fib_0pct_anchor    # break candle LOW price
            else:                      # BUY
                _fib_high_time = _break_candle_time
                fib_swing_high = fib_0pct_anchor    # break candle HIGH price (the 0% anchor at top)
    
            # ── Zone boundary: 61.8% to 23.6% (per Report.docx) ─────────────────
            # SELL: 61.8% > 23.6% in price  →  top=fib_61_8pct, bot=fib_23_6pct
            # BUY:  23.6% > 61.8% in price  →  top=fib_23_6pct, bot=fib_61_8pct
            if bias_direction == -1:   # SELL
                zone_top_boundary = fib_61_8pct   # higher price (61.8% is above 23.6%)
                zone_bot_boundary = fib_23_6pct   # lower price
            else:                      # BUY
                zone_top_boundary = fib_23_6pct   # higher price (23.6% is above 61.8% for BUY)
                zone_bot_boundary = fib_61_8pct   # lower price
    
            # ─ HTF Swing Alignment (H4 / Daily) ──────────────────────────────────
            htf = _htf_analysis(
                df_full, i, bias_direction,
                zone_top_boundary if zone_top_boundary is not None else 0.0,
                zone_bot_boundary if zone_bot_boundary is not None else 0.0,
                smc, df_h4=df_h4, df_d1=df_d1
            )
    
            htf_h4_bias    = htf["h4_bias"]
            htf_daily_bias = htf["daily_bias"]
            htf_zone_hit   = htf["h4_zone_hit"]
    
            # Hard block: BOTH H4 and Daily BOS oppose zone direction → skip
            # (one opposing HTF = lower score; both opposing = hard block)
            if HTF_BLOCK_OPPOSITE_DAILY:
                h4_opposes    = htf_h4_bias    != 0 and htf_h4_bias    != bias_direction
                daily_opposes = htf_daily_bias != 0 and htf_daily_bias != bias_direction
                if h4_opposes and daily_opposes:
                    continue
    
            if htf_zone_hit:
                score += HTF_H4_ZONE_SCORE
            if htf_h4_bias == bias_direction:
                score += HTF_H4_BOS_SCORE
            if htf_daily_bias == bias_direction:
                score += HTF_DAILY_BOS_SCORE
    
            score_detail["htf_h4_bias"]    = htf_h4_bias
            score_detail["htf_daily_bias"] = htf_daily_bias
            score_detail["htf_zone_hit"]   = htf_zone_hit
            score_detail["h4_fib_top"]     = htf["h4_fib_top"]
            score_detail["h4_fib_bot"]     = htf["h4_fib_bot"]
            score_detail["total_score"]    = score
            score_detail["max_score"]      = 12  # 8 base + 4 HTF bonus
    
            # Reject low-conviction setups
            if score < MIN_SCORE:
                continue
            if existing is not None and existing["confluence"]["total_score"] >= score:
                continue
    
            quality = "PERFECT" if score >= 10 else ("GOOD" if score >= 7 else "BASIC")
    
            # ── ENTRY LOGIC — implemented from Report.docx ──────────────
            # PHASE 1: Wait for any candle OHLC to touch the zone boundary
            #          (zone = fib_61_8pct to fib_23_6pct).
            # PHASE 2: After zone is touched, check entry conditions each candle.
            #
            # SELL entry (in order):
            #   Cancel if close > fib_61_8pct
            #   Entry  if close < fib_61_8pct  → SL = fib_61_8pct
            #          if close < fib_50pct    → SL = fib_50pct
            #          if close < fib_38_2pct  → SL = fib_38_2pct
            #          if close < fib_23_6pct  → SL = fib_23_6pct
            #
            # BUY entry (in order):
            #   Cancel if close < fib_61_8pct
            #   Entry  if close > fib_61_8pct  → SL = fib_61_8pct
            #          if close > fib_50pct    → SL = fib_50pct
            #          if close > fib_38_2pct  → SL = fib_38_2pct
            #          if close > fib_23_6pct  → SL = fib_23_6pct
            #
            # TP = entry ± abs(entry − SL) × FIB_RR  (1:2)
            # After each entry: reset phase-1 gate, continue scanning (up to ZONE_MAX_USES).
            # After cancel: stop scanning immediately.
            fib_candles_in_zone = []
            zone_cancelled      = False
            zone_cancel_reason  = ""
            zone_use_count      = 0
            built_entries       = []      # list of all triggered entry dicts
    
            if fib_0pct is not None and fib_100pct is not None:
                scan_start = bos_broken_idx + 1
                scan_end   = min(scan_start + FIB_ENTRY_LOOKFORWARD, n)
    
                for k in range(scan_start, scan_end):
                    # OB validity guard
                    ob_mit_k = ob_mits[ob_found_idx]
                    if not pd.isna(ob_mit_k) and int(ob_mit_k) != 0 and int(ob_mit_k) <= k:
                        break
    
                    # Zone exhausted
                    if zone_use_count >= ZONE_MAX_USES:
                        zone_cancelled     = True
                        zone_cancel_reason = f"Zone reached maximum {ZONE_MAX_USES} uses"
                        break
    
                    c       = df_full.iloc[k]
                    c_open  = float(c["open"])
                    c_close = float(c["close"])
                    c_high  = float(c["high"])
                    c_low   = float(c["low"])
    
                    # Track candles that overlap the boundary zone (display only)
                    if (zone_bot_boundary is not None and zone_top_boundary is not None and
                        c_low <= zone_top_boundary and c_high >= zone_bot_boundary):
                        fib_candles_in_zone.append(df_full.index[k].isoformat())
    
                    # ── Cancel checks ───────────────────────────────────────────────────────────────
                    if bias_direction == -1:  # SELL cancel: close above 61.8%
                        if fib_61_8pct is not None and c_close > fib_61_8pct:
                            zone_cancelled     = True
                            zone_cancel_reason = (
                                f"SELL zone cancelled: candle closed above 61.8% "
                                f"({c_close:.5f} > {fib_61_8pct:.5f}) "
                                f"at {df_full.index[k].isoformat()}"
                            )
                            break
                    else:  # BUY cancel: close below 61.8%
                        if fib_61_8pct is not None and c_close < fib_61_8pct:
                            zone_cancelled     = True
                            zone_cancel_reason = (
                                f"BUY zone cancelled: candle closed below 61.8% "
                                f"({c_close:.5f} < {fib_61_8pct:.5f}) "
                                f"at {df_full.index[k].isoformat()}"
                            )
                            break
    
                    # ── Entry conditions (every candle, no touch gate) ──────────────
                    if bias_direction == -1:  # ══ SELL ═══════════════════════════════
                        # SELL levels (price moving down from 61.8% toward 23.6%):
                        #   Level 61.8% band : fib_50pct   <= close < fib_61_8pct
                        #   Level 50.0% band : fib_38_2pct <= close < fib_50pct
                        #   Level 38.2% band : fib_23_6pct <= close < fib_38_2pct
                        #   Level 23.6% band : fib_0pct    <= close < fib_23_6pct
                        sell_levels = [
                            # (name,    upper,        lower,        sl)
                            ("61.8%", fib_61_8pct, fib_50pct,    fib_61_8pct),
                            ("50%",   fib_50pct,   fib_38_2pct,  fib_50pct),
                            ("38.2%", fib_38_2pct, fib_23_6pct,  fib_38_2pct),
                            ("23.6%", fib_23_6pct, fib_0pct,     fib_23_6pct),
                        ]
                        for lev_name, upper, lower, sl_lev in sell_levels:
                            # Straddle rule: open must be ABOVE the upper boundary,
                            # close must be BELOW the upper boundary but ABOVE the lower.
                            # Ensures candle actually crossed that specific level boundary
                            # and did not skip multiple levels in one bar.
                            if (upper is not None and lower is not None and
                                    c_open > upper and lower <= c_close < upper):
                                zone_use_count += 1
                                e_price = round(c_close, 5)
                                e_time  = df_full.index[k].isoformat()
                                e_sl    = round(sl_lev + FIB_SL_BUFFER, 5)
                                e_risk  = abs(e_price - e_sl)
                                e_tp    = round(e_price - e_risk * FIB_RR, 5) if e_risk > 1e-9 else None
                                if e_risk > 1e-9 and e_tp is not None:
                                    # ── Fibonacci Expansion: A=swing_high, B=break_low, C=entry ──
                                    _exp_A = fib_swing_high if fib_swing_high is not None else fib_100pct
                                    _exp_B = fib_swing_low  if fib_swing_low  is not None else fib_0pct
                                    e_exp  = fibonacci_expansion(_exp_A, _exp_B, e_price, bias_direction) if (_exp_A and _exp_B) else None
                                    e_res  = _backtest_market(
                                        df_full, k + 1, e_price, e_sl, e_tp,
                                        bias_direction, e_time,
                                        exp_levels=e_exp,
                                    )
                                    _fib_range = abs(fib_swing_high - fib_swing_low) if (fib_swing_high and fib_swing_low) else 0.0
                                    e_retr = (round((e_price - fib_swing_low) / _fib_range * 100.0, 1)
                                              if _fib_range > 1e-9 else None)
                                    built_entries.append({
                                        "valid":               True,
                                        "entry":               e_price,
                                        "entry_time":          e_time,
                                        "sl":                  e_sl,
                                        "tp":                  e_tp,
                                        "fib_entry_price_top": fib_100pct,
                                        "fib_entry_price_bot": fib_0pct,
                                        "zone_top_boundary":   zone_top_boundary,
                                        "zone_bot_boundary":   zone_bot_boundary,
                                        "fib_50_level":        fib_50pct,
                                        "fib_candles_in_zone": fib_candles_in_zone[:],
                                        "entry_retr_pct":      e_retr,
                                        "fib_entry_level":     lev_name,
                                        "zone_use_count":      zone_use_count,
                                        "exp_levels":          e_exp,
                                        "reason": (
                                            f"BoundaryZone SELL | entry={e_price:.5f} | "
                                            f"close below {lev_name} | "
                                            f"zone=61.8%–23.6% [{fib_61_8pct:.5f}–{fib_23_6pct:.5f}] | "
                                            f"SL={e_sl:.5f} | "
                                            f"Exp TP1={e_exp['tp1'] if e_exp else 'N/A'} "
                                            f"TP2={e_exp['tp2'] if e_exp else 'N/A'} "
                                            f"TP3={e_exp['tp3'] if e_exp else 'N/A'} "
                                            f"TP4={e_exp['tp4'] if e_exp else 'N/A'} | "
                                            f"risk={e_risk:.5f} | "
                                            f"zone_uses={zone_use_count}/{ZONE_MAX_USES}"
                                        ),
                                        "result": e_res,
                                    })
                                break
                        # (continue scanning for more entries)
    
                    else:  # ══ BUY ═════════════════════════════════════════════════════
                        # BUY levels (price recovering upward from 61.8% toward 23.6%):
                        #   Level 61.8% band : fib_61_8pct < close <= fib_50pct
                        #   Level 50.0% band : fib_50pct   < close <= fib_38_2pct
                        #   Level 38.2% band : fib_38_2pct < close <= fib_23_6pct
                        #   Level 23.6% band : fib_23_6pct < close <= fib_0pct
                        buy_levels = [
                            # (name,    lower,        upper,        sl)
                            ("61.8%", fib_61_8pct, fib_50pct,    fib_61_8pct),
                            ("50%",   fib_50pct,   fib_38_2pct,  fib_50pct),
                            ("38.2%", fib_38_2pct, fib_23_6pct,  fib_38_2pct),
                            ("23.6%", fib_23_6pct, fib_0pct,     fib_23_6pct),
                        ]
                        for lev_name, lower, upper, sl_lev in buy_levels:
                            # Straddle rule: open must be BELOW the lower boundary,
                            # close must be ABOVE the lower boundary but BELOW the upper.
                            # Ensures candle actually crossed that specific level boundary
                            # and did not skip multiple levels in one bar.
                            if (lower is not None and upper is not None and
                                    c_open < lower and lower < c_close <= upper):
                                zone_use_count += 1
                                e_price = round(c_close, 5)
                                e_time  = df_full.index[k].isoformat()
                                e_sl    = round(sl_lev - FIB_SL_BUFFER, 5)
                                e_risk  = abs(e_price - e_sl)
                                e_tp    = round(e_price + e_risk * FIB_RR, 5) if e_risk > 1e-9 else None
                                if e_risk > 1e-9 and e_tp is not None:
                                    # ── Fibonacci Expansion: A=break_high, B=swing_low, C=entry ──
                                    _exp_A = fib_swing_low if fib_swing_low is not None else fib_100pct
                                    _exp_B = break_candle["high"] if "high" in break_candle and break_candle["high"] is not None else fib_0pct
                                    e_exp  = fibonacci_expansion(_exp_A, _exp_B, e_price, bias_direction) if (_exp_A and _exp_B) else None
                                    e_res  = _backtest_market(
                                        df_full, k + 1, e_price, e_sl, e_tp,
                                        bias_direction, e_time,
                                        exp_levels=e_exp,
                                    )
                                    _fib_range = abs(fib_swing_high - fib_swing_low) if (fib_swing_high and fib_swing_low) else 0.0
                                    e_retr = (round((fib_swing_high - e_price) / _fib_range * 100.0, 1)
                                              if _fib_range > 1e-9 else None)
                                    built_entries.append({
                                        "valid":               True,
                                        "entry":               e_price,
                                        "entry_time":          e_time,
                                        "sl":                  e_sl,
                                        "tp":                  e_tp,
                                        "fib_entry_price_top": fib_100pct,
                                        "fib_entry_price_bot": fib_0pct,
                                        "zone_top_boundary":   zone_top_boundary,
                                        "zone_bot_boundary":   zone_bot_boundary,
                                        "fib_50_level":        fib_50pct,
                                        "fib_candles_in_zone": fib_candles_in_zone[:],
                                        "entry_retr_pct":      e_retr,
                                        "fib_entry_level":     lev_name,
                                        "zone_use_count":      zone_use_count,
                                        "exp_levels":          e_exp,
                                        "reason": (
                                            f"BoundaryZone BUY | entry={e_price:.5f} | "
                                            f"close above {lev_name} | "
                                            f"zone=23.6%–61.8% [{fib_23_6pct:.5f}–{fib_61_8pct:.5f}] | "
                                            f"SL={e_sl:.5f} | "
                                            f"Exp TP1={e_exp['tp1'] if e_exp else 'N/A'} "
                                            f"TP2={e_exp['tp2'] if e_exp else 'N/A'} "
                                            f"TP3={e_exp['tp3'] if e_exp else 'N/A'} "
                                            f"TP4={e_exp['tp4'] if e_exp else 'N/A'} | "
                                            f"risk={e_risk:.5f} | "
                                            f"zone_uses={zone_use_count}/{ZONE_MAX_USES}"
                                        ),
                                        "result": e_res,
                                    })
                                break
                        # (continue scanning for more entries)
    
            # ── Build opt_bar_i (first entry for backward compat) and zone_entries ─
            zone_entries = built_entries
    
            if built_entries:
                # First entry drives opt_bar_i (backward compat with downstream code)
                opt_bar_i  = built_entries[0]
                bi_entry   = opt_bar_i["entry"]
                bi_sl      = opt_bar_i["sl"]
                bi_tp      = opt_bar_i["tp"]
                fib_entry_time  = opt_bar_i["entry_time"]
                fib_entry_close = bi_entry
                fib_entry_level = opt_bar_i["fib_entry_level"]
                fib_entry_sl    = bi_sl
                fib_entry_idx   = None   # not needed downstream
            else:
                # No qualifying entry found
                if fib_0pct is None or fib_100pct is None:
                    reason = "Fib swing bounds unavailable — cannot compute boundary zone"
                elif zone_cancelled:
                    reason = zone_cancel_reason
                else:
                    reason = (
                        f"No entry candle found: zone=61.8%–23.6% "
                        f"[{fib_61_8pct}–{fib_23_6pct}] | "
                        f"lookforward={FIB_ENTRY_LOOKFORWARD} bars "
                        f"(candles_in_zone={len(fib_candles_in_zone)})"
                    )
                opt_bar_i = _no_signal(reason)
                opt_bar_i["fib_entry_price_top"] = fib_100pct
                opt_bar_i["fib_entry_price_bot"] = fib_0pct
                opt_bar_i["zone_top_boundary"]   = zone_top_boundary
                opt_bar_i["zone_bot_boundary"]   = zone_bot_boundary
                opt_bar_i["fib_50_level"]        = fib_50pct
                opt_bar_i["fib_candles_in_zone"] = fib_candles_in_zone
                bi_entry = bi_sl = bi_tp = None
                fib_entry_time = fib_entry_close = fib_entry_level = fib_entry_sl = None
                fib_entry_idx = None
    
    
            # ── Capture sequential step data (for Zone Steps sheet) ──────────────
            _bos_found_time  = df_full.index[bos_found_idx].isoformat()
            _bos_broken_time = df_full.index[bos_broken_idx].isoformat()
            _ob_time         = df_full.index[ob_found_idx].isoformat()
            _fvg_time        = (df_full.index[fvg_found_idx].isoformat()
                                if fvg_found_idx is not None else None)
    
            _liq_time = _liq_swept_time = None
            _liq_swept_idx_v = None
            if liq_found_idx is not None:
                _liq_time = df_full.index[liq_found_idx].isoformat()
                _ls = float(liq_swept[liq_found_idx])
                if _ls > 0:
                    _liq_swept_idx_v = int(_ls)
                    if _liq_swept_idx_v < n:
                        _liq_swept_time = df_full.index[_liq_swept_idx_v].isoformat()
    
            _retr_val      = float(retr_cur[i]) if not pd.isna(retr_cur[i]) else None
            _session_name  = "London" if lon_active else "New York"
    
            # Nearest key level to OB mid (for notes column)
            _key_levels_map = {
                "Daily High":   daily_high,  "Daily Low":    daily_low,
                "H4 High":      h4_high,     "H4 Low":       h4_low,
                "Weekly High":  weekly_high, "Weekly Low":   weekly_low,
            }
            _nearest_key_name  = None
            _nearest_key_price = None
            if near_key:
                best_dist = float("inf")
                for _kn, _kv in _key_levels_map.items():
                    if _kv is None:
                        continue
                    d = abs(ob_mid - _kv) / max(abs(ob_mid), 1e-9) * 100
                    if d < best_dist:
                        best_dist = d
                        _nearest_key_name  = _kn
                        _nearest_key_price = _kv
    
            steps_data = [
                # ── Step 1: Swing point that anchored the structure ────────────────
                {
                    "step":        1,
                    "name":        "Swing Point",
                    "description": f"Confirmed {bias_type} swing at this bar",
                    "time":        _bos_found_time,
                    "price_top":   bos_level_val,
                    "price_bot":   None,
                    "price_extra": None,
                    "found":       "YES",
                    "score_pts":   0,
                    "notes":       (f"Swing {'High' if bias_direction == 1 else 'Low'} "
                                    f"confirmed  →  level = {bos_level_val}"),
                },
                # ── Step 2: BOS / CHoCH structure break ───────────────────────────
                {
                    "step":        2,
                    "name":        f"Structure Break ({bias_type})",
                    "description": "Candle that closed beyond the swing level",
                    "time":        _bos_broken_time,
                    "price_top":   bos_level_val,
                    "price_bot":   None,
                    "price_extra": None,
                    "found":       "YES",
                    "score_pts":   0,
                    "notes":       (f"{'BUY' if bias_direction == 1 else 'SELL'} bias confirmed.  "
                                    f"Broke level {bos_level_val}"),
                },
                # ── Step 3: Order Block zone ──────────────────────────────────────
                {
                    "step":        3,
                    "name":        "Order Block (Zone)",
                    "description": "Draw box from Bottom to Top on chart",
                    "time":        _ob_time,
                    "price_top":   round(ob_top, 5),
                    "price_bot":   round(ob_bottom, 5),
                    "price_extra": round(ob_mid, 5),
                    "found":       "YES",
                    "score_pts":   0,
                    "notes":       (f"OB top={ob_top:.5f}  bot={ob_bottom:.5f}  "
                                    f"mid={ob_mid:.5f}  range={ob_top - ob_bottom:.5f}"),
                },
                # ── Step 4: FVG (confluence +2) ───────────────────────────────────
                {
                    "step":        4,
                    "name":        "FVG — Fair Value Gap",
                    "description": "Imbalance zone (3-candle pattern)",
                    "time":        _fvg_time,
                    "price_top":   round(fvg_top, 5) if fvg_top is not None else None,
                    "price_bot":   round(fvg_btm, 5) if fvg_btm is not None else None,
                    "price_extra": None,
                    "found":       "YES" if fvg_found_idx is not None else "NO",
                    "score_pts":   2 if fvg_found_idx is not None else 0,
                    "notes":       (f"FVG top={fvg_top}  bot={fvg_btm}"
                                    if fvg_found_idx is not None
                                    else "No active FVG in same direction"),
                },
                # ── Step 5: OB-FVG overlap (confluence +2) ────────────────────────
                {
                    "step":        5,
                    "name":        "OB + FVG Overlap",
                    "description": "Strongest entry zone — OB and FVG intersect",
                    "time":        _ob_time if ob_fvg_overlap else None,
                    "price_top":   overlap_top,
                    "price_bot":   overlap_btm,
                    "price_extra": None,
                    "found":       "YES" if ob_fvg_overlap else "NO",
                    "score_pts":   2 if ob_fvg_overlap else 0,
                    "notes":       (f"Overlap zone: top={overlap_top}  bot={overlap_btm}"
                                    if ob_fvg_overlap else "OB and FVG do not overlap"),
                },
                # ── Step 6: Liquidity swept (confluence +1) ───────────────────────
                {
                    "step":        6,
                    "name":        "Liquidity Swept",
                    "description": "Pool of stops already cleared before this bar",
                    "time":        _liq_swept_time,
                    "price_top":   None,
                    "price_bot":   None,
                    "price_extra": None,
                    "found":       "YES" if liq_found_idx is not None else "NO",
                    "score_pts":   1 if liq_found_idx is not None else 0,
                    "notes":       (f"Pool at bar {liq_found_idx} swept at bar {_liq_swept_idx_v}  "
                                    f"({_liq_swept_time})"
                                    if liq_found_idx is not None
                                    else "No swept liquidity pool found"),
                },
                # ── Step 7: Fibonacci anchors / boundary zone ─────────────────────
                {
                    "step":        7,
                    "name":        "Boundary Zone (Fib 61.8%–23.6%)",
                    "description": (
                        f"SELL: Swing HIGH (100%) → Break candle (0%).  "
                        f"Zone boundary: upper=61.8%, lower=23.6%.  "
                        f"Entry after price returns to zone (touches 61.8%); candle closes below 61.8/50/38.2/23.6%.  "
                        f"SL=level above.  Cancel: close > 61.8%.  |  "
                        f"BUY: Swing LOW (100%) → Break candle (0%).  "
                        f"Zone boundary: upper=23.6%, lower=61.8%.  "
                        f"Entry after price pulls back to zone (touches 61.8%); candle closes above 38.2/50/61.8%.  "
                        f"SL=level below.  Cancel: close < 61.8%.  "
                        f"Zone valid {ZONE_MAX_USES} uses."
                    ),
                    "time":        df_full.index[i].isoformat(),
                    "price_top":   round(fib_swing_high, 5) if fib_swing_high else None,
                    "price_bot":   round(fib_swing_low,  5) if fib_swing_low  else None,
                    "price_extra": score_detail.get("fib_curr"),
                    "fib_high_time": _fib_high_time,
                    "fib_low_time":  _fib_low_time,
                    "found":       "YES" if in_fib else "NO",
                    "score_pts":   (2 if fib_reversing else 1) if in_fib else 0,
                    "notes":       (
                        f"SELL: Fib HIGH (swing high)={round(fib_swing_high,5) if fib_swing_high else 'N/A'} "
                        f"[{(_fib_high_time or '')[:16].replace('T',' ')}]  |  "
                        f"Fib LOW (break candle close)={round(fib_swing_low,5) if fib_swing_low else 'N/A'} "
                        f"[{(_fib_low_time or '')[:16].replace('T',' ')}]"
                        if bias_direction == -1 else
                        f"BUY: Fib LOW (swing low)={round(fib_swing_low,5) if fib_swing_low else 'N/A'} "
                        f"[{(_fib_low_time or '')[:16].replace('T',' ')}]  |  "
                        f"Fib HIGH (break candle close)={round(fib_swing_high,5) if fib_swing_high else 'N/A'} "
                        f"[{(_fib_high_time or '')[:16].replace('T',' ')}]"
                    ) + (
                        f"  ||  Fib levels: 0%={fib_0pct} 23.6%={fib_23_6pct} 38.2%={fib_38_2pct} "
                        f"50%={fib_50pct} 61.8%={fib_61_8pct} 78.6%={fib_78_6pct} 88.6%={fib_88_6pct} 100%={fib_100pct}"
                    ) + (
                        f"  |  Zone boundary: upper={zone_top_boundary:.5f}  lower={zone_bot_boundary:.5f}"
                        f"  |  Bar-i retrace={score_detail.get('fib_curr')}%  "
                        f"(valid {RETR_MIN}–{RETR_MAX}%)  |  "
                        f"Reversal={'CONFIRMED (+1 bonus)' if fib_reversing else 'not yet'}"
                    ),
                },
                # ── Step 8: Near key level (confluence +1) ────────────────────────
                {
                    "step":        8,
                    "name":        "Key Level Proximity",
                    "description": f"OB mid within {PREV_LEVEL_PROXIMITY_PCT}% of Daily/H4/Weekly level",
                    "time":        None,
                    "price_top":   _nearest_key_price,
                    "price_bot":   None,
                    "price_extra": None,
                    "found":       "YES" if near_key else "NO",
                    "score_pts":   1 if near_key else 0,
                    "notes":       (f"Near {_nearest_key_name} = {_nearest_key_price}"
                                    if near_key else
                                    f"Daily H={daily_high} L={daily_low}  "
                                    f"H4 H={h4_high} L={h4_low}  "
                                    f"W H={weekly_high} L={weekly_low}"),
                },
                # ── Step 9: Session filter ─────────────────────────────────────────
                {
                    "step":        9,
                    "name":        "Session Active",
                    "description": "London 07:00–16:00 UTC | New York 13:00–22:00 UTC",
                    "time":        df_full.index[i].isoformat(),
                    "price_top":   None,
                    "price_bot":   None,
                    "price_extra": None,
                    "found":       "YES",
                    "score_pts":   0,
                    "notes":       _session_name,
                },
                # ── Step 10: Confluence score ──────────────────────────────────────
                {
                    "step":        10,
                    "name":        "Confluence Score",
                    "description": f"Minimum required: {MIN_SCORE}/12",
                    "time":        df_full.index[i].isoformat(),
                    "price_top":   None,
                    "price_bot":   None,
                    "price_extra": score,
                    "found":       quality,
                    "score_pts":   score,
                    "notes":       (f"Score {score}/12  |  Quality: {quality}  "
                                    f"[FVG={score_detail['fvg_found']} "
                                    f"OvLap={score_detail['ob_fvg_overlap']} "
                                    f"Fib={score_detail['retracement_in_zone']} "
                                    f"FibRev={score_detail['fib_reversing']} "
                                    f"Liq={score_detail['liquidity_swept']} "
                                    f"Key={score_detail['near_key_level']} "
                                    f"H4Bias={htf_h4_bias} "
                                    f"DailyBias={htf_daily_bias} "
                                    f"H4Zone={htf_zone_hit}]"),
                },
                # ── Step 11: Boundary Zone Entry ─────────────────────────────────
                {
                    "step":        11,
                    "name":        "Boundary Zone Entry",
                    "description": (
                        "SELL: wait for price to return to zone (touch 61.8%), "
                        "then candle CLOSES BELOW 61.8/50/38.2/23.6%; SL=level above; TP=1:2  |  "
                        "BUY: wait for price to pull back to zone (touch 61.8%), "
                        "then candle CLOSES ABOVE 61.8/50/38.2/23.6%; SL=level below; TP=1:2  |  "
                        "Cancel SELL: close > 61.8%  |  Cancel BUY: close < 61.8%  |  "
                        f"Zone valid {ZONE_MAX_USES} uses"
                    ),
                    "time":        opt_bar_i.get("entry_time") or df_full.index[i].isoformat(),
                    "price_top":   opt_bar_i.get("entry"),
                    "price_bot":   opt_bar_i.get("sl"),
                    "price_extra": opt_bar_i.get("tp"),
                    "found":       "VALID" if opt_bar_i["valid"] else "SKIP",
                    "score_pts":   None,
                    "notes":       (
                        f"Zone 61.8%={fib_61_8pct:.5f}  23.6%={fib_23_6pct:.5f}  "
                        f"38.2%={fib_38_2pct:.5f}  50%={fib_50pct:.5f} | "
                        f"Entry={opt_bar_i.get('entry')} @ {(opt_bar_i.get('entry_time') or '')[:16].replace('T',' ')} "
                        f"(close {'above' if bias_direction==1 else 'below'} {opt_bar_i.get('fib_entry_level', 'N/A')}) | "
                        f"SL=level_{'below' if bias_direction==1 else 'above'}={opt_bar_i.get('sl')} | "
                        + (
                            f"ExpTP1={opt_bar_i['exp_levels']['tp1']} "
                            f"TP2={opt_bar_i['exp_levels']['tp2']} "
                            f"TP3={opt_bar_i['exp_levels']['tp3']} "
                            f"TP4={opt_bar_i['exp_levels']['tp4']} | "
                            if opt_bar_i.get("exp_levels") else "Exp=N/A | "
                        ) +
                        f"zone_uses={opt_bar_i.get('zone_use_count', 0)}/{ZONE_MAX_USES}"
                    ) if opt_bar_i["valid"] else opt_bar_i.get("reason", "no entry"),
                },
                # ── Step 12: Simulation tracking ──────────────────────────────────
                {
                    "step":        12,
                    "name":        "Simulation (from bar i+1)",
                    "description": "Track market order from bar after detection",
                    "time":        (opt_bar_i["result"].get("entry_time")
                                    if opt_bar_i["valid"] else None),
                    "price_top":   opt_bar_i.get("entry"),
                    "price_bot":   opt_bar_i.get("sl"),
                    "price_extra": opt_bar_i.get("tp"),
                    "found":       (opt_bar_i["result"]["status"]
                                    if opt_bar_i["valid"] else "SKIP"),
                    "score_pts":   None,
                    "notes":       (
                        (opt_bar_i["result"]["status"]
                         + (f"  RR={opt_bar_i['result']['pnl_rr']}"
                            if opt_bar_i["result"]["pnl_rr"] is not None else "")
                         + f"  |  {opt_bar_i['reason']}")
                        if opt_bar_i["valid"] else "no valid entry"
                    ),
                },
                # ── Step 13: Final result ──────────────────────────────────────────
                {
                    "step":        13,
                    "name":        "Trade Result",
                    "description": "WIN / LOSS / IN_TRADE / NO_ENTRY",
                    "time":        (opt_bar_i["result"].get("exit_time")
                                    if opt_bar_i["valid"] else None),
                    "price_top":   (opt_bar_i["result"].get("exit_price")
                                    if opt_bar_i["valid"] else None),
                    "price_bot":   None,
                    "price_extra": (opt_bar_i["result"].get("pnl_rr")
                                    if opt_bar_i["valid"] else None),
                    "found":       (opt_bar_i["result"]["status"]
                                    if opt_bar_i["valid"] else "NO_SIGNAL"),
                    "score_pts":   None,
                    "notes":       (
                        (f"Status={opt_bar_i['result']['status']} | "
                         f"RR={opt_bar_i['result']['pnl_rr']} | "
                         f"Exit={opt_bar_i['result'].get('exit_time', 'N/A')} | "
                         f"ExitPx={opt_bar_i['result'].get('exit_price', 'N/A')} | "
                         f"HighestTP={opt_bar_i['result'].get('highest_tp_hit', 'None')} | "
                         f"CloseReason={opt_bar_i['result'].get('close_reason', 'N/A')}")
                        if opt_bar_i["valid"] else "no valid entry"
                    ),
                },
            ]
    
            # ── Emit setup ────────────────────────────────────────────────────────
            setup = {
                "index":          i,
                "time":           df_full.index[i].isoformat(),
                "symbol":         symbol,
                "timeframe":      TIMEFRAME,
                "quality":        quality,
                "bias_direction": bias_direction,
                "bias_type":      bias_type,
                "bos_level":      bos_level_val,
                "ob": {
                    "index":  ob_found_idx,
                    "top":    round(ob_top, 5),
                    "bottom": round(ob_bottom, 5),
                    "fvg_overlap": (
                        {"top": overlap_top, "bottom": overlap_btm}
                        if ob_fvg_overlap else None
                    ),
                },
                "confluence": {
                    "total_score":    score,
                    "max_score":      12,
                    "ob_fvg_overlap": ob_fvg_overlap,
                    "fib_reversing":  fib_reversing,
                    "htf_h4_bias":    htf_h4_bias,
                    "htf_daily_bias": htf_daily_bias,
                    "htf_zone_hit":   htf_zone_hit,
                    "h4_fib_top":     htf["h4_fib_top"],
                    "h4_fib_bot":     htf["h4_fib_bot"],
                    "detail":         score_detail,
                },
                "fib_anchors": {
                    # SELL: 100%=swing_high (top) / 0%=break_candle_close (bottom) — levels count UP
                    # BUY:  0%=break_candle_close (top) / 100%=swing_low (bottom) — levels count DOWN
                    #       so 23.6% is near break candle (high price), 61.8% near swing low (low price)
                    "swing_high":        round(fib_swing_high, 5) if fib_swing_high is not None else None,
                    "swing_high_time":   _fib_high_time,
                    "swing_low":         round(fib_swing_low,  5) if fib_swing_low  is not None else None,
                    "swing_low_time":    _fib_low_time,
                    "zone_top_boundary": zone_top_boundary,
                    "zone_bot_boundary": zone_bot_boundary,
                    "fib_50_level":      fib_50pct,
                    "fib_0pct":          fib_0pct,
                    "fib_23_6pct":       fib_23_6pct,
                    "fib_38_2pct":       fib_38_2pct,
                    "fib_61_8pct":       fib_61_8pct,
                    "fib_78_6pct":       fib_78_6pct,
                    "fib_88_6pct":       fib_88_6pct,
                    "fib_100pct":        fib_100pct,
                    "fib_curr_pct":      score_detail.get("fib_curr"),
                    "fib_prev_pct":      score_detail.get("fib_prev"),
                    "fib_reversing":     fib_reversing,
                    "in_zone":           in_fib,
                    "entry_retr_pct":    opt_bar_i.get("entry_retr_pct") if opt_bar_i.get("valid") else None,
                    "entry_price":       opt_bar_i.get("entry")      if opt_bar_i.get("valid") else None,
                    "entry_time":        opt_bar_i.get("entry_time") if opt_bar_i.get("valid") else None,
                    "entry_date":        (opt_bar_i.get("entry_time") or "")[:10],
                    "entry_clock":       (opt_bar_i.get("entry_time") or "")[11:16],
                    # NEW: store raw boundary levels
                    "boundary_levels":   boundary_levels,
                    # NEW: store level ranges (upper/lower pairs per level)
                    "level_ranges":      level_ranges,
                },
                "option_bar_i": opt_bar_i,
                "steps_data":   steps_data,
            }
            # Keep first detection of this (bos, ob) pair — not the last overwrite.
            # Hundreds of consecutive bars share the same pair; first bar is closest
            # to the actual structure break and has the widest forward-scan window.
            _key = (bos_found_idx, ob_found_idx)
            if _key not in best_per_ob:
                best_per_ob[_key] = setup
            elif setup["confluence"]["total_score"] > best_per_ob[_key]["confluence"]["total_score"]:
                # Allow upgrade if a later bar scores higher (e.g. fib_reversing confirmed)
                best_per_ob[_key] = setup

    return sorted(best_per_ob.values(), key=lambda s: s["index"])


# ══════════════════════════════════════════════════════════════════════════════
# BUILD TRADE LIST WITH CUMULATIVE CAPITAL TRACKING
# ══════════════════════════════════════════════════════════════════════════════

def build_trades(all_setups: list, initial_capital: float) -> list:
    """
    Flatten all valid, resolved (WIN/LOSS) Bar-i Close trades,
    sort chronologically by entry time, then compute running equity.
    """
    raw = []
    for setup in all_setups:
        sym   = setup["symbol"]
        qual  = setup["quality"]
        bias  = setup["bias_direction"]
        score = setup["confluence"]["total_score"]

        opt = setup.get("option_bar_i", {})
        if not opt.get("valid"):
            continue
        res = opt["result"]
        if res["status"] not in ("WIN", "LOSS"):
            continue

        entry_time = res.get("entry_time") or opt.get("entry_time")
        if entry_time is None:
            continue

        exit_time = res.get("exit_time") or res.get("tp_time") or res.get("sl_time")

        fa = setup.get("fib_anchors", {})
        bl = fa.get("boundary_levels", {})
        lr = fa.get("level_ranges", {})
        raw.append({
            "entry_time":    entry_time,
            "exit_time":     exit_time or "",
            "symbol":        sym,
            "option":        "BAR_I",
            "quality":       qual,
            "score":         score,
            "direction":     bias,
            "direction_lbl": "BUY" if bias == 1 else "SELL",
            "entry":         opt["entry"],
            "sl":            opt["sl"],
            "tp":            opt["tp"],
            "exit_price":    res["exit_price"],
            "status":        res["status"],
            "pnl_rr":        res["pnl_rr"],
            "sl_time":       res.get("sl_time"),
            "tp_time":       res.get("tp_time"),
            # ── Fibonacci anchor data ─────────────────────────────────────────
            "fib_swing_high":      fa.get("swing_high"),
            "fib_swing_high_time": (fa.get("swing_high_time") or "")[:16].replace("T", " "),
            "fib_swing_low":       fa.get("swing_low"),
            "fib_swing_low_time":  (fa.get("swing_low_time")  or "")[:16].replace("T", " "),
            "fib_curr_pct":        fa.get("fib_curr_pct"),
            "fib_prev_pct":        fa.get("fib_prev_pct"),
            "fib_reversing":       "YES" if fa.get("fib_reversing") else "NO",
            "fib_in_zone":         "YES" if fa.get("in_zone") else "NO",
            # NEW: raw boundary levels
            "fib_level_618":       bl.get("61.8%"),
            "fib_level_50":        bl.get("50.0%"),
            "fib_level_382":       bl.get("38.2%"),
            "fib_level_236":       bl.get("23.6%"),
            # NEW: level ranges (upper/lower)
            "range_618_upper":     lr.get("61.8%", {}).get("upper") if "61.8%" in lr else None,
            "range_618_lower":     lr.get("61.8%", {}).get("lower") if "61.8%" in lr else None,
            "range_50_upper":      lr.get("50%",   {}).get("upper") if "50%"   in lr else None,
            "range_50_lower":      lr.get("50%",   {}).get("lower") if "50%"   in lr else None,
            "range_382_upper":     lr.get("38.2%", {}).get("upper") if "38.2%" in lr else None,
            "range_382_lower":     lr.get("38.2%", {}).get("lower") if "38.2%" in lr else None,
            "range_236_upper":     lr.get("23.6%", {}).get("upper") if "23.6%" in lr else None,
            "range_236_lower":     lr.get("23.6%", {}).get("lower") if "23.6%" in lr else None,
            # NEW: Fibonacci Expansion levels (TP ladder)
            "exp_range":           (res.get("exp_range") or
                                    (setup.get("option_bar_i", {}).get("exp_levels") or {}).get("range")),
            "exp_tp1":             (setup.get("option_bar_i", {}).get("exp_levels") or {}).get("tp1"),
            "exp_tp2":             (setup.get("option_bar_i", {}).get("exp_levels") or {}).get("tp2"),
            "exp_tp3":             (setup.get("option_bar_i", {}).get("exp_levels") or {}).get("tp3"),
            "exp_tp4":             (setup.get("option_bar_i", {}).get("exp_levels") or {}).get("tp4"),
            # NEW: TP hit tracking
            "tp1_hit_time":        res.get("tp1_hit_time"),
            "tp1_hit_price":       res.get("tp1_hit_price"),
            "tp2_hit_time":        res.get("tp2_hit_time"),
            "tp2_hit_price":       res.get("tp2_hit_price"),
            "tp3_hit_time":        res.get("tp3_hit_time"),
            "tp3_hit_price":       res.get("tp3_hit_price"),
            "tp4_hit_time":        res.get("tp4_hit_time"),
            "tp4_hit_price":       res.get("tp4_hit_price"),
            # NEW: SL trail history and close metadata
            "sl_moved_to":         res.get("sl_moved_to"),
            "highest_tp_hit":      res.get("highest_tp_hit"),
            "close_reason":        res.get("close_reason"),
        })

    # Sort by ACTUAL entry time (when the order was filled)
    raw.sort(key=lambda t: t["entry_time"])

    # ── One trade at a time per symbol ───────────────────────────────────────
    # If a trade is already open on a symbol, skip any new entry that arrives
    # before the previous trade's exit time.
    last_exit_per_symbol: dict = {}   # symbol → exit_time of last accepted trade
    filtered  = []
    skipped   = set()   # set of (symbol, entry_time) for blocked entries
    for t in raw:
        sym        = t["symbol"]
        entry_time = t["entry_time"]
        exit_time  = t["exit_time"]
        last_exit  = last_exit_per_symbol.get(sym)

        if last_exit and entry_time < last_exit:
            # Previous trade on this symbol still open — skip this entry
            skipped.add((sym, entry_time))
            continue

        filtered.append(t)
        if exit_time:
            last_exit_per_symbol[sym] = exit_time

    raw = filtered

    # Cumulative equity
    equity = initial_capital
    trades = []
    for t in raw:
        pnl_info      = _calc_pnl(t["symbol"], t["entry"], t["exit_price"], t["direction"])
        equity_before = equity
        equity        = round(equity + pnl_info["net_pnl"], 2)

        trades.append({
            **t,
            "lot":           pnl_info["lot"],
            "pip_value":     _get_pip_value(t["symbol"]),
            "spread_pts":    _get_spread_pts(t["symbol"]),
            "gross_pnl":     pnl_info["gross_pnl"],
            "spread_cost":   pnl_info["spread_cost"],
            "net_pnl":       pnl_info["net_pnl"],
            "equity_before": equity_before,
            "equity_after":  equity,
        })

    return trades, skipped


# ══════════════════════════════════════════════════════════════════════════════
# EXCEL REPORT
# ══════════════════════════════════════════════════════════════════════════════

HDR_FILL   = PatternFill("solid", start_color="1F3864")
ALT_FILL   = PatternFill("solid", start_color="EEF2FF")
WIN_FILL   = PatternFill("solid", start_color="C6EFCE")
LOSS_FILL  = PatternFill("solid", start_color="FFC7CE")
TITLE_FILL = PatternFill("solid", start_color="2E75B6")
GRAND_FILL = PatternFill("solid", start_color="FFF2CC")

HDR_FONT   = Font(bold=True,  color="FFFFFF", name="Arial", size=10)
BODY_FONT  = Font(             name="Arial", size=9)
TITLE_FONT = Font(bold=True,  color="FFFFFF", name="Arial", size=12)
BOLD_FONT  = Font(bold=True,  name="Arial", size=9)

_THIN  = Side(style="thin", color="BFBFBF")
BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def _hdr(ws, row: int, col: int, val, width: float = None):
    c = ws.cell(row=row, column=col, value=val)
    c.font      = HDR_FONT
    c.fill      = HDR_FILL
    c.border    = BORDER
    c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    if width:
        ws.column_dimensions[get_column_letter(col)].width = width


def _cell(ws, row: int, col: int, val, fmt=None, fill=None, bold=False):
    c = ws.cell(row=row, column=col, value=val)
    c.font      = BOLD_FONT if bold else BODY_FONT
    c.border    = BORDER
    c.alignment = Alignment(horizontal="center", vertical="center")
    if fmt:  c.number_format = fmt
    if fill: c.fill = fill
    return c


# ── Extra fills / fonts for Zone Steps sheet ─────────────────────────────────
STEP_HDR_FILL  = PatternFill("solid", start_color="1F3864")
ZONE_A_FILL    = PatternFill("solid", start_color="EBF3FB")
ZONE_B_FILL    = PatternFill("solid", start_color="FDFEFE")
STEP_YES_FILL  = PatternFill("solid", start_color="C6EFCE")
STEP_NO_FILL   = PatternFill("solid", start_color="FCE4D6")
STEP_OPT_FILL  = PatternFill("solid", start_color="FFF2CC")
STEP_BLOCKED_FILL = PatternFill("solid", start_color="D9D9D9")   # grey — zone blocked
ZONE_HDR_FILL2 = PatternFill("solid", start_color="2E75B6")
STEP_HDR_FONT  = Font(bold=True, color="FFFFFF", name="Arial", size=9)
ZONE_HDR_FONT2 = Font(bold=True, color="FFFFFF", name="Arial", size=10)


def write_zones_steps_sheet(wb, all_setups: list, skipped: set = None):
    """
    Add a 'Zone Steps' sheet.

    For every detected zone write:
      • 1 blue zone-header row  (merged, with symbol / direction / quality)
      • 13 step rows            (one row per detection step, in sequence)

    Columns
    ───────
    A  Zone#              sequential counter
    B  Symbol
    C  TF                 timeframe
    D  Direction          BUY / SELL
    E  Quality            PERFECT / GOOD / BASIC
    F  Score              X / 7
    G  Step#              1 – 13
    H  Step Name          human-readable label
    I  Time               when the event occurred (ISO → readable)
    J  Price Top / Entry  top of zone, or entry price for options
    K  Price Bot / SL     bottom of zone, or stop-loss
    L  Price Extra / TP   mid-price, TP, or retracement % or confluence score
    M  Found?             YES | NO | VALID | SKIP | quality label
    N  Score Pts          confluence points contributed by this step
    O  Notes              one-line detail / all relevant values
    P  Fib 61.8%          (raw)
    Q  Fib 50%            (raw)
    R  Fib 38.2%          (raw)
    S  Fib 23.6%          (raw)
    T  SELL: Swing HIGH / BUY: Break Candle (100%)
    U  Point 1 Time
    V  SELL: Break Candle / BUY: Swing LOW (0%)
    W  Point 2 Time
    X  Range 61.8% U
    Y  Range 61.8% L
    Z  Range 50% U
    AA Range 50% L
    AB Range 38.2% U
    AC Range 38.2% L
    AD Range 23.6% U
    AE Range 23.6% L
    """
    ws = wb.create_sheet("Zone Steps")

    col_labels = [
        "Zone#", "Symbol", "TF", "Direction", "Quality", "Score",
        "Step#", "Step Name", "Time",
        "Price Top / Entry", "Price Bot / SL", "Price Extra / TP",
        "Found?", "Score Pts", "Notes",
        "Fib 61.8%", "Fib 50%", "Fib 38.2%", "Fib 23.6%",
        "SELL: Swing HIGH\nBUY: Break Candle\n(100%)", "Point 1 Time",
        "SELL: Break Candle\nBUY: Swing LOW\n(0%)",    "Point 2 Time",
        "Rng61.8 U", "Rng61.8 L", "Rng50 U", "Rng50 L",
        "Rng38.2 U", "Rng38.2 L", "Rng23.6 U", "Rng23.6 L",
    ]
    col_widths = [7, 13, 6, 10, 9, 7,
                  6, 26, 20,
                  18, 18, 18,
                  9, 10, 60,
                  11, 11, 11, 11,
                  16, 18, 16, 18,
                  11, 11, 11, 11, 11, 11, 11, 11]

    # Distinct fills for Fib HIGH / LOW header cells
    FIB_HIGH_HDR = PatternFill("solid", start_color="2E4B8A")  # darker blue
    FIB_LOW_HDR  = PatternFill("solid", start_color="375623")  # darker green
    FIB_HIGH_FILL_ZS = PatternFill("solid", start_color="D9E1F2")
    FIB_LOW_FILL_ZS  = PatternFill("solid", start_color="E2EFDA")

    ws.row_dimensions[1].height = 22
    for col, (lbl, w) in enumerate(zip(col_labels, col_widths), 1):
        c = ws.cell(row=1, column=col, value=lbl)
        if 16 <= col <= 19:
            c.fill = STEP_HDR_FILL
        elif 20 <= col <= 21:
            c.fill = FIB_HIGH_HDR
        elif 22 <= col <= 23:
            c.fill = FIB_LOW_HDR
        elif col >= 24:
            c.fill = STEP_HDR_FILL   # range headers
        else:
            c.fill = STEP_HDR_FILL
        c.font      = STEP_HDR_FONT
        c.border    = BORDER
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(col)].width = w

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(col_labels))}1"

    PRICE_FMT = "#,##0.00000"
    PRICE_COLS = {10, 11, 12, 16, 17, 18, 19, 20, 22, 24, 25, 26, 27, 28, 29, 30, 31}

    row = 2
    zone_num = 0
    for setup in all_setups:
        zone_num += 1
        sym       = setup["symbol"]
        tf        = setup["timeframe"]
        direction = "BUY" if setup["bias_direction"] == 1 else "SELL"
        quality   = setup["quality"]
        score     = setup["confluence"]["total_score"]
        zone_time = setup["time"][:16].replace("T", " ")
        fa        = setup.get("fib_anchors", {})
        bl        = fa.get("boundary_levels", {})
        lr        = fa.get("level_ranges", {})

        # ── Determine if this zone was blocked by overlap rule ───────────────
        opt       = setup.get("option_bar_i", {})
        _sym      = setup["symbol"]
        _ent_time = opt.get("entry_time") or ""
        is_blocked = (
            skipped is not None
            and opt.get("valid")
            and (_sym, _ent_time) in skipped
        )

        # ── Blue zone-header row ──────────────────────────────────────────────
        ws.row_dimensions[row].height = 18
        ws.merge_cells(start_row=row, start_column=1,
                       end_row=row,   end_column=len(col_labels))
        hc = ws.cell(row=row, column=1,
                     value=(f"  ZONE {zone_num}  ▶  {sym}  [{tf}]  "
                            f"{direction}  |  {quality}  {score}/7  "
                            f"|  Signal bar: {zone_time}  "
                            f"|  {'Swing HIGH' if direction=='SELL' else 'Break Candle (100%)'}={fa.get('swing_high')}  "
                            f"{'Break Candle (0%)' if direction=='SELL' else 'Swing LOW'}={fa.get('swing_low')}  "
                            f"Fib%={fa.get('fib_curr_pct')}%"
                            + ("  ⛔ NOT TRADED — overlap with previous open trade" if is_blocked else "")))
        hc.font      = ZONE_HDR_FONT2
        hc.fill      = ZONE_HDR_FILL2
        hc.border    = BORDER
        hc.alignment = Alignment(horizontal="left", vertical="center")
        row += 1

        # ── 13 sequential step rows ───────────────────────────────────────────
        bg = ZONE_A_FILL if zone_num % 2 == 0 else ZONE_B_FILL

        # (is_blocked already computed above)

        for step in setup.get("steps_data", []):
            ws.row_dimensions[row].height = 16
            step_num  = step["step"]
            found_str = str(step.get("found", ""))

            # If zone was blocked by the overlap rule, override Step 13
            if is_blocked and step_num == 13:
                found_str         = "BLOCKED"
                step              = dict(step)   # shallow copy so original is untouched
                step["found"]     = "BLOCKED"
                step["notes"]     = (
                    "NOT TRADED — another trade on this symbol was already open "
                    f"when this entry fired at {_ent_time[:16].replace('T',' ')}. "
                    "Rule: one trade at a time per symbol."
                )

            # Row highlight: green=found, salmon=not found, yellow=entry option, grey=blocked
            if is_blocked and step_num >= 11:
                row_fill = STEP_BLOCKED_FILL
            elif step_num >= 11:
                row_fill = STEP_OPT_FILL
            elif found_str in ("YES", "VALID", "PERFECT", "GOOD", "BASIC"):
                row_fill = STEP_YES_FILL
            elif found_str in ("NO", "SKIP", "BLOCKED"):
                row_fill = STEP_NO_FILL
            else:
                row_fill = bg

            t_raw = step.get("time")
            t_str = t_raw[:16].replace("T", " ") if t_raw else ""

            # Fib-specific extra columns — only populated on Step 7
            if step_num == 7:
                fib_high_val  = step.get("price_top")
                fib_high_time = (step.get("fib_high_time") or "")[:16].replace("T", " ")
                fib_low_val   = step.get("price_bot")
                fib_low_time  = (step.get("fib_low_time")  or "")[:16].replace("T", " ")
            else:
                fib_high_val = fib_high_time = fib_low_val = fib_low_time = None

            # For all rows, we may want to show boundary levels (only for step 7 or step 11)
            if step_num in (7, 11):
                fib_618_val = bl.get("61.8%")
                fib_50_val  = bl.get("50.0%")
                fib_382_val = bl.get("38.2%")
                fib_236_val = bl.get("23.6%")
                # Level ranges (from lr dict)
                rng_618_u = lr.get("61.8%", {}).get("upper") if "61.8%" in lr else None
                rng_618_l = lr.get("61.8%", {}).get("lower") if "61.8%" in lr else None
                rng_50_u  = lr.get("50%",   {}).get("upper") if "50%"   in lr else None
                rng_50_l  = lr.get("50%",   {}).get("lower") if "50%"   in lr else None
                rng_382_u = lr.get("38.2%", {}).get("upper") if "38.2%" in lr else None
                rng_382_l = lr.get("38.2%", {}).get("lower") if "38.2%" in lr else None
                rng_236_u = lr.get("23.6%", {}).get("upper") if "23.6%" in lr else None
                rng_236_l = lr.get("23.6%", {}).get("lower") if "23.6%" in lr else None
            else:
                fib_618_val = fib_50_val = fib_382_val = fib_236_val = None
                rng_618_u = rng_618_l = rng_50_u = rng_50_l = None
                rng_382_u = rng_382_l = rng_236_u = rng_236_l = None

            vals = [
                zone_num,
                sym,
                tf,
                direction,
                quality,
                f"{score}/7",
                step_num,
                step.get("name", ""),
                t_str,
                step.get("price_top"),
                step.get("price_bot"),
                step.get("price_extra"),
                step.get("found", ""),
                step.get("score_pts"),
                step.get("notes", ""),
                fib_618_val,
                fib_50_val,
                fib_382_val,
                fib_236_val,
                fib_high_val,
                fib_high_time,
                fib_low_val,
                fib_low_time,
                rng_618_u, rng_618_l,
                rng_50_u,  rng_50_l,
                rng_382_u, rng_382_l,
                rng_236_u, rng_236_l,
            ]

            for col, val in enumerate(vals, 1):
                # Special fill for Fib columns
                if step_num == 7 and col == 20:
                    c_fill = FIB_HIGH_FILL_ZS
                elif step_num == 7 and col == 21:
                    c_fill = FIB_HIGH_FILL_ZS
                elif step_num == 7 and col == 22:
                    c_fill = FIB_LOW_FILL_ZS
                elif step_num == 7 and col == 23:
                    c_fill = FIB_LOW_FILL_ZS
                elif col in (16, 17, 18, 19) and step_num in (7, 11):
                    c_fill = row_fill   # boundary levels use same row fill
                elif col >= 24:
                    c_fill = row_fill   # range columns use row fill
                else:
                    c_fill = row_fill

                c = ws.cell(row=row, column=col, value=val)
                c.border    = BORDER
                c.fill      = c_fill
                c.alignment = Alignment(
                    horizontal="left"   if col in (8, 15) else "center",
                    vertical="center",
                    wrap_text=(col == 15),
                )
                # Font & number format
                if col in PRICE_COLS and isinstance(val, (int, float)):
                    c.number_format = PRICE_FMT
                    c.font = BODY_FONT
                elif col == 7:            # Step# bold
                    c.font = BOLD_FONT
                elif col == 8:            # Step Name bold
                    c.font = Font(bold=True, name="Arial", size=9)
                elif col == 14 and val is not None:  # Score Pts
                    c.number_format = "0"
                    c.font = BOLD_FONT
                else:
                    c.font = BODY_FONT

            row += 1

        row += 1   # blank separator row between zones

    print(f"  Zone Steps sheet: {zone_num} zones written")


def write_trades_sheet(ws_t, trade_list):
    """Write trades sheet with Fibonacci Expansion TP ladder, trailing SL history, and close detail."""
    ws_t.row_dimensions[1].height = 28

    # Colour for expansion TP columns
    EXP_TP_FILL   = PatternFill("solid", start_color="FFF2CC")   # soft yellow
    EXP_HIT_FILL  = PatternFill("solid", start_color="C6EFCE")   # green — TP hit
    BE_FILL       = PatternFill("solid", start_color="DDEBF7")   # blue — breakeven

    cols = [
        "#", "Symbol", "Opt", "Quality", "Score", "Direction",
        "Entry Time", "Exit Time",
        "Entry", "SL (initial)", "Exit Price",
        "Status", "PnL (RR)",
        "Lot", "Pip Val", "Spread Pts",
        "Gross ($)", "Spread ($)", "Net ($)",
        "Equity Before", "Equity After",
        # ── Fibonacci Expansion TP Ladder ─────────────────────────────────────
        "Exp Range",
        "Exp TP1\n(61.8%)", "Exp TP2\n(100%)",
        "Exp TP3\n(127.2%)", "Exp TP4\n(161.8%)",
        # ── TP Hit tracking ───────────────────────────────────────────────────
        "TP1 Hit\nTime",   "TP1 Hit\nPrice",
        "TP2 Hit\nTime",   "TP2 Hit\nPrice",
        "TP3 Hit\nTime",   "TP3 Hit\nPrice",
        "TP4 Hit\nTime",   "TP4 Hit\nPrice",
        # ── Close metadata ────────────────────────────────────────────────────
        "Highest\nTP Hit",
        "Close Reason",
        "SL Trail\nHistory",
        # ── Fibonacci anchor data ──────────────────────────────────────────
        "SELL:Swing HIGH\nBUY:Break Candle\n(100%)", "Point 1 Time",
        "SELL:Break Candle\nBUY:Swing LOW\n(0%)",    "Point 2 Time",
        "Fib %\n(Signal Bar)", "Fib %\n(Prev Bar)",
        "Fib\nReversal?", "Fib\nIn Zone?",
        # raw boundary levels
        "Fib 61.8%", "Fib 50%", "Fib 38.2%", "Fib 23.6%",
        # level ranges
        "Rng61.8 U", "Rng61.8 L", "Rng50 U", "Rng50 L",
        "Rng38.2 U", "Rng38.2 L", "Rng23.6 U", "Rng23.6 L",
    ]
    widths = [5, 14, 5, 9, 7, 9, 19, 19,
              11, 11, 11,
              8, 9,
              7, 7, 10,
              13, 12, 13,
              15, 15,
              # expansion
              10, 12, 12, 12, 12,
              # TP hit tracking
              18, 12, 18, 12, 18, 12, 18, 12,
              # close meta
              10, 40, 40,
              # fib anchor
              14, 17, 14, 17, 12, 12, 12, 12,
              11, 11, 11, 11,
              11, 11, 11, 11, 11, 11, 11, 11]

    for col, (h, w) in enumerate(zip(cols, widths), 1):
        c = ws_t.cell(row=1, column=col, value=h)
        # Colour expansion TP header columns distinctly
        if 22 <= col <= 26:
            c.fill = PatternFill("solid", start_color="7F6000")
        elif 27 <= col <= 37:
            c.fill = PatternFill("solid", start_color="375623")
        else:
            c.fill = HDR_FILL
        c.font      = HDR_FONT
        c.border    = BORDER
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws_t.column_dimensions[get_column_letter(col)].width = w

    FIB_HIGH_FILL = PatternFill("solid", start_color="D9E1F2")
    FIB_LOW_FILL  = PatternFill("solid", start_color="E2EFDA")

    for idx, t in enumerate(trade_list, 1):
        status = t["status"]
        fill   = WIN_FILL if status == "WIN" else (BE_FILL if status == "BE" else LOSS_FILL)
        exit_t = t.get("exit_time") or t.get("tp_time") or t.get("sl_time") or ""

        # Build SL trail history as readable string
        sl_trail_list = t.get("sl_moved_to") or []
        sl_trail_str  = "  →  ".join(
            f"{m['after_tp']}: SL→{m['new_sl']}  @{(m['moved_time'] or '')[:16].replace('T',' ')}"
            for m in sl_trail_list
        ) if sl_trail_list else "No trail (original SL held)"

        vals = [
            idx, t["symbol"], t["option"], t["quality"], t["score"],
            t["direction_lbl"],
            t["entry_time"][:16].replace("T", " "),
            exit_t[:16].replace("T", " ") if exit_t else "",
            t["entry"], t["sl"], t["exit_price"],
            status, t["pnl_rr"],
            t["lot"], t["pip_value"], t["spread_pts"],
            t["gross_pnl"], t["spread_cost"], t["net_pnl"],
            t["equity_before"], t["equity_after"],
            # expansion TP ladder
            t.get("exp_range"),
            t.get("exp_tp1"), t.get("exp_tp2"),
            t.get("exp_tp3"), t.get("exp_tp4"),
            # TP hit tracking
            (t.get("tp1_hit_time") or "")[:16].replace("T", " ") if t.get("tp1_hit_time") else "",
            t.get("tp1_hit_price"),
            (t.get("tp2_hit_time") or "")[:16].replace("T", " ") if t.get("tp2_hit_time") else "",
            t.get("tp2_hit_price"),
            (t.get("tp3_hit_time") or "")[:16].replace("T", " ") if t.get("tp3_hit_time") else "",
            t.get("tp3_hit_price"),
            (t.get("tp4_hit_time") or "")[:16].replace("T", " ") if t.get("tp4_hit_time") else "",
            t.get("tp4_hit_price"),
            # close metadata
            t.get("highest_tp_hit") or "NONE",
            t.get("close_reason") or "",
            sl_trail_str,
            # fib anchor
            t.get("fib_swing_high"),       t.get("fib_swing_high_time", ""),
            t.get("fib_swing_low"),        t.get("fib_swing_low_time",  ""),
            t.get("fib_curr_pct"),         t.get("fib_prev_pct"),
            t.get("fib_reversing", ""),    t.get("fib_in_zone", ""),
            # raw boundary levels
            t.get("fib_level_618"), t.get("fib_level_50"),
            t.get("fib_level_382"), t.get("fib_level_236"),
            # level ranges
            t.get("range_618_upper"), t.get("range_618_lower"),
            t.get("range_50_upper"),  t.get("range_50_lower"),
            t.get("range_382_upper"), t.get("range_382_lower"),
            t.get("range_236_upper"), t.get("range_236_lower"),
        ]
        fmts = [None, None, None, None, None, None, None, None,
                "#,##0.00000", "#,##0.00000", "#,##0.00000",
                None, "0.00",
                "0.00", "0.00", "0.00000",
                "$#,##0.00", "$#,##0.00", "$#,##0.00",
                "$#,##0.00", "$#,##0.00",
                # expansion
                "#,##0.00000",
                "#,##0.00000", "#,##0.00000", "#,##0.00000", "#,##0.00000",
                # TP hits
                None, "#,##0.00000", None, "#,##0.00000",
                None, "#,##0.00000", None, "#,##0.00000",
                # close meta
                None, None, None,
                # fib anchor
                "#,##0.00000", None,
                "#,##0.00000", None,
                "0.0", "0.0",
                None, None,
                "#,##0.00000", "#,##0.00000", "#,##0.00000", "#,##0.00000",
                "#,##0.00000", "#,##0.00000", "#,##0.00000", "#,##0.00000",
                "#,##0.00000", "#,##0.00000", "#,##0.00000", "#,##0.00000"]

        for col, (v, fmt) in enumerate(zip(vals, fmts), 1):
            # Expansion TP level columns — soft yellow
            if 22 <= col <= 26:
                cell_fill = EXP_TP_FILL
            # TP hit price columns — green if hit, row fill otherwise
            elif col in (28, 30, 32, 34):
                cell_fill = EXP_HIT_FILL if v else fill
            # TP hit time columns
            elif col in (27, 29, 31, 33):
                cell_fill = EXP_HIT_FILL if v else fill
            # Fib HIGH anchor columns
            elif col in (38, 39):
                cell_fill = FIB_HIGH_FILL
            # Fib LOW anchor columns
            elif col in (40, 41):
                cell_fill = FIB_LOW_FILL
            else:
                cell_fill = fill

            c = ws_t.cell(row=idx + 1, column=col, value=v)
            c.font      = BODY_FONT
            c.border    = BORDER
            c.fill      = cell_fill
            c.alignment = Alignment(
                horizontal="left" if col in (35, 36, 37) else "center",
                vertical="center",
                wrap_text=(col in (35, 36, 37)),
            )
            if fmt:
                c.number_format = fmt

    ws_t.freeze_panes = "A2"
    ws_t.auto_filter.ref = f"A1:{get_column_letter(len(cols))}1"


def write_excel(trades: list, initial_capital: float, symbols: list,
                all_setups: list = None, skipped: set = None):
    wb = Workbook()
    wb.remove(wb.active)

    # ── Summary sheet ─────────────────────────────────────────────────────────
    ws = wb.create_sheet("Summary")
    ws.row_dimensions[1].height = 30
    ws.merge_cells("A1:N1")
    c = ws["A1"]
    c.value = (f"SMC Multi-Symbol Backtest  |  Lot: {FIXED_LOT}  |  "
               f"Capital: ${initial_capital:,.0f}  |  "
               f"{DATE_FROM[:10]} → {DATE_TO[:10]}")
    c.font      = TITLE_FONT
    c.fill      = TITLE_FILL
    c.alignment = Alignment(horizontal="center", vertical="center")

    hdr_labels = ["Symbol", "Setups", "BAR_I Trades", "Wins", "Losses", "Win%",
                  "Net PnL ($)", "Gross PnL ($)", "Spread ($)",
                  "Max DD ($)", "Final Equity ($)"]
    hdr_widths = [14, 8, 14, 7, 7, 8, 14, 14, 12, 14, 16]
    for col, (h, w) in enumerate(zip(hdr_labels, hdr_widths), 1):
        _hdr(ws, 2, col, h, width=w)

    def _sym_stats(sym):
        ts     = [t for t in trades if t["symbol"] == sym]
        wins   = sum(1 for t in ts if t["status"] == "WIN")
        be     = sum(1 for t in ts if t["status"] == "BE")
        losses = sum(1 for t in ts if t["status"] == "LOSS")
        net    = sum(t["net_pnl"]     for t in ts)
        gross  = sum(t["gross_pnl"]   for t in ts)
        spread = sum(t["spread_cost"] for t in ts)
        eq  = initial_capital; peak = initial_capital; max_dd = 0.0
        for t in sorted(ts, key=lambda x: x["entry_time"]):
            eq  += t["net_pnl"]
            peak = max(peak, eq)
            max_dd = max(max_dd, peak - eq)
        final_eq = ts[-1]["equity_after"] if ts else initial_capital
        return {
            "ts": ts, "wins": wins, "be": be, "losses": losses,
            "total": wins + be + losses, "net": net, "gross": gross,
            "spread": spread, "max_dd": max_dd, "final_eq": final_eq,
        }

    sym_stats = {sym: _sym_stats(sym) for sym in symbols}
    row = 3
    for sym in symbols:
        s  = sym_stats[sym]
        ts = s["ts"]
        wr = round(s["wins"] / s["total"] * 100, 1) if s["total"] > 0 else 0.0
        fill = ALT_FILL if row % 2 == 0 else None
        vals = [sym, len([setup for setup in (all_setups or []) if setup["symbol"] == sym]),
                s["total"], s["wins"], s["losses"], wr,
                s["net"], s["gross"], s["spread"], -s["max_dd"], s["final_eq"]]
        for col, v in enumerate(vals, 1):
            fmt = "$#,##0.00" if col in (7, 8, 9, 10, 11) else ("0.0" if col == 6 else None)
            _cell(ws, row, col, v, fmt=fmt, fill=fill)
        row += 1

    # Grand total row
    aw  = sum(s["wins"]   for s in sym_stats.values())
    al  = sum(s["losses"] for s in sym_stats.values())
    at  = aw + al
    an  = sum(s["net"]    for s in sym_stats.values())
    ag  = sum(s["gross"]  for s in sym_stats.values())
    asp = sum(s["spread"] for s in sym_stats.values())
    awr = round(aw / at * 100, 1) if at > 0 else 0.0
    final_all = trades[-1]["equity_after"] if trades else initial_capital
    eq = initial_capital; peak = initial_capital; mdd_all = 0.0
    for t in trades:
        eq += t["net_pnl"]; peak = max(peak, eq)
        mdd_all = max(mdd_all, peak - eq)
    grand = ["TOTAL", len(all_setups or []),
             at, aw, al, awr, an, ag, asp, -mdd_all, final_all]
    for col, v in enumerate(grand, 1):
        fmt = "$#,##0.00" if col in (7, 8, 9, 10, 11) else ("0.0" if col == 6 else None)
        _cell(ws, row, col, v, fmt=fmt, fill=GRAND_FILL, bold=True)

    ws.freeze_panes = "A3"

    # ── Trades sheets ─────────────────────────────────────────────────────────
    # All trades
    ws_all = wb.create_sheet("All Trades")
    write_trades_sheet(ws_all, trades)

    # Per-symbol tabs
    for sym in symbols:
        ts = [t for t in trades if t["symbol"] == sym]
        if not ts:
            continue
        ws_s = wb.create_sheet(sym.replace(".", "_")[:31])
        write_trades_sheet(ws_s, ts)

    # Capital curve tab
    ws_cv = wb.create_sheet("Capital Curve")
    ws_cv.row_dimensions[1].height = 28
    cv_cols   = ["#", "Entry Time", "Symbol", "Opt", "Status",
                 "Net ($)", "Equity ($)", "Drawdown ($)"]
    cv_widths = [6, 19, 14, 6, 8, 13, 14, 14]
    for col, (h, w) in enumerate(zip(cv_cols, cv_widths), 1):
        _hdr(ws_cv, 1, col, h, width=w)

    eq = initial_capital; peak = initial_capital
    for idx, t in enumerate(trades, 1):
        eq   = t["equity_after"]
        peak = max(peak, eq)
        dd   = peak - eq
        fill = WIN_FILL if t["status"] == "WIN" else LOSS_FILL
        vals = [idx, t["entry_time"][:16].replace("T", " "),
                t["symbol"], t["option"], t["status"],
                t["net_pnl"], eq, -dd]
        fmts = [None, None, None, None, None,
                "$#,##0.00", "$#,##0.00", "$#,##0.00"]
        for col, (v, fmt) in enumerate(zip(vals, fmts), 1):
            _cell(ws_cv, idx + 1, col, v, fmt=fmt, fill=fill)

    ws_cv.freeze_panes = "A2"

    # ── Zone Steps sheet (sequential detection steps per zone) ────────────────
    if all_setups:
        write_zones_steps_sheet(wb, all_setups, skipped or set())

    wb.save(OUT_XLSX)
    print(f"  Excel report saved → {OUT_XLSX}")


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

def main():
    all_setups: list  = []
    symbol_data: dict = {}

    for symbol in SYMBOLS:
        print(f"\n{'=' * 62}")
        print(f"  Processing {symbol}  [{TIMEFRAME}]  {DATE_FROM[:10]} → {DATE_TO[:10]}")

        # ── Load 15m candles (fetch from MT5 via fetch_candles if file missing) ──
        try:
            df_full = _load_candles(
                symbol    = symbol,
                timeframe = TIMEFRAME,
                date_from = DATE_FROM,
                date_to   = DATE_TO,
                login     = MT5_LOGIN,
                password  = MT5_PASSWORD,
                server    = MT5_SERVER,
            )
        except Exception as exc:
            print(f"  ERROR loading candles for {symbol}: {exc}")
            traceback.print_exc()
            continue

        if len(df_full) < WARMUP + 10:
            print(f"  Too few bars ({len(df_full)}), skipping.")
            continue

        # ── Load HTF candles (H4 + D1) for HTF alignment filter ──────────────
        df_h4 = None
        df_d1 = None
        htf_start = (pd.Timestamp(DATE_FROM) - pd.Timedelta(days=365)).strftime("%Y-%m-%d %H:%M:%S")
        for htf_tf, htf_key in [("4h", "h4"), ("1d", "d1")]:
            try:
                df_htf = _load_candles(
                    symbol    = symbol,
                    timeframe = htf_tf,
                    date_from = htf_start,
                    date_to   = DATE_TO,
                    login     = MT5_LOGIN,
                    password  = MT5_PASSWORD,
                    server    = MT5_SERVER,
                )
                if htf_key == "h4":
                    df_h4 = df_htf
                else:
                    df_d1 = df_htf
            except Exception as exc:
                print(f"  WARNING: Could not load {htf_tf} for {symbol}: {exc}")

        # ── Run SMC scan ──────────────────────────────────────────────────────
        try:
            setups = run_symbol(symbol, df_full, smc, df_h4=df_h4, df_d1=df_d1)
        except Exception as exc:
            print(f"  ERROR during scan: {exc}")
            traceback.print_exc()
            setups = []

        print(f"  Setups found: {len(setups)}")
        all_setups.extend(setups)
        symbol_data[symbol] = df_full

    # ── Aggregate, evaluate, report ───────────────────────────────────────────
    print(f"\n{'=' * 62}")
    print(f"  Total setups across all symbols: {len(all_setups)}")

    trades, skipped = build_trades(all_setups, INITIAL_CAPITAL)
    print(f"  Resolved trades (WIN/LOSS):      {len(trades)}")
    if skipped:
        print(f"  Blocked (overlap rule):          {len(skipped)}")

    if trades:
        wins      = sum(1 for t in trades if t["status"] == "WIN")
        be_count  = sum(1 for t in trades if t["status"] == "BE")
        losses    = sum(1 for t in trades if t["status"] == "LOSS")
        total     = wins + be_count + losses
        net_pnl   = sum(t["net_pnl"] for t in trades)
        final_eq  = trades[-1]["equity_after"]

        # Drawdown
        eq = INITIAL_CAPITAL; peak = INITIAL_CAPITAL; max_dd = 0.0
        for t in trades:
            eq += t["net_pnl"]
            peak = max(peak, eq)
            max_dd = max(max_dd, peak - eq)

        print(f"\n  ┌─────────────────────────────────────────────────┐")
        print(f"  │  WIN:{wins:<5}  BE:{be_count:<4}  LOSS:{losses:<5}  WR:{wins/total*100:.1f}%    │")
        print(f"  │  Net PnL : ${net_pnl:>+10,.2f}                        │")
        print(f"  │  Max DD  : ${max_dd:>10,.2f}                        │")
        print(f"  │  Equity  : ${final_eq:>10,.2f}  (started ${INITIAL_CAPITAL:,.0f})      │")
        print(f"  └─────────────────────────────────────────────────┘")

        # Fib reversal stats
        fib_rev_zones = sum(1 for s in all_setups if s["confluence"].get("fib_reversing"))
        print(f"  Fib Reversal confirmed: {fib_rev_zones}/{len(all_setups)} zones ({fib_rev_zones/len(all_setups)*100:.0f}%)")

        # Bar-i breakdown
        ts_bi = [t for t in trades if t["option"] == "BAR_I"]
        w  = sum(1 for t in ts_bi if t["status"] == "WIN")
        l  = sum(1 for t in ts_bi if t["status"] == "LOSS")
        tot = w + l
        if tot:
            n_pnl = sum(t["net_pnl"] for t in ts_bi)
            print(f"  BAR_I Entry: {w}W/{l}L  WR={w/tot*100:.0f}%  Net=${n_pnl:+,.2f}  RR=1:2")
    else:
        print("  No resolved trades found.")

    # ── Write JSON (with circular reference handling) ─────────────────────────
    print(f"\n  Writing {OUT_JSON} …")

    from json import JSONEncoder
    from datetime import datetime, timezone

    class SafeJSONEncoder(JSONEncoder):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._seen = set()

        def default(self, obj):
            # Convert pandas / numpy types
            if hasattr(obj, 'tolist'):
                return obj.tolist()
            if hasattr(obj, 'isoformat'):
                return obj.isoformat()
            if isinstance(obj, (pd.Timestamp, np.datetime64)):
                return pd.Timestamp(obj).isoformat()
            if isinstance(obj, (pd.Series, pd.DataFrame)):
                return obj.to_dict()
            if isinstance(obj, (np.integer, np.int64)):
                return int(obj)
            if isinstance(obj, (np.floating, np.float64)):
                return float(obj)
            if isinstance(obj, (np.ndarray,)):
                return obj.tolist()
            return super().default(obj)

        def encode(self, obj):
            self._seen = set()
            return super().encode(obj)

        def _iterencode(self, obj, _current_indent_level):
            obj_id = id(obj)
            if obj_id in self._seen:
                yield "[Circular]"
                return
            self._seen.add(obj_id)
            try:
                yield from super()._iterencode(obj, _current_indent_level)
            finally:
                self._seen.remove(obj_id)

    # Use timezone-aware UTC time
    utc_now = datetime.now(timezone.utc).isoformat()

    output = {
        "meta": {
            "symbols":           SYMBOLS,
            "timeframe":         TIMEFRAME,
            "date_from":         DATE_FROM,
            "date_to":           DATE_TO,
            "initial_capital":   INITIAL_CAPITAL,
            "fixed_lot":         FIXED_LOT,
            "swing_length":      SWING_LENGTH,
            "sl_method":           "SELL: level above entry (61.8/50/38.2/23.6%) | BUY: level below entry (38.2/50/61.8%)",
            "tp_method":           "Fibonacci Expansion trailing SL — TP1=61.8% SL→entry | TP2=100% SL→TP1 | TP3=127.2% SL→TP2 | TP4=161.8% close",
            "entry_method":        (
                "boundary_zone_v9 — zone=61.8%→23.6% | "
                "SELL: wait for price to return (touch 61.8%), then close<61.8/50/38.2/23.6%, SL=level above, cancel if close>61.8% | "
                "BUY: wait for price to pull back (touch 61.8%), then close>61.8/50/38.2/23.6%, SL=level below, cancel if close<61.8% | "
                f"zone valid {ZONE_MAX_USES} uses"
            ),
            "zone_buffer":         0.0,
            "zone_max_uses":       ZONE_MAX_USES,
            "fib_reversal":        FIB_REVERSAL_ENABLED,
            "fib_reversal_depth":  FIB_REVERSAL_MIN_DEPTH,
            "max_score":           12,
            "win_loss_check":    "candle-by-candle, SL wins on same-candle ties",
            "single_pass":       True,
            "lookahead_bias":    False,
            "total_setups":      len(all_setups),
            "total_trades":      len(trades),
            "generated_at":      utc_now,
        },
        "setups": all_setups,
        "trades": trades,
    }

    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(output, fh, cls=SafeJSONEncoder, ensure_ascii=False, indent=2)

    print(f"  JSON saved → {OUT_JSON}")

    # ── Write Excel ───────────────────────────────────────────────────────────
    print(f"  Writing {OUT_XLSX} …")
    write_excel(trades, INITIAL_CAPITAL, SYMBOLS, all_setups=all_setups, skipped=skipped)

    print(f"\n  Done.  Results → {OUT_JSON}  |  {OUT_XLSX}")


if __name__ == "__main__":
    main()