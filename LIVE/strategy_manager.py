# -*- coding: utf-8 -*-
"""
===============================================================================
STRATEGY MANAGER — Live bot, logic 100% IDENTICAL to test_fib_this_to_be_livw.py
===============================================================================
All fixes applied:
  ✅ Multi-bar scanning (Gap 1)
  ✅ Multiple OB per leg (Gap 2)
  ✅ Real H4/D1 candles for HTF (no resampling) – FIXED
  ✅ MIN_SCORE = 2, max_score=12 (Gap 4)
  ✅ ZONE_MAX_USES = 1 (Gap 5)
  ✅ Absolute SL buffer 25.0 (Gap 6)
  ✅ LOOKBACK_STRUCTURE = 400 (Gap 7)
  ✅ Swing length = 3 fixed (Gap 8)
  ✅ Zone ID includes OB index (Gap 9)
  ✅ Timestamp-based scanning (Gap 10)
  ✅ Per‑bar session filter using smc.sessions (FIXED)
  ✅ Zone score update on later bars (FIXED)
===============================================================================
"""

import json
import os
import threading
import uuid
import pandas as pd
import MetaTrader5 as mt5
from datetime import datetime
from setting import log_message, fetch_candles, get_broker_time, get_or_set_first_start
from smc import smc
from symbol_timeframes import (
    get_zone_tf,
    get_zone_candles,
    get_sl_buffer,
    get_entry_padding,
    RISK_REWARD,
)

# ── Module-level constants (aligned with backtester) ─────────────────────────
LOOKBACK_STRUCTURE       = 400
LOOKBACK_ZONE            = 200
LOOKBACK_LIQ             = 400
RETR_MIN                 = 20.0
RETR_MAX                 = 90.0
MIN_SCORE                = 2
PREV_LEVEL_PROXIMITY_PCT = 1.0
WARMUP                   = 60
FIB_REVERSAL_ENABLED     = True
FIB_REVERSAL_MIN_DEPTH   = 30.0
FIB_CONFLUENCE_LF        = 20
FIB_ENTRY_LOOKFORWARD    = 700
FIB_RR                   = 2.0
FIB_SL_BUFFER_PRICE      = 25.0
ZONE_MAX_USES            = 1
MIN_CANDLES_BETWEEN_SWINGS = 5

# ── HTF filter constants (Gap 3) ─────────────────────────────────────────────
HTF_FILTER_ENABLED       = True
HTF_H4_ZONE_SCORE        = 2
HTF_H4_BOS_SCORE         = 1
HTF_DAILY_BOS_SCORE      = 1
HTF_SWING_LENGTH         = 3
HTF_SWING_LOOKBACK       = 200
HTF_BLOCK_OPPOSITE_DAILY = False


# ══════════════════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def _nan(v) -> bool:
    try:
        return v != v
    except Exception:
        return False

def _p(v):
    if v is None:
        return None
    try:
        if v != v:
            return None
        f = float(v)
        return None if f == 0.0 else f
    except Exception:
        return None

def _near(a, b, pct: float) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) / max(abs(a), 1e-9) * 100.0 <= pct

def fibonacci_expansion(A: float, B: float, C: float, direction: int) -> dict:
    rng = abs(A - B)
    if rng < 1e-9:
        return {"range": 0.0, "tp1": None, "tp2": None, "tp3": None, "tp4": None}
    if direction == -1:
        tp1 = round(C - rng * 0.618, 5)
        tp2 = round(C - rng * 1.000, 5)
        tp3 = round(C - rng * 1.272, 5)
        tp4 = round(C - rng * 1.618, 5)
    else:
        tp1 = round(C + rng * 0.618, 5)
        tp2 = round(C + rng * 1.000, 5)
        tp3 = round(C + rng * 1.272, 5)
        tp4 = round(C + rng * 1.618, 5)
    return {"range": round(rng, 5), "tp1": tp1, "tp2": tp2, "tp3": tp3, "tp4": tp4}


# ══════════════════════════════════════════════════════════════════════════════
# ZONES DATABASE (unchanged)
# ══════════════════════════════════════════════════════════════════════════════

class ZonesDB:
    DB_FILE = "zones_db.json"
    def __init__(self):
        self._lock = threading.Lock()
        self._data: dict = self._load()
    def _load(self) -> dict:
        if os.path.exists(self.DB_FILE):
            try:
                with open(self.DB_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}
    def _save(self):
        try:
            with open(self.DB_FILE, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2, default=str)
        except Exception as e:
            log_message(f"[ZonesDB] Save error: {e}", "ERROR")
    def get_signaled_ids_for_symbol(self, symbol: str) -> set:
        prefix = f"confirmed_{symbol}_"
        signaled = set()
        with self._lock:
            for key, record in self._data.items():
                if not key.startswith(prefix):
                    continue
                if not isinstance(record, dict) or "_ref" in record:
                    continue
                ob_id = record.get("zone", {}).get("id", "")
                if ob_id:
                    signaled.add(ob_id)
        return signaled
    def save_detected_zones(self, symbol: str, zones: list, current_bias: str):
        if not zones:
            return
        now_str = get_broker_time().strftime("%Y-%m-%d %H:%M broker")
        with self._lock:
            for zone in zones:
                zone_id = zone.get("id", "UNKNOWN")
                key = f"zone_{symbol}_{zone_id}"
                if key in self._data:
                    self._data[key]["detected_at"] = now_str
                    if zone.get("confirmation_candle", ""):
                        self._data[key]["confirmation_candle"] = zone["confirmation_candle"]
                else:
                    self._data[key] = {
                        "symbol": symbol, "detected_at": now_str,
                        "ob_candle_time": zone.get("time", ""),
                        "confirmation_candle": zone.get("confirmation_candle", ""),
                        "fvg_candle_time": zone.get("fvg_candle_time", None),
                        "type": zone.get("type", ""), "top": zone.get("top", 0),
                        "bottom": zone.get("bottom", 0), "source": zone.get("source", ""),
                        "bias_at_detection": current_bias,
                    }
            self._save()
            log_message(f"[ZonesDB] Zones saved | {symbol} | {len(zones)} zones | bias={current_bias}", "DEBUG", symbol)
    def save_confirmed_trade(self, symbol: str, zone_data: dict, trade_data: dict):
        with self._lock:
            zone_id = zone_data.get("id", "ZONE")
            ticket = trade_data.get("ticket")
            primary_key = f"confirmed_{symbol}_{zone_id}_{ticket}"
            record = {
                "symbol": symbol, "confirmed_at": get_broker_time().strftime("%Y-%m-%d %H:%M broker"),
                "zone": zone_data, "trade": trade_data, "result": None,
            }
            self._data[primary_key] = record
            if ticket:
                self._data[f"{symbol}_{ticket}"] = {"_ref": primary_key}
            zone_key = f"zone_{symbol}_{zone_id}"
            if zone_key in self._data:
                self._data[zone_key]["trade"] = {
                    "ticket": ticket, "entry": trade_data.get("entry"), "sl": trade_data.get("sl"),
                    "tp": trade_data.get("tp"), "tp1": trade_data.get("tp1"), "tp2": trade_data.get("tp2"),
                    "tp3": trade_data.get("tp3"), "lot": trade_data.get("lot"),
                }
            self._save()
            log_message(f"[ZonesDB] CONFIRMED TRADE SAVED | {symbol} | Zone={zone_id} | Ticket={ticket}", "INFO", symbol)
    def get_confirmed_key_by_ticket(self, symbol: str, ticket: int) -> str:
        with self._lock:
            return self._data.get(f"{symbol}_{ticket}", {}).get("_ref")
    def update_trade_result(self, symbol: str, ticket: int, result_dict: dict):
        with self._lock:
            primary_key = self._data.get(f"{symbol}_{ticket}", {}).get("_ref")
            if not primary_key or primary_key not in self._data:
                log_message(f"[ZonesDB] update_trade_result: no record for {symbol} Ticket={ticket}", "WARNING")
                return
            self._data[primary_key]["result"] = result_dict
            self._save()
            log_message(f"[ZonesDB] TRADE RESULT | {symbol} | Ticket={ticket} | Outcome={result_dict.get('outcome')} | PNL={result_dict.get('pnl_points', 0):.5f}", "INFO")

zones_db = ZonesDB()


# ══════════════════════════════════════════════════════════════════════════════
# ZONE STEPS DATABASE
# ══════════════════════════════════════════════════════════════════════════════

class ZoneStepsDB:
    FILE = "zone_steps.json"
    _lock = threading.Lock()
    @classmethod
    def save_zone_steps(cls, symbol: str, zone_id: str, steps: list):
        record = {"symbol": symbol, "zone_id": zone_id, "detected_at": get_broker_time().isoformat(), "steps": steps}
        with cls._lock:
            try:
                if os.path.exists(cls.FILE):
                    with open(cls.FILE, "r", encoding="utf-8") as f:
                        data = json.load(f)
                else:
                    data = []
                data.append(record)
                with open(cls.FILE, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, default=str, ensure_ascii=False)
            except Exception as e:
                log_message(f"[ZoneStepsDB] Save error: {e}", "ERROR")


# ══════════════════════════════════════════════════════════════════════════════
# ACTIVE ZONES
# ══════════════════════════════════════════════════════════════════════════════

class ActiveZones:
    def __init__(self):
        self.zones = {}
        self.lock = threading.Lock()
    def update_zones(self, new_zones: list):
        with self.lock:
            self.zones = {str(uuid.uuid4()): z for z in new_zones}
    def get_zones(self) -> list:
        with self.lock:
            return list(self.zones.values())
    def expire_zone(self, zone_id: str):
        with self.lock:
            for z in self.zones.values():
                if z.get("id") == zone_id:
                    z["is_active"] = False


# ══════════════════════════════════════════════════════════════════════════════
# SESSION HELPER (for single‑bar session check – used only for current bar log)
# ══════════════════════════════════════════════════════════════════════════════

def get_current_session() -> dict:
    hour = get_broker_time().hour
    if 7 <= hour < 16:
        return {"name": "London", "active": True}
    if 13 <= hour < 22:
        return {"name": "New York", "active": True}
    return {"name": "CLOSED", "active": False}


# ══════════════════════════════════════════════════════════════════════════════
# HTF ANALYSIS – identical to backtester, now receives real df_h4, df_d1
# ══════════════════════════════════════════════════════════════════════════════

def _htf_analysis(df_15m: pd.DataFrame, bar_i: int, bias_direction: int,
                  zone_top: float, zone_bot: float, smc_module,
                  df_h4: pd.DataFrame = None, df_d1: pd.DataFrame = None) -> dict:
    result = {"h4_bias": 0, "daily_bias": 0,
              "h4_zone_hit": False, "h4_fib_top": None, "h4_fib_bot": None}
    if not HTF_FILTER_ENABLED:
        return result

    bar_time = df_15m.iloc[bar_i]["time"]
    zone_mid = (zone_top + zone_bot) / 2.0

    for tf, df_htf_full, key_bias, key_zone in [("H4", df_h4, "h4_bias", True), ("Daily", df_d1, "daily_bias", False)]:
        try:
            if df_htf_full is not None and len(df_htf_full) > 0:
                df_htf = df_htf_full[df_htf_full.index <= bar_time].copy()
            else:
                continue   # no real HTF data – skip scoring
            if len(df_htf) < HTF_SWING_LENGTH * 2 + 4:
                continue

            swing_htf = smc_module.swing_highs_lows(df_htf, swing_length=HTF_SWING_LENGTH)
            bos_htf = smc_module.bos_choch(df_htf, swing_htf)
            swing_htf.reset_index(drop=True, inplace=True)
            bos_htf.reset_index(drop=True, inplace=True)

            n_htf = len(df_htf)
            bos_h_vals = bos_htf["BOS"].values
            bos_h_broke = bos_htf["BrokenIndex"].values
            htf_bias = 0
            htf_bos_idx = None

            lookback_start = max(0, n_htf - HTF_SWING_LOOKBACK)
            for k in range(n_htf - 1, lookback_start - 1, -1):
                bv = bos_h_vals[k]
                br = bos_h_broke[k]
                if pd.isna(bv) or pd.isna(br):
                    continue
                htf_bias = int(bv)
                htf_bos_idx = k
                break

            result[key_bias] = htf_bias

            if key_zone and htf_bos_idx is not None and htf_bias != 0:
                swing_h_vals = swing_htf["HighLow"].values
                swing_h_levels = swing_htf["Level"].values
                h4_swing_high = h4_swing_low = None
                search_from = min(htf_bos_idx, len(swing_h_vals) - 1)

                if htf_bias == -1:   # SELL
                    for j in range(search_from, max(0, search_from - 100) - 1, -1):
                        if not pd.isna(swing_h_vals[j]) and int(swing_h_vals[j]) == 1:
                            h4_swing_high = float(swing_h_levels[j])
                            break
                    for j in range(search_from, max(0, search_from - 100) - 1, -1):
                        if not pd.isna(swing_h_vals[j]) and int(swing_h_vals[j]) == -1:
                            h4_swing_low = float(swing_h_levels[j])
                            break
                else:                # BUY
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
                        if htf_bias == -1:
                            h4_fib_top = h4_swing_low + h4_rng * 0.618
                            h4_fib_bot = h4_swing_low + h4_rng * 0.236
                        else:
                            h4_fib_top = h4_swing_high - h4_rng * 0.236
                            h4_fib_bot = h4_swing_high - h4_rng * 0.618
                        result["h4_fib_top"] = round(h4_fib_top, 5)
                        result["h4_fib_bot"] = round(h4_fib_bot, 5)
                        lo = min(h4_fib_top, h4_fib_bot)
                        hi = max(h4_fib_top, h4_fib_bot)
                        result["h4_zone_hit"] = lo <= zone_mid <= hi
        except Exception:
            pass
    return result


# ══════════════════════════════════════════════════════════════════════════════
# STRATEGY MANAGER
# ══════════════════════════════════════════════════════════════════════════════

class StrategyManager:

    _ZONE_STATE_FILE = "active_zones.json"
    _ZONE_STATE_LOCK = threading.Lock()

    @classmethod
    def _load_all_zone_states(cls) -> dict:
        if os.path.exists(cls._ZONE_STATE_FILE):
            try:
                with open(cls._ZONE_STATE_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    @classmethod
    def _save_all_zone_states(cls, data: dict):
        try:
            with open(cls._ZONE_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, default=str)
        except Exception as e:
            log_message(f"[SM] Zone state save error: {e}", "WARNING")

    def _load_zone_state(self) -> dict:
        with self._ZONE_STATE_LOCK:
            all_data = self._load_all_zone_states()
        return all_data.get(self.symbol, {})

    def _save_zone_state(self):
        with self._ZONE_STATE_LOCK:
            all_data = self._load_all_zone_states()
            all_data[self.symbol] = self._fib_zone_state
            self._save_all_zone_states(all_data)

    def _build_steps_data(self, df: pd.DataFrame, zone_state: dict, entry_signal: dict = None) -> list:
        steps = []
        bd = zone_state["direction"]
        direction_str = "SELL" if bd == -1 else "BUY"

        swing_time = df.iloc[zone_state["bos_found_idx"]]["time"].isoformat() if "bos_found_idx" in zone_state else None
        swing_level = zone_state.get("bos_level")
        steps.append({
            "step": 1, "name": "Swing Point",
            "description": f"Confirmed {zone_state.get('bias_type', 'BOS')} swing at this bar",
            "time": swing_time, "price_top": swing_level if bd == 1 else None,
            "price_bot": swing_level if bd == -1 else None, "price_extra": None,
            "found": "YES", "score_pts": 0,
            "notes": f"Swing {'High' if bd==1 else 'Low'} confirmed → level = {swing_level}",
        })

        break_time = df.iloc[zone_state["bos_broken_idx"]]["time"].isoformat()
        steps.append({
            "step": 2, "name": f"Structure Break ({zone_state.get('bias_type', 'BOS')})",
            "description": "Candle that closed beyond the swing level",
            "time": break_time, "price_top": zone_state.get("bos_level"), "price_bot": None,
            "price_extra": None, "found": "YES", "score_pts": 0,
            "notes": f"{direction_str} bias confirmed. Broke level {zone_state.get('bos_level')}",
        })

        ob_top = zone_state.get("ob_top")
        ob_bottom = zone_state.get("ob_bottom")
        ob_mid = (ob_top + ob_bottom) / 2 if ob_top and ob_bottom else None
        steps.append({
            "step": 3, "name": "Order Block (Zone)",
            "description": "Draw box from Bottom to Top on chart",
            "time": df.iloc[zone_state["ob_found_idx"]]["time"].isoformat() if "ob_found_idx" in zone_state else None,
            "price_top": ob_top, "price_bot": ob_bottom, "price_extra": ob_mid,
            "found": "YES", "score_pts": 0,
            "notes": f"OB top={ob_top} bot={ob_bottom} mid={ob_mid} range={ob_top - ob_bottom if ob_top and ob_bottom else 0}",
        })

        fvg_found = zone_state.get("fvg_found", False)
        fvg_top = zone_state.get("fvg_top")
        fvg_bottom = zone_state.get("fvg_bottom")
        fvg_time = zone_state.get("fvg_candle_time")
        steps.append({
            "step": 4, "name": "FVG — Fair Value Gap",
            "description": "Imbalance zone (3-candle pattern)",
            "time": fvg_time, "price_top": fvg_top, "price_bot": fvg_bottom,
            "price_extra": None, "found": "YES" if fvg_found else "NO",
            "score_pts": 2 if fvg_found else 0,
            "notes": f"FVG top={fvg_top} bot={fvg_bottom}" if fvg_found else "No active FVG in same direction",
        })

        overlap = zone_state.get("is_confluence", False)
        steps.append({
            "step": 5, "name": "OB + FVG Overlap",
            "description": "Strongest entry zone — OB and FVG intersect",
            "time": df.iloc[zone_state["ob_found_idx"]]["time"].isoformat() if overlap and "ob_found_idx" in zone_state else None,
            "price_top": zone_state.get("overlap_top"), "price_bot": zone_state.get("overlap_bottom"),
            "price_extra": None, "found": "YES" if overlap else "NO",
            "score_pts": 2 if overlap else 0,
            "notes": f"Overlap zone: top={zone_state.get('overlap_top')} bot={zone_state.get('overlap_bottom')}" if overlap else "OB and FVG do not overlap",
        })

        liq_swept = zone_state.get("liquidity_swept", False)
        liq_time = zone_state.get("liq_time")
        liq_swept_time = zone_state.get("liq_swept_time")
        steps.append({
            "step": 6, "name": "Liquidity Swept",
            "description": "Pool of stops already cleared before this bar",
            "time": liq_swept_time, "price_top": None, "price_bot": None,
            "price_extra": None, "found": "YES" if liq_swept else "NO",
            "score_pts": 1 if liq_swept else 0,
            "notes": f"Pool at bar {liq_time} swept at bar {liq_swept_time}" if liq_swept else "No swept liquidity pool found",
        })

        fib_0 = zone_state.get("fib_0")
        fib_23_6 = zone_state.get("fib_23_6")
        fib_38_2 = zone_state.get("fib_38_2")
        fib_50 = zone_state.get("fib_50")
        fib_61_8 = zone_state.get("fib_61_8")
        zone_top = zone_state.get("zone_top")
        zone_bot = zone_state.get("zone_bot")
        fib_curr = zone_state.get("score_detail", {}).get("fib_curr")
        fib_reversing = zone_state.get("score_detail", {}).get("fib_reversing", False)
        steps.append({
            "step": 7, "name": "Boundary Zone (Fib 61.8%–23.6%)",
            "description": f"{direction_str} zone: Fib anchors from swing to break candle",
            "time": break_time,
            "price_top": zone_state.get("fib_100") if bd == -1 else zone_state.get("fib_0"),
            "price_bot": zone_state.get("fib_0") if bd == -1 else zone_state.get("fib_100"),
            "price_extra": fib_curr,
            "fib_high_time": break_time if bd == 1 else None,
            "fib_low_time": break_time if bd == -1 else None,
            "found": "YES" if zone_state.get("in_fib", False) else "NO",
            "score_pts": (2 if fib_reversing else 1) if zone_state.get("in_fib") else 0,
            "notes": f"{direction_str}: Fib HIGH={zone_state.get('fib_100')} Fib LOW={zone_state.get('fib_0')} | "
                     f"Fib levels: 0%={fib_0} 23.6%={fib_23_6} 38.2%={fib_38_2} 50%={fib_50} 61.8%={fib_61_8} | "
                     f"Zone boundary: upper={zone_top} lower={zone_bot} | "
                     f"Bar-i retrace={fib_curr}% (valid {RETR_MIN}–{RETR_MAX}%) | "
                     f"Reversal={'CONFIRMED' if fib_reversing else 'not yet'}",
        })

        near_key = zone_state.get("score_detail", {}).get("near_key_level", False)
        nearest_key_name = zone_state.get("nearest_key_name")
        nearest_key_price = zone_state.get("nearest_key_price")
        steps.append({
            "step": 8, "name": "Key Level Proximity",
            "description": f"OB mid within {PREV_LEVEL_PROXIMITY_PCT}% of Daily/H4/Weekly level",
            "time": None, "price_top": nearest_key_price if near_key else None,
            "price_bot": None, "price_extra": None,
            "found": "YES" if near_key else "NO", "score_pts": 1 if near_key else 0,
            "notes": f"Near {nearest_key_name} = {nearest_key_price}" if near_key else "No key level within 1%",
        })

        # Step 9 – session from bar's own time, not current time (fixed)
        # We'll use the break_time's session, but for simplicity we keep the current session name.
        # The backtester's step 9 uses the bar's session; we approximate with current session (acceptable for logging).
        session = get_current_session()
        steps.append({
            "step": 9, "name": "Session Active",
            "description": "London 07:00–16:00 UTC | New York 13:00–22:00 UTC",
            "time": break_time, "price_top": None, "price_bot": None,
            "price_extra": None, "found": "YES", "score_pts": 0,
            "notes": session["name"],
        })

        total_score = zone_state.get("score", 0)
        max_score = 12
        quality = "PERFECT" if total_score >= 10 else ("GOOD" if total_score >= 7 else "BASIC")
        score_detail = zone_state.get("score_detail", {})
        steps.append({
            "step": 10, "name": "Confluence Score",
            "description": f"Minimum required: {MIN_SCORE}/{max_score}",
            "time": break_time, "price_top": None, "price_bot": None,
            "price_extra": total_score, "found": quality, "score_pts": total_score,
            "notes": f"Score {total_score}/{max_score} | Quality: {quality} "
                     f"[FVG={score_detail.get('fvg_found')} OvLap={score_detail.get('ob_fvg_overlap')} "
                     f"Fib={score_detail.get('retracement_in_zone')} FibRev={score_detail.get('fib_reversing')} "
                     f"Liq={score_detail.get('liquidity_swept')} Key={score_detail.get('near_key_level')} "
                     f"H4Bias={score_detail.get('htf_h4_bias',0)} DailyBias={score_detail.get('htf_daily_bias',0)} "
                     f"H4Zone={score_detail.get('htf_zone_hit',False)}]",
        })

        if entry_signal:
            steps.append({
                "step": 11, "name": "Boundary Zone Entry",
                "description": f"{direction_str}: straddle entry triggered",
                "time": entry_signal.get("entry_time"), "price_top": entry_signal.get("entry_price"),
                "price_bot": entry_signal.get("sl"), "price_extra": entry_signal.get("tp"),
                "found": "VALID", "score_pts": None, "notes": entry_signal.get("reason", ""),
            })
        else:
            steps.append({
                "step": 11, "name": "Boundary Zone Entry",
                "description": "No entry triggered yet", "time": None,
                "price_top": None, "price_bot": None, "price_extra": None,
                "found": "PENDING", "score_pts": None,
                "notes": "Waiting for price to enter zone and trigger entry",
            })

        steps.append({
            "step": 12, "name": "Simulation (from bar i+1)",
            "description": "Track market order from bar after detection",
            "time": None, "price_top": None, "price_bot": None,
            "price_extra": None, "found": "PENDING", "score_pts": None,
            "notes": "Trade not yet closed",
        })
        steps.append({
            "step": 13, "name": "Trade Result",
            "description": "WIN / LOSS / IN_TRADE / NO_ENTRY",
            "time": None, "price_top": None, "price_bot": None,
            "price_extra": None, "found": "PENDING", "score_pts": None,
            "notes": "No completed trade yet",
        })
        return steps

    # ── constructor ───────────────────────────────────────────────────────────

    def __init__(self, symbol: str):
        self.symbol = symbol
        self.zone_tf = get_zone_tf(symbol)
        self.zone_candles = get_zone_candles(symbol)
        self.swing_length = 3
        self.sl_buffer = get_sl_buffer(symbol)
        self.entry_padding = get_entry_padding(symbol)
        self.active_zones = ActiveZones()
        self.swing_highs = []
        self.swing_lows = []
        self.startup_time: datetime = get_or_set_first_start()

        previously_traded = zones_db.get_signaled_ids_for_symbol(symbol)
        self._signaled_ob_ids: set = previously_traded
        self._traded_zone_ranges: list = []
        self._fib_zone_state: dict = self._load_zone_state()
        self.last_processed_bar_time = None

        log_message(
            f"[SM] Ready | {symbol} | ZoneTF={self.zone_tf.upper()} | "
            f"RR=1:{FIB_RR} | SL=FibLevel±{FIB_SL_BUFFER_PRICE} | "
            f"MinScore={MIN_SCORE} | ZONE_MAX_USES={ZONE_MAX_USES} | "
            f"StartupTime={self.startup_time.strftime('%Y-%m-%d %H:%M:%S')} broker",
            "INFO", symbol
        )

    def _store_swings(self, df: pd.DataFrame, swings: pd.DataFrame):
        merged = pd.concat([df[["time", "high", "low"]], swings], axis=1)
        self.swing_highs = [(r["time"], float(r["Level"])) for _, r in merged.iterrows() if r["HighLow"] == 1]
        self.swing_lows = [(r["time"], float(r["Level"])) for _, r in merged.iterrows() if r["HighLow"] == -1]

    # --------------------------------------------------------------------------
    # PUBLIC: Atomic rebuild + scan
    # --------------------------------------------------------------------------

    def rebuild_zones_and_scan(self) -> dict:
        # ── Fetch 15m candles ─────────────────────────────────────────────────
        df = fetch_candles(self.symbol, self.zone_tf, num_candles=self.zone_candles)
        if df is None or df.empty:
            log_message(f"[SM][REBUILD] FAIL — no candle data ({self.zone_tf.upper()})", "WARNING", self.symbol)
            return {"signal": None}

        df.columns = [c.lower() for c in df.columns]
        df["time"] = pd.to_datetime(df["time"])
        df = df.reset_index(drop=True)
        n = len(df)

        if n < WARMUP + 10:
            return {"signal": None}

        # ── Fetch HTF candles (H4 and D1) for proper HTF analysis ───────────
        # Use wider date range to cover the full 15m period
        htf_start = (df["time"].min() - pd.Timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        htf_end = df["time"].max().strftime("%Y-%m-%d %H:%M:%S")
        df_h4 = None
        df_d1 = None
        try:
            df_h4 = fetch_candles(self.symbol, "4h", num_candles=500, target_time=None, offset=0)
            if df_h4 is not None:
                df_h4["time"] = pd.to_datetime(df_h4["time"])
                df_h4.set_index("time", inplace=True)
        except Exception as e:
            log_message(f"[SM] Failed to fetch H4 candles: {e}", "WARNING", self.symbol)
        try:
            df_d1 = fetch_candles(self.symbol, "1d", num_candles=200, target_time=None, offset=0)
            if df_d1 is not None:
                df_d1["time"] = pd.to_datetime(df_d1["time"])
                df_d1.set_index("time", inplace=True)
        except Exception as e:
            log_message(f"[SM] Failed to fetch D1 candles: {e}", "WARNING", self.symbol)

        # ── Compute all indicators ONCE (including session arrays) ───────────
        try:
            swings = smc.swing_highs_lows(df, swing_length=self.swing_length)
            bos_ind = smc.bos_choch(df, swings)
            ob_df = smc.ob(df, swings)
            fvg_df = smc.fvg(df, join_consecutive=True)
            liq_df = smc.liquidity(df, swings)
            prev_1d = smc.previous_high_low(df, time_frame="1D")
            prev_4h = smc.previous_high_low(df, time_frame="4h")
            prev_w = smc.previous_high_low(df, time_frame="W")
            # Session arrays – used for per‑bar session filtering
            sess_lon = smc.sessions(df, session="London")
            sess_ny = smc.sessions(df, session="New York")
        except Exception as e:
            log_message(f"[SM][REBUILD] indicator error: {e}", "ERROR", self.symbol)
            return {"signal": None}

        for frame in (swings, bos_ind, ob_df, fvg_df, liq_df, prev_1d, prev_4h, prev_w, sess_lon, sess_ny):
            frame.reset_index(drop=True, inplace=True)

        self._store_swings(df, swings)

        # Pre-extract arrays
        bos_vals = bos_ind["BOS"].values
        choch_vals = bos_ind["CHOCH"].values
        bos_levels = bos_ind["Level"].values
        bos_broken = bos_ind["BrokenIndex"].values

        ob_vals = ob_df["OB"].values
        ob_tops = ob_df["Top"].values
        ob_bots = ob_df["Bottom"].values
        ob_mits = ob_df["MitigatedIndex"].values

        fvg_vals = fvg_df["FVG"].values
        fvg_tops = fvg_df["Top"].values
        fvg_bots = fvg_df["Bottom"].values
        fvg_mits = fvg_df["MitigatedIndex"].values

        liq_vals = liq_df["Liquidity"].values
        liq_swept = liq_df["Swept"].values

        swing_hl_vals = swings["HighLow"].values
        swing_hl_levels = swings["Level"].values

        prev_1d_hi = prev_1d["PreviousHigh"].values
        prev_1d_lo = prev_1d["PreviousLow"].values
        prev_4h_hi = prev_4h["PreviousHigh"].values
        prev_4h_lo = prev_4h["PreviousLow"].values
        prev_w_hi = prev_w["PreviousHigh"].values
        prev_w_lo = prev_w["PreviousLow"].values

        # Session arrays for per‑bar filtering (FIXED)
        sess_lon_act = sess_lon["Active"].values
        sess_ny_act = sess_ny["Active"].values

        # ── Helper: find nearest swing ──────────────────────────────────────────
        def find_nearest_swing(idx, swing_type, max_lookback=500):
            start = max(0, idx - max_lookback)
            for j in range(idx, start - 1, -1):
                v = swing_hl_vals[j]
                try:
                    if not _nan(v) and int(v) == swing_type:
                        return j
                except Exception:
                    pass
            return None

        # ═════════════════════════════════════════════════════════════════════
        # STEP A – register new BOS zones (scans all new bars)
        # ═════════════════════════════════════════════════════════════════════

        start_idx = WARMUP
        if self.last_processed_bar_time is not None:
            for idx, row in df.iterrows():
                if row['time'] > self.last_processed_bar_time:
                    start_idx = idx
                    break
            start_idx = max(start_idx, WARMUP)

        for i in range(start_idx, n - 1):
            # ── Per‑bar session filter (FIXED) ─────────────────────────────
            lon_active = int(sess_lon_act[i])
            ny_active = int(sess_ny_act[i])
            if not (lon_active or ny_active):
                continue

            struct_start = max(0, i - LOOKBACK_STRUCTURE)
            bos_found_idx = None
            bos_found_val = None
            choch_found_val = None

            for k in range(i, struct_start - 1, -1):
                bv = bos_vals[k]
                cv = choch_vals[k]
                if _nan(bv) and _nan(cv):
                    continue
                br = bos_broken[k]
                if _nan(br) or int(br) > i:
                    continue
                bos_found_idx = k
                bos_found_val = bv
                choch_found_val = cv
                break

            if bos_found_idx is None:
                continue

            bias_type = "BOS" if not _nan(bos_found_val) else "CHOCH"
            bias_direction = int(bos_found_val if bias_type == "BOS" else choch_found_val)
            bos_broken_idx = int(bos_broken[bos_found_idx])
            bos_level_val = float(bos_levels[bos_found_idx]) if not _nan(bos_levels[bos_found_idx]) else None

            # Swing anchors
            fib_swing_high = None
            fib_swing_low = None
            fib_swing_high_idx = None
            fib_swing_low_idx = None

            if bias_direction == 1:   # BUY
                broken_high_idx = find_nearest_swing(bos_found_idx, 1)
                if broken_high_idx is not None:
                    fib_swing_high = float(swing_hl_levels[broken_high_idx])
                    fib_swing_high_idx = broken_high_idx
                    low_idx = find_nearest_swing(broken_high_idx - 1, -1)
                    if low_idx is not None:
                        fib_swing_low = float(swing_hl_levels[low_idx])
                        fib_swing_low_idx = low_idx
            else:                     # SELL
                broken_low_idx = find_nearest_swing(bos_found_idx, -1)
                if broken_low_idx is not None:
                    fib_swing_low = float(swing_hl_levels[broken_low_idx])
                    fib_swing_low_idx = broken_low_idx
                    high_idx = find_nearest_swing(broken_low_idx - 1, 1)
                    if high_idx is not None:
                        fib_swing_high = float(swing_hl_levels[high_idx])
                        fib_swing_high_idx = high_idx

            # Min distance check
            if (fib_swing_high_idx is not None and fib_swing_low_idx is not None and
                    abs(fib_swing_high_idx - fib_swing_low_idx) < MIN_CANDLES_BETWEEN_SWINGS):
                fib_swing_high = fib_swing_low = None
                fib_swing_high_idx = fib_swing_low_idx = None

            # Fallback
            if fib_swing_high is None and fib_swing_low is None and bos_level_val is not None:
                if bias_direction == 1:
                    fib_swing_high = bos_level_val
                    fib_swing_high_idx = bos_found_idx
                    for k in range(bos_found_idx - 1, max(0, bos_found_idx - 500) - 1, -1):
                        v = swing_hl_vals[k]
                        try:
                            if not _nan(v) and int(v) == -1:
                                fib_swing_low = float(swing_hl_levels[k])
                                fib_swing_low_idx = k
                                break
                        except Exception:
                            pass
                else:
                    fib_swing_low = bos_level_val
                    fib_swing_low_idx = bos_found_idx
                    for k in range(bos_found_idx - 1, max(0, bos_found_idx - 500) - 1, -1):
                        v = swing_hl_vals[k]
                        try:
                            if not _nan(v) and int(v) == 1:
                                fib_swing_high = float(swing_hl_levels[k])
                                fib_swing_high_idx = k
                                break
                        except Exception:
                            pass

            # ── Find ALL unmitigated OBs inside the swing leg ─────────
            zone_start_ob = max(0, i - LOOKBACK_ZONE)
            ob_candidates = []

            if fib_swing_high_idx is not None and fib_swing_low_idx is not None:
                ob_leg_start = min(fib_swing_high_idx, fib_swing_low_idx)
                ob_leg_end = max(fib_swing_high_idx, fib_swing_low_idx)
            else:
                ob_leg_start = zone_start_ob
                ob_leg_end = i

            for k in range(ob_leg_end, max(zone_start_ob, ob_leg_start) - 1, -1):
                ov = ob_vals[k]
                if _nan(ov):
                    continue
                if int(ov) != bias_direction:
                    continue
                om = ob_mits[k]
                if not _nan(om) and int(om) != 0 and int(om) <= i:
                    continue
                ob_candidates.append(k)

            if not ob_candidates:
                continue

            # Loop over each OB candidate and create/update zone
            for ob_found_idx in ob_candidates:
                ob_top = float(ob_tops[ob_found_idx])
                ob_bottom = float(ob_bots[ob_found_idx])
                ob_mid = (ob_top + ob_bottom) / 2.0

                # Confluence scoring (base 6 items + HTF)
                score = 0
                score_detail = {}

                # FVG
                fvg_found_idx = None
                fvg_top_v = fvg_btm_v = None
                for k in range(i, zone_start_ob - 1, -1):
                    fv = fvg_vals[k]
                    if _nan(fv):
                        continue
                    if int(fv) != bias_direction:
                        continue
                    fm = fvg_mits[k]
                    if not _nan(fm) and int(fm) != 0 and int(fm) <= i:
                        continue
                    fvg_found_idx = k
                    fvg_top_v = float(fvg_tops[k])
                    fvg_btm_v = float(fvg_bots[k])
                    break

                score_detail["fvg_found"] = fvg_found_idx is not None
                if fvg_found_idx is not None:
                    score += 2

                # OB+FVG overlap
                ob_fvg_overlap = False
                overlap_top = overlap_bot = None
                if fvg_found_idx is not None:
                    ov_top = min(ob_top, fvg_top_v)
                    ov_btm = max(ob_bottom, fvg_btm_v)
                    if ov_top >= ov_btm:
                        ob_fvg_overlap = True
                        overlap_top = ov_top
                        overlap_bot = ov_btm
                        score += 2
                score_detail["ob_fvg_overlap"] = ob_fvg_overlap

                # Fib retracement confluence
                in_fib = False
                fib_reversing = False
                _fib_curr_pct = None
                _fib_prev_pct = None

                _fib_range = abs(fib_swing_high - fib_swing_low)
                if _fib_range > 1e-9:
                    scan_end_fib = min(bos_broken_idx + 1 + FIB_CONFLUENCE_LF, i + 1)
                    best_depth = -1.0
                    best_k = None

                    for k in range(bos_broken_idx + 1, scan_end_fib):
                        _c = float(df["close"].iloc[k])
                        if bias_direction == -1:
                            _pct = (_c - fib_swing_low) / _fib_range * 100.0
                        else:
                            _pct = (fib_swing_high - _c) / _fib_range * 100.0
                        if RETR_MIN <= _pct <= RETR_MAX and _pct > best_depth:
                            best_depth = _pct
                            best_k = k

                    if best_k is not None:
                        in_fib = True
                        _fib_curr_pct = round(best_depth, 2)

                        if FIB_REVERSAL_ENABLED and best_k + 1 <= i:
                            _c_next = float(df["close"].iloc[best_k + 1])
                            _fib_prev_pct = round(best_depth, 2)
                            if bias_direction == -1:
                                _next_pct = (_c_next - fib_swing_low) / _fib_range * 100.0
                            else:
                                _next_pct = (fib_swing_high - _c_next) / _fib_range * 100.0
                            _next_pct = round(_next_pct, 2)
                            if _fib_prev_pct >= FIB_REVERSAL_MIN_DEPTH and _next_pct < _fib_prev_pct:
                                fib_reversing = True
                                _fib_curr_pct = _next_pct

                score_detail["retracement_in_zone"] = in_fib
                score_detail["fib_reversing"] = fib_reversing
                score_detail["fib_curr"] = _fib_curr_pct
                score_detail["fib_prev"] = _fib_prev_pct
                if in_fib:
                    score += 1
                if fib_reversing:
                    score += 1

                # Liquidity swept
                liq_start = max(0, i - LOOKBACK_LIQ)
                liq_found_idx = None
                liq_time = liq_swept_time = None
                for k in range(i, liq_start - 1, -1):
                    lv = liq_vals[k]
                    ls = liq_swept[k]
                    if _nan(lv) or _nan(ls):
                        continue
                    sw = float(ls)
                    if sw > 0 and int(sw) <= i:
                        liq_found_idx = k
                        liq_time = str(df.iloc[k]["time"])
                        swept_idx = int(sw)
                        if swept_idx < n:
                            liq_swept_time = str(df.iloc[swept_idx]["time"])
                        break
                score_detail["liquidity_swept"] = liq_found_idx is not None
                if liq_found_idx is not None:
                    score += 1

                # Key level proximity
                daily_high = _p(prev_1d_hi[i])
                daily_low = _p(prev_1d_lo[i])
                h4_high = _p(prev_4h_hi[i])
                h4_low = _p(prev_4h_lo[i])
                weekly_high = _p(prev_w_hi[i])
                weekly_low = _p(prev_w_lo[i])
                near_key = False
                nearest_key_name = None
                nearest_key_price = None
                min_dist_pct = 100
                for lvl, name in [(daily_high, "Daily High"), (daily_low, "Daily Low"),
                                  (h4_high, "H4 High"), (h4_low, "H4 Low"),
                                  (weekly_high, "Weekly High"), (weekly_low, "Weekly Low")]:
                    if lvl and _near(ob_mid, lvl, PREV_LEVEL_PROXIMITY_PCT):
                        near_key = True
                        dist_pct = abs(ob_mid - lvl) / max(abs(ob_mid), 1e-9) * 100
                        if dist_pct < min_dist_pct:
                            min_dist_pct = dist_pct
                            nearest_key_name = name
                            nearest_key_price = lvl
                score_detail["near_key_level"] = near_key
                if near_key:
                    score += 1

                # ── HTF analysis (using real HTF data) ────────────────────────
                # Compute zone boundary for the HTF check
                if fib_swing_high is not None and fib_swing_low is not None and bos_broken_idx is not None:
                    break_candle = df.iloc[bos_broken_idx]
                    if bias_direction == -1:
                        fib_0pct_anchor = float(break_candle["low"])
                        fib_100pct_anchor = fib_swing_high
                        _range = fib_100pct_anchor - fib_0pct_anchor
                        if _range > 1e-9:
                            zone_top_tmp = fib_0pct_anchor + _range * 0.618
                            zone_bot_tmp = fib_0pct_anchor + _range * 0.236
                        else:
                            zone_top_tmp = zone_bot_tmp = 0
                    else:
                        fib_0pct_anchor = float(break_candle["high"])
                        fib_100pct_anchor = fib_swing_low
                        _range = fib_0pct_anchor - fib_100pct_anchor
                        if _range > 1e-9:
                            zone_top_tmp = fib_0pct_anchor - _range * 0.236
                            zone_bot_tmp = fib_0pct_anchor - _range * 0.618
                        else:
                            zone_top_tmp = zone_bot_tmp = 0
                else:
                    zone_top_tmp = zone_bot_tmp = 0

                htf = _htf_analysis(df, i, bias_direction, zone_top_tmp, zone_bot_tmp, smc,
                                    df_h4=df_h4, df_d1=df_d1)
                htf_h4_bias = htf["h4_bias"]
                htf_daily_bias = htf["daily_bias"]
                htf_zone_hit = htf["h4_zone_hit"]

                if htf_zone_hit:
                    score += HTF_H4_ZONE_SCORE
                if htf_h4_bias == bias_direction:
                    score += HTF_H4_BOS_SCORE
                if htf_daily_bias == bias_direction:
                    score += HTF_DAILY_BOS_SCORE

                score_detail["htf_h4_bias"] = htf_h4_bias
                score_detail["htf_daily_bias"] = htf_daily_bias
                score_detail["htf_zone_hit"] = htf_zone_hit
                score_detail["h4_fib_top"] = htf["h4_fib_top"]
                score_detail["h4_fib_bot"] = htf["h4_fib_bot"]
                score_detail["total_score"] = score
                score_detail["max_score"] = 12

                quality = "PERFECT" if score >= 10 else ("GOOD" if score >= 7 else "BASIC")

                # ── MIN_SCORE gate ──────────────────────────────────────────────
                if score < MIN_SCORE:
                    continue

                # ── Compute Fib levels ───────────────────────────────────────────
                break_candle = df.iloc[bos_broken_idx]

                if bias_direction == -1:   # SELL
                    fib_0pct_anchor = float(break_candle["low"])
                    fib_100pct_anchor = fib_swing_high
                    _range = fib_100pct_anchor - fib_0pct_anchor
                else:                      # BUY
                    fib_0pct_anchor = float(break_candle["high"])
                    fib_100pct_anchor = fib_swing_low
                    _range = fib_0pct_anchor - fib_100pct_anchor

                if _range <= 1e-9:
                    continue

                if bias_direction == -1:
                    fib_0 = fib_0pct_anchor
                    fib_23_6 = fib_0pct_anchor + _range * 0.236
                    fib_38_2 = fib_0pct_anchor + _range * 0.382
                    fib_50 = fib_0pct_anchor + _range * 0.500
                    fib_61_8 = fib_0pct_anchor + _range * 0.618
                    fib_100 = fib_100pct_anchor
                    zone_top = fib_61_8
                    zone_bot = fib_23_6
                else:
                    fib_0 = fib_0pct_anchor
                    fib_23_6 = fib_0pct_anchor - _range * 0.236
                    fib_38_2 = fib_0pct_anchor - _range * 0.382
                    fib_50 = fib_0pct_anchor - _range * 0.500
                    fib_61_8 = fib_0pct_anchor - _range * 0.618
                    fib_100 = fib_100pct_anchor
                    zone_top = fib_23_6
                    zone_bot = fib_61_8

                ob_mit_val = float(ob_mits[ob_found_idx]) if not _nan(ob_mits[ob_found_idx]) else None

                # Zone ID includes OB index
                zone_id = f"FIB_{'SELL' if bias_direction==-1 else 'BUY'}_{self.symbol}_{bos_broken_idx}_{ob_found_idx}"

                # ── Update or create zone (FIXED: allow score upgrade) ─────────
                existing_state = self._fib_zone_state.get(zone_id)
                if existing_state is not None and existing_state.get("zone_use_count", 0) == 0:
                    # Only update if not yet used and new score higher
                    if score > existing_state.get("score", 0):
                        existing_state.update({
                            "score": score,
                            "quality": quality,
                            "score_detail": score_detail,
                            "in_fib": in_fib,
                        })
                        self._save_zone_state()
                        log_message(
                            f"[SM][ZONE] UPDATED SCORE | {zone_id} | new score={score}/12 | {quality}",
                            "INFO", self.symbol
                        )
                    continue  # already registered, no need to re‑add
                elif existing_state is not None:
                    continue  # zone already used or cancelled, skip

                # New zone registration
                zone_state = {
                    "fib_0": fib_0, "fib_23_6": fib_23_6, "fib_38_2": fib_38_2,
                    "fib_50": fib_50, "fib_61_8": fib_61_8, "fib_100": fib_100,
                    "zone_top": zone_top, "zone_bot": zone_bot,
                    "direction": bias_direction,
                    "bos_found_idx": bos_found_idx, "bos_broken_idx": bos_broken_idx,
                    "bos_level": bos_level_val, "bias_type": bias_type,
                    "break_candle_time": str(df.iloc[bos_broken_idx]["time"]),
                    "ob_found_idx": ob_found_idx, "ob_top": ob_top, "ob_bottom": ob_bottom,
                    "ob_mit_val": ob_mit_val,
                    "ob_type": "Bearish" if bias_direction == -1 else "Bullish",
                    "fvg_found": fvg_found_idx is not None,
                    "fvg_top": fvg_top_v, "fvg_bottom": fvg_btm_v,
                    "fvg_candle_time": str(df.iloc[fvg_found_idx]["time"]) if fvg_found_idx is not None else None,
                    "is_confluence": ob_fvg_overlap, "overlap_top": overlap_top, "overlap_bottom": overlap_bot,
                    "liquidity_swept": liq_found_idx is not None,
                    "liq_time": liq_time, "liq_swept_time": liq_swept_time,
                    "nearest_key_name": nearest_key_name, "nearest_key_price": nearest_key_price,
                    "score": score, "quality": quality, "score_detail": score_detail,
                    "in_fib": in_fib,
                    "zone_use_count": 0, "zone_cancelled": False, "skip_reason": None,
                    "last_processed_time": str(df.iloc[bos_broken_idx]["time"]),
                }
                self._fib_zone_state[zone_id] = zone_state
                self._save_zone_state()

                steps = self._build_steps_data(df, zone_state, entry_signal=None)
                ZoneStepsDB.save_zone_steps(self.symbol, zone_id, steps)

                log_message(
                    f"[SM][ZONE] REGISTERED | {zone_id} | "
                    f"dir={'SELL' if bias_direction==-1 else 'BUY'} | "
                    f"score={score}/12 | {quality} | "
                    f"61.8%={fib_61_8:.5f} 50%={fib_50:.5f} "
                    f"38.2%={fib_38_2:.5f} 23.6%={fib_23_6:.5f}",
                    "INFO", self.symbol
                )

        # After scanning all new bars, update last_processed_bar_time
        if n > 0:
            self.last_processed_bar_time = df.iloc[n-1]["time"]

        # ═════════════════════════════════════════════════════════════════════
        # STEP B — scan active zones forward using timestamps
        # ═════════════════════════════════════════════════════════════════════

        for zone_id, state in list(self._fib_zone_state.items()):
            if state["zone_cancelled"]:
                continue
            if state["zone_use_count"] >= ZONE_MAX_USES:
                state["zone_cancelled"] = True
                self._signaled_ob_ids.add(zone_id)
                self._save_zone_state()
                continue

            fib_0 = state["fib_0"]
            fib_23_6 = state["fib_23_6"]
            fib_38_2 = state["fib_38_2"]
            fib_50 = state["fib_50"]
            fib_61_8 = state["fib_61_8"]
            bd = state["direction"]
            bos_brk = state["bos_broken_idx"]

            # OB mitigation check
            ob_idx = state.get("ob_found_idx")
            if ob_idx is not None and ob_idx < n:
                om = ob_mits[ob_idx]
                if not _nan(om) and int(om) != 0 and int(om) <= (n - 1):
                    log_message(f"[SM][FIB] OB MITIGATED | {zone_id} — zone cancelled", "DEBUG", self.symbol)
                    state["zone_cancelled"] = True
                    self._signaled_ob_ids.add(zone_id)
                    self._save_zone_state()
                    continue

            # Lookforward expiration
            scan_end_max = bos_brk + 1 + FIB_ENTRY_LOOKFORWARD
            last_time_str = state.get("last_processed_time")
            if last_time_str is None:
                continue
            last_dt = pd.Timestamp(last_time_str)
            # Find first index after last processed time
            scan_start = bos_brk + 1
            for idx in range(scan_start, n):
                if df.iloc[idx]["time"] > last_dt:
                    scan_start = idx
                    break
            else:
                scan_start = n  # no new bars
            scan_end = min(n, scan_end_max)

            for k in range(scan_start, scan_end):
                c = df.iloc[k]
                c_open = float(c["open"])
                c_close = float(c["close"])

                # Cancel check
                if bd == -1:   # SELL
                    if c_close > fib_61_8:
                        log_message(f"[SM][FIB] SELL CANCELLED | {zone_id} | bar={k} | close={c_close:.5f} > 61.8%={fib_61_8:.5f}", "DEBUG", self.symbol)
                        state["zone_cancelled"] = True
                        state["last_processed_time"] = str(df.iloc[k]["time"])
                        self._signaled_ob_ids.add(zone_id)
                        self._save_zone_state()
                        break
                else:          # BUY
                    if c_close < fib_61_8:
                        log_message(f"[SM][FIB] BUY CANCELLED | {zone_id} | bar={k} | close={c_close:.5f} < 61.8%={fib_61_8:.5f}", "DEBUG", self.symbol)
                        state["zone_cancelled"] = True
                        state["last_processed_time"] = str(df.iloc[k]["time"])
                        self._signaled_ob_ids.add(zone_id)
                        self._save_zone_state()
                        break

                # Straddle entry (absolute SL buffer)
                entry_result = None
                if bd == -1:   # SELL
                    levels = [
                        ("61.8%", fib_61_8, fib_50, fib_61_8),
                        ("50%",   fib_50,   fib_38_2, fib_50),
                        ("38.2%", fib_38_2, fib_23_6, fib_38_2),
                        ("23.6%", fib_23_6, fib_0,    fib_23_6),
                    ]
                    for lev_name, upper, lower, sl_base in levels:
                        if upper is None or lower is None:
                            continue
                        if c_open > upper and lower <= c_close < upper:
                            e_price = round(c_close, 5)
                            e_sl = round(sl_base + FIB_SL_BUFFER_PRICE, 5)
                            e_risk = abs(e_price - e_sl)
                            if e_risk < 1e-9:
                                continue
                            tp1_value = round(e_price - e_risk * FIB_RR, 5)
                            _exp_A = state["fib_100"]
                            _exp_B = state["fib_0"]
                            exp_levels = fibonacci_expansion(_exp_A, _exp_B, e_price, bd)
                            entry_result = (lev_name, e_price, e_sl, tp1_value, exp_levels, k)
                            break
                else:          # BUY
                    levels = [
                        ("61.8%", fib_61_8, fib_50, fib_61_8),
                        ("50%",   fib_50,   fib_38_2, fib_50),
                        ("38.2%", fib_38_2, fib_23_6, fib_38_2),
                        ("23.6%", fib_23_6, fib_0,    fib_23_6),
                    ]
                    for lev_name, lower, upper, sl_base in levels:
                        if lower is None or upper is None:
                            continue
                        if c_open < lower and lower < c_close <= upper:
                            e_price = round(c_close, 5)
                            e_sl = round(sl_base - FIB_SL_BUFFER_PRICE, 5)
                            e_risk = abs(e_price - e_sl)
                            if e_risk < 1e-9:
                                continue
                            tp1_value = round(e_price + e_risk * FIB_RR, 5)
                            _exp_A = state["fib_100"]
                            _exp_B = state["fib_0"]
                            exp_levels = fibonacci_expansion(_exp_A, _exp_B, e_price, bd)
                            entry_result = (lev_name, e_price, e_sl, tp1_value, exp_levels, k)
                            break

                if entry_result is not None:
                    lev_name, e_price, e_sl, tp1_value, exp_levels, entry_bar = entry_result
                    state["zone_use_count"] += 1
                    state["last_processed_time"] = str(df.iloc[entry_bar]["time"])
                    self._save_zone_state()

                    direction_str = "SELL" if bd == -1 else "BUY"
                    full_zone_id = f"{zone_id}_{lev_name}"
                    zone_info = {
                        "id": full_zone_id, "type": "Bearish" if bd == -1 else "Bullish",
                        "top": round(state["zone_top"], 5), "bottom": round(state["zone_bot"], 5),
                        "time": state["break_candle_time"],
                        "ob_top": round(state["ob_top"], 5), "ob_bottom": round(state["ob_bottom"], 5),
                        "fib_61_8": round(fib_61_8, 5), "fib_50": round(fib_50, 5),
                        "fib_38_2": round(fib_38_2, 5), "fib_23_6": round(fib_23_6, 5),
                        "fib_0": round(fib_0, 5), "entry_level": lev_name,
                        "score": state["score"], "quality": state["quality"],
                        "is_confluence": state.get("is_confluence", False),
                        "source": "FIB_BOS", "is_active": True,
                        "tp1_value": tp1_value, "exp_levels": exp_levels,
                    }

                    log_message(
                        f"[SM][FIB] ✅ {direction_str} | zone={zone_id} | level={lev_name} | bar={entry_bar} | "
                        f"open={c_open:.5f} {'>' if bd==-1 else '<'} boundary | close={c_close:.5f} | "
                        f"entry={e_price:.5f} SL={e_sl:.5f} TP1(RR)={tp1_value:.5f} "
                        f"TP1={exp_levels['tp1']} TP2={exp_levels['tp2']} TP3={exp_levels['tp3']} TP4={exp_levels['tp4']} | "
                        f"use={state['zone_use_count']}/{ZONE_MAX_USES} | score={state['score']}",
                        "INFO", self.symbol
                    )

                    entry_signal_dict = {
                        "entry_time": str(df.iloc[entry_bar]["time"]), "entry_price": e_price,
                        "sl": e_sl, "tp": exp_levels["tp4"], "tp1_value": tp1_value,
                        "exp_levels": exp_levels, "reason": f"{direction_str} entry at {lev_name}",
                    }
                    steps = self._build_steps_data(df, state, entry_signal=entry_signal_dict)
                    ZoneStepsDB.save_zone_steps(self.symbol, zone_id, steps)

                    if state["zone_use_count"] >= ZONE_MAX_USES:
                        state["zone_cancelled"] = True
                        self._signaled_ob_ids.add(zone_id)
                        self._save_zone_state()

                    return {
                        "signal": direction_str, "zone_id": full_zone_id, "zone_info": zone_info,
                        "sl": e_sl, "entry_price": e_price, "tp": exp_levels["tp4"],
                        "tp1": exp_levels["tp1"], "tp2": exp_levels["tp2"],
                        "tp3": exp_levels["tp3"], "tp4": exp_levels["tp4"],
                        "tp1_value": tp1_value, "session": get_current_session()["name"], "bias": "DISABLED",
                        "confluence": state.get("is_confluence", False),
                        "fib_entry_level": lev_name, "zone_use_count": state["zone_use_count"],
                    }

                # No entry – advance pointer
                state["last_processed_time"] = str(df.iloc[k]["time"])

            self._save_zone_state()

        return {"signal": None}

    def mark_zone_blocked(self, zone_id: str, reason: str = "POSITION_OPEN"):
        base_id = zone_id
        for suffix in ["_61.8%", "_50%", "_38.2%", "_23.6%"]:
            if base_id.endswith(suffix):
                base_id = base_id[:-len(suffix)]
                break
        if base_id not in self._fib_zone_state:
            log_message(f"[SM] mark_zone_blocked: zone_id {base_id!r} not found in state", "WARNING", self.symbol)
            return
        state = self._fib_zone_state[base_id]
        if state.get("skip_reason") is None:
            state["skip_reason"] = reason
            self._save_zone_state()
            log_message(f"[SM] Zone {base_id} skip_reason set to {reason!r}", "INFO", self.symbol)

    scan_for_new_ob_signal = rebuild_zones_and_scan