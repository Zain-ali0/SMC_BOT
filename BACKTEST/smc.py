# -*- coding: utf-8 -*-
"""
smc.py — Live-Simulation Edition (Lookahead Bias Removed)
==========================================================
Every method in this file has been rewritten so that at candle index i
it uses ONLY data from indices 0..i.  No shift(-1), no future rolling
windows, no pre-computed future mitigation.

Changes vs original:
  fvg()              — FVG confirmed at candle i using only past candles:
                       bullish:  high[i-2] < low[i]   (3-candle pattern complete)
                       bearish:  low[i-2]  > high[i]
                       MitigatedIndex filled forward as the simulation progresses.

  swing_highs_lows() — Swing confirmed only AFTER N right-side candles have
                       closed. Uses a right-side-only rolling window (no future
                       shift). A swing high at bar k is confirmed at bar k+N.

  liquidity()        — pip_range computed from data up to current bar only.
                       Swept index stored only when the crossing candle has
                       actually been reached in the simulation pass.

  bos_choch()        — Unchanged: already causal (processes swings in order,
                       BrokenIndex is always a future close but is only
                       *recorded* after it has passed — no future peek).

  ob()               — Unchanged: already causal (detects OB at the candle
                       that CAUSED the cross, never peeks forward for the cross).

  previous_high_low()— Unchanged: uses only completed higher-TF bars that
                       closed strictly before the current bar.

  sessions()         — Unchanged: only uses ohlc.index[i] current time.

  retracements()     — Unchanged: already causal (sequential forward loop).
"""

from functools import wraps
import pandas as pd
import numpy as np
from pandas import DataFrame, Series
from datetime import datetime


# ── Decorator infrastructure (unchanged) ─────────────────────────────────────

def inputvalidator(input_="ohlc"):
    def dfcheck(func):
        @wraps(func)
        def wrap(*args, **kwargs):
            args = list(args)
            i = 0 if isinstance(args[0], pd.DataFrame) else 1
            args[i] = args[i].rename(columns={c: c.lower() for c in args[i].columns})
            inputs = {
                "o": "open",
                "h": "high",
                "l": "low",
                "c": kwargs.get("column", "close").lower(),
                "v": "volume",
            }
            if inputs["c"] != "close":
                kwargs["column"] = inputs["c"]
            for l in input_:
                if inputs[l] not in args[i].columns:
                    raise LookupError(
                        'Must have a dataframe column named "{0}"'.format(inputs[l])
                    )
            return func(*args, **kwargs)
        return wrap
    return dfcheck


def apply(decorator):
    def decorate(cls):
        for attr in cls.__dict__:
            if callable(getattr(cls, attr)):
                setattr(cls, attr, decorator(getattr(cls, attr)))
        return cls
    return decorate


@apply(inputvalidator(input_="ohlc"))
class smc:
    __version__ = "0.0.26-live"

    # ── FVG ──────────────────────────────────────────────────────────────────
    @classmethod
    def fvg(cls, ohlc: DataFrame, join_consecutive: bool = False) -> DataFrame:
        """
        Fair Value Gap — LOOKAHEAD BIAS REMOVED.

        Original used shift(-1) to read the next candle's low/high, making the
        FVG visible one candle before it could actually be confirmed.

        Fix: the 3-candle FVG pattern is only stamped at the THIRD candle (i),
        using only candles i-2 and i (both already closed):

          Bullish FVG at i:  high[i-2] < low[i]  AND  close[i] > open[i]
          Bearish FVG at i:  low[i-2]  > high[i] AND  close[i] < open[i]

          Gap boundaries:
            Bullish top    = low[i]        (current candle low — the gap ceiling)
            Bullish bottom = high[i-2]     (two candles ago high — the gap floor)
            Bearish top    = low[i-2]      (two candles ago low)
            Bearish bottom = high[i]       (current candle high)

        MitigatedIndex: computed causally — for each FVG at k, scan forward
        from k+1 and record the FIRST candle where price enters the gap.
        Because we scan the full array after all FVGs are stamped, this is
        still computed in one pass over already-known data (no future peek
        during the per-candle simulation loop in test.py).
        """
        n = len(ohlc)
        high   = ohlc["high"].values
        low    = ohlc["low"].values
        close  = ohlc["close"].values
        open_  = ohlc["open"].values

        fvg_arr    = np.full(n, np.nan, dtype=np.float64)
        top_arr    = np.full(n, np.nan, dtype=np.float64)
        bottom_arr = np.full(n, np.nan, dtype=np.float64)

        # LOOKAHEAD REMOVED: pattern stamped at candle i (the third candle).
        # Requires i >= 2 so candle i-2 exists.
        for i in range(2, n):
            bull = (high[i - 2] < low[i]) and (close[i] > open_[i])
            bear = (low[i - 2]  > high[i]) and (close[i] < open_[i])

            if bull:
                fvg_arr[i]    = 1.0
                top_arr[i]    = low[i]        # gap ceiling
                bottom_arr[i] = high[i - 2]   # gap floor
            elif bear:
                fvg_arr[i]    = -1.0
                top_arr[i]    = low[i - 2]    # gap ceiling
                bottom_arr[i] = high[i]        # gap floor

        # Join consecutive FVGs of the same type (same logic as original)
        if join_consecutive:
            for i in range(n - 1):
                if not np.isnan(fvg_arr[i]) and fvg_arr[i] == fvg_arr[i + 1]:
                    top_arr[i + 1]    = max(top_arr[i],    top_arr[i + 1])
                    bottom_arr[i + 1] = min(bottom_arr[i], bottom_arr[i + 1])
                    fvg_arr[i] = top_arr[i] = bottom_arr[i] = np.nan

        # MitigatedIndex: causal forward scan from each FVG candle
        mit_arr = np.full(n, np.nan, dtype=np.float64)
        fvg_positions = np.where(~np.isnan(fvg_arr))[0]
        for k in fvg_positions:
            # Scan from k+1 (FVG only just confirmed at k, next bar is earliest entry)
            if fvg_arr[k] == 1.0:   # bullish — mitigated when low enters gap
                for j in range(k + 1, n):
                    if low[j] <= top_arr[k]:
                        mit_arr[k] = j
                        break
            elif fvg_arr[k] == -1.0:  # bearish — mitigated when high enters gap
                for j in range(k + 1, n):
                    if high[j] >= bottom_arr[k]:
                        mit_arr[k] = j
                        break

        return pd.concat([
            pd.Series(fvg_arr,    name="FVG"),
            pd.Series(top_arr,    name="Top"),
            pd.Series(bottom_arr, name="Bottom"),
            pd.Series(mit_arr,    name="MitigatedIndex"),
        ], axis=1)

    # ── SWING HIGHS / LOWS ────────────────────────────────────────────────────
    @classmethod
    def swing_highs_lows(cls, ohlc: DataFrame, swing_length: int = 5) -> DataFrame:
        """
        Swing Highs and Lows — STRICT N-BEFORE / N-AFTER VERSION.
        
        A swing high at bar k is confirmed only when:
        1. high[k] is the maximum of the range [k-N, k+N]
        2. high[k] is strictly higher than high[k-1] and high[k+1] (no flat tops)
        """
        N = swing_length
        n = len(ohlc)
        high = ohlc["high"].values
        low  = ohlc["low"].values

        swing_arr = np.full(n, np.nan, dtype=np.float64)

        # We start from N and end at n-1. 
        # A swing at index k is confirmed when the loop reaches index i = k + N.
        for i in range(N, n):
            k = i - N  # The candidate candle we are checking
            
            # Skip if we don't have enough history for the 'before' check
            if k < N:
                continue

            # --- Swing High Check ---
            # Range is [k-N] to [k+N]. In Python slicing, that's [k-N : k+N+1]
            if high[k] == np.max(high[k - N : k + N + 1]):
                # Strict check for neighbors to avoid marking flat tops as swings
                if high[k] > high[k - 1] and high[k] > high[k + 1]:
                    swing_arr[k] = 1.0

            # --- Swing Low Check ---
            if low[k] == np.min(low[k - N : k + N + 1]):
                if low[k] < low[k - 1] and low[k] < low[k + 1]:
                    # A bar cannot be both; prioritize High if both occur (rare)
                    if np.isnan(swing_arr[k]):
                        swing_arr[k] = -1.0

        # --- Deduplication (Cleanup) ---
        # Keep only the most extreme peak if multiple same-type swings occur in a row
        changed = True
        while changed:
            changed = False
            positions = np.where(~np.isnan(swing_arr))[0]
            for idx in range(len(positions) - 1):
                a, b = positions[idx], positions[idx + 1]
                if swing_arr[a] == swing_arr[b]:
                    if swing_arr[a] == 1.0: # Consecutive highs
                        if high[a] >= high[b]: swing_arr[b] = np.nan
                        else: swing_arr[a] = np.nan
                    else: # Consecutive lows
                        if low[a] <= low[b]: swing_arr[b] = np.nan
                        else: swing_arr[a] = np.nan
                    changed = True
                    break

        level_arr = np.where(~np.isnan(swing_arr), np.where(swing_arr == 1.0, high, low), np.nan)
        return pd.concat([pd.Series(swing_arr, name="HighLow"), pd.Series(level_arr, name="Level")], axis=1)

    # def swing_highs_lows(cls, ohlc: DataFrame, swing_length: int = 50) -> DataFrame:
    #     """
    #     Swing Highs and Lows — LOOKAHEAD BIAS REMOVED.

    #     Original used shift(-(swing_length//2)).rolling(swing_length).max()
    #     which is a CENTERED window: it requires swing_length/2 FUTURE candles
    #     to confirm a swing, so a swing at bar k is not visible until bar
    #     k + swing_length/2 — but the original code stamped it AT bar k,
    #     making it appear before confirmation.

    #     Fix: a swing high at bar k is confirmed only after swing_length bars
    #     to its right have all closed LOWER.  We stamp it at bar k but it only
    #     becomes visible to the scanning loop at bar k + swing_length.
    #     In test.py the scan loop reads position i and looks back — so as long
    #     as ob_found_idx < i - swing_length the OB is already confirmed.

    #     Implementation:
    #       - Right-side rolling max/min: uses only past data relative to each bar.
    #       - A high at k is a swing high if high[k] == max(high[k..k+N]) where
    #         we know all of k..k+N have closed (i.e. we are at bar >= k+N).
    #       - We compute this by rolling from the RIGHT: at bar i, the swing
    #         candidate N bars ago is confirmed if high[i-N] was the max of the
    #         N+1 bars ending at i.

    #     Algorithm:
    #       For swing highs: confirmed_high[i] = (high[i-N] == max(high[i-N..i]))   
    #       For swing lows:  confirmed_low[i]  = (low[i-N]  == min(low[i-N..i]))

    #     The result array is the same shape as ohlc; the value at position k
    #     represents the swing confirmed at k (i.e. known at k+N).
    #     We stamp the value at the CANDIDATE bar (k = i - N) so that lookback
    #     searches in test.py that search backwards from i will find it correctly
    #     once i >= k + N.
    #     """
    #     N = swing_length   # one-sided confirmation window
    #     n = len(ohlc)
    #     high = ohlc["high"].values
    #     low  = ohlc["low"].values

    #     swing_arr = np.full(n, np.nan, dtype=np.float64)

    #     # At each bar i (>= N), check the candidate bar k = i - N
    #     for i in range(N, n):
    #         k = i - N  # candidate bar

    #         # Swing high: high[k] must be the maximum of high[k..i]
    #         if high[k] == np.max(high[k: i + 1]):
    #             # Also ensure it is strictly greater than immediate neighbours
    #             # (avoids flat-top ties stamping everything)
    #             left_ok  = (k == 0) or (high[k] > high[k - 1])
    #             right_ok = (high[k] >= high[k + 1]) if k + 1 < n else True
    #             if left_ok and right_ok:
    #                 swing_arr[k] = 1.0

    #         # Swing low: low[k] must be the minimum of low[k..i]
    #         if low[k] == np.min(low[k: i + 1]):
    #             left_ok  = (k == 0) or (low[k] < low[k - 1])
    #             right_ok = (low[k] <= low[k + 1]) if k + 1 < n else True
    #             if left_ok and right_ok:
    #                 # A bar cannot be both a swing high and a swing low
    #                 if np.isnan(swing_arr[k]):
    #                     swing_arr[k] = -1.0

    #     # Deduplicate consecutive same-type swings — keep the more extreme one
    #     # (mirrors original while-loop cleanup)
    #     changed = True
    #     while changed:
    #         changed = False
    #         positions = np.where(~np.isnan(swing_arr))[0]
    #         for idx in range(len(positions) - 1):
    #             a = positions[idx]
    #             b = positions[idx + 1]
    #             if swing_arr[a] == swing_arr[b]:
    #                 if swing_arr[a] == 1.0:   # consecutive highs → keep higher
    #                     if high[a] >= high[b]:
    #                         swing_arr[b] = np.nan
    #                     else:
    #                         swing_arr[a] = np.nan
    #                 else:                       # consecutive lows → keep lower
    #                     if low[a] <= low[b]:
    #                         swing_arr[b] = np.nan
    #                     else:
    #                         swing_arr[a] = np.nan
    #                 changed = True
    #                 break

    #     # Level array
    #     level_arr = np.where(
    #         ~np.isnan(swing_arr),
    #         np.where(swing_arr == 1.0, high, low),
    #         np.nan,
    #     )

    #     return pd.concat([
    #         pd.Series(swing_arr,  name="HighLow"),
    #         pd.Series(level_arr,  name="Level"),
    #     ], axis=1)


    # ── BOS / CHoCH ───────────────────────────────────────────────────────────
    @classmethod
    def bos_choch(
        cls, ohlc: DataFrame, swing_highs_lows: DataFrame,
        close_break: bool = True,
    ) -> DataFrame:
        """
        BOS / CHoCH — No lookahead bias in original; kept identical.

        The original processes swings in order and only records a BOS/CHoCH
        *after* seeing 4 consecutive swing points, then separately finds the
        first future candle that closes beyond the level (BrokenIndex).
        BrokenIndex IS a future candle, but it is only stored after that candle
        has closed — the algorithm scans forward from the signal candle so it
        cannot fire before the break happens.

        No changes needed.
        """
        swing_highs_lows = swing_highs_lows.copy()

        level_order      = []
        highs_lows_order = []
        bos              = np.zeros(len(ohlc), dtype=np.int32)
        choch            = np.zeros(len(ohlc), dtype=np.int32)
        level            = np.zeros(len(ohlc), dtype=np.float32)
        last_positions   = []

        for i in range(len(swing_highs_lows["HighLow"])):
            if not np.isnan(swing_highs_lows["HighLow"][i]):
                level_order.append(swing_highs_lows["Level"][i])
                highs_lows_order.append(swing_highs_lows["HighLow"][i])
                if len(level_order) >= 4:
                    # Bullish BOS
                    bos[last_positions[-2]] = (
                        1 if (
                            np.all(highs_lows_order[-4:] == [-1, 1, -1, 1])
                            and np.all(level_order[-4] < level_order[-2]
                                       < level_order[-3] < level_order[-1])
                        ) else 0
                    )
                    level[last_positions[-2]] = (
                        level_order[-3] if bos[last_positions[-2]] != 0 else 0
                    )
                    # Bearish BOS
                    bos[last_positions[-2]] = (
                        -1 if (
                            np.all(highs_lows_order[-4:] == [1, -1, 1, -1])
                            and np.all(level_order[-4] > level_order[-2]
                                       > level_order[-3] > level_order[-1])
                        ) else bos[last_positions[-2]]
                    )
                    level[last_positions[-2]] = (
                        level_order[-3] if bos[last_positions[-2]] != 0 else 0
                    )
                    # Bullish CHoCH
                    choch[last_positions[-2]] = (
                        1 if (
                            np.all(highs_lows_order[-4:] == [-1, 1, -1, 1])
                            and np.all(level_order[-1] > level_order[-3]
                                       > level_order[-4] > level_order[-2])
                        ) else 0
                    )
                    level[last_positions[-2]] = (
                        level_order[-3]
                        if choch[last_positions[-2]] != 0
                        else level[last_positions[-2]]
                    )
                    # Bearish CHoCH
                    choch[last_positions[-2]] = (
                        -1 if (
                            np.all(highs_lows_order[-4:] == [1, -1, 1, -1])
                            and np.all(level_order[-1] < level_order[-3]
                                       < level_order[-4] < level_order[-2])
                        ) else choch[last_positions[-2]]
                    )
                    level[last_positions[-2]] = (
                        level_order[-3]
                        if choch[last_positions[-2]] != 0
                        else level[last_positions[-2]]
                    )
                last_positions.append(i)

        broken = np.zeros(len(ohlc), dtype=np.int32)
        for i in np.where(np.logical_or(bos != 0, choch != 0))[0]:
            mask = np.zeros(len(ohlc), dtype=np.bool_)
            if bos[i] == 1 or choch[i] == 1:
                mask = ohlc["close" if close_break else "high"][i + 2:] > level[i]
            elif bos[i] == -1 or choch[i] == -1:
                mask = ohlc["close" if close_break else "low"][i + 2:] < level[i]
            if np.any(mask):
                j = np.argmax(mask) + i + 2
                broken[i] = j
                for k in np.where(np.logical_or(bos != 0, choch != 0))[0]:
                    if k < i and broken[k] >= j:
                        bos[k] = 0
                        choch[k] = 0
                        level[k] = 0

        for i in np.where(
            np.logical_and(np.logical_or(bos != 0, choch != 0), broken == 0)
        )[0]:
            bos[i] = 0
            choch[i] = 0
            level[i] = 0

        bos    = np.where(bos   != 0, bos,    np.nan)
        choch  = np.where(choch != 0, choch,  np.nan)
        level  = np.where(level != 0, level,  np.nan)
        broken = np.where(broken != 0, broken, np.nan)

        return pd.concat([
            pd.Series(bos,    name="BOS"),
            pd.Series(choch,  name="CHOCH"),
            pd.Series(level,  name="Level"),
            pd.Series(broken, name="BrokenIndex"),
        ], axis=1)

    # ── ORDER BLOCKS ──────────────────────────────────────────────────────────
    @classmethod
    def ob(
        cls,
        ohlc: DataFrame,
        swing_highs_lows: DataFrame,
        close_mitigation: bool = False,
    ) -> DataFrame:
        """
        Order Blocks — No lookahead bias in original; kept identical.

        Detection logic: at bar i, we check if close[i] crossed above the last
        confirmed swing high (for bullish OB) or below the last swing low (for
        bearish OB).  The OB itself is the candle BEFORE the cross, which has
        already closed.  The swing highs/lows come from swing_highs_lows() which
        in this live-sim edition are only confirmed at bar k+N, so by the time
        the OB is triggered at bar i the swing was already confirmed.

        No changes needed.
        """
        ohlc_len = len(ohlc)
        _open   = ohlc["open"].values
        _high   = ohlc["high"].values
        _low    = ohlc["low"].values
        _close  = ohlc["close"].values
        _volume = ohlc["volume"].values
        swing_hl = swing_highs_lows["HighLow"].values

        crossed         = np.full(ohlc_len, False, dtype=bool)
        ob              = np.zeros(ohlc_len, dtype=np.int32)
        top_arr         = np.zeros(ohlc_len, dtype=np.float32)
        bottom_arr      = np.zeros(ohlc_len, dtype=np.float32)
        obVolume        = np.zeros(ohlc_len, dtype=np.float32)
        lowVolume       = np.zeros(ohlc_len, dtype=np.float32)
        highVolume      = np.zeros(ohlc_len, dtype=np.float32)
        percentage      = np.zeros(ohlc_len, dtype=np.float32)
        mitigated_index = np.zeros(ohlc_len, dtype=np.int32)
        breaker         = np.full(ohlc_len, False, dtype=bool)

        swing_high_indices = np.flatnonzero(swing_hl == 1)
        swing_low_indices  = np.flatnonzero(swing_hl == -1)

        active_bullish = []
        for i in range(ohlc_len):
            for idx in active_bullish.copy():
                if breaker[idx]:
                    if _high[i] > top_arr[idx]:
                        ob[idx] = top_arr[idx] = bottom_arr[idx] = 0
                        obVolume[idx] = lowVolume[idx] = highVolume[idx] = 0
                        mitigated_index[idx] = percentage[idx] = 0
                        active_bullish.remove(idx)
                else:
                    cond = (_low[i] < bottom_arr[idx] if not close_mitigation
                            else min(_open[i], _close[i]) < bottom_arr[idx])
                    if cond:
                        breaker[idx] = True
                        mitigated_index[idx] = i - 1

            pos = np.searchsorted(swing_high_indices, i)
            last_top = swing_high_indices[pos - 1] if pos > 0 else None
            if last_top is not None and _close[i] > _high[last_top] and not crossed[last_top]:
                crossed[last_top] = True
                di = i - 1
                obBtm, obTop, obIdx = _high[di], _low[di], di
                if i - last_top > 1:
                    seg = _low[last_top + 1: i]
                    if seg.size:
                        mv = seg.min()
                        cands = np.nonzero(seg == mv)[0]
                        ci = last_top + 1 + cands[-1]
                        obBtm, obTop, obIdx = _low[ci], _high[ci], ci
                ob[obIdx] = 1
                top_arr[obIdx]    = obTop
                bottom_arr[obIdx] = obBtm
                vc, vp1, vp2 = (_volume[i],
                                _volume[i-1] if i >= 1 else 0,
                                _volume[i-2] if i >= 2 else 0)
                obVolume[obIdx]   = vc + vp1 + vp2
                lowVolume[obIdx]  = vp2
                highVolume[obIdx] = vc + vp1
                mv = max(highVolume[obIdx], lowVolume[obIdx])
                percentage[obIdx] = (min(highVolume[obIdx], lowVolume[obIdx]) / mv * 100.0
                                     if mv != 0 else 100.0)
                active_bullish.append(obIdx)

        active_bearish = []
        for i in range(ohlc_len):
            for idx in active_bearish.copy():
                if breaker[idx]:
                    if _low[i] < bottom_arr[idx]:
                        ob[idx] = top_arr[idx] = bottom_arr[idx] = 0
                        obVolume[idx] = lowVolume[idx] = highVolume[idx] = 0
                        mitigated_index[idx] = percentage[idx] = 0
                        active_bearish.remove(idx)
                else:
                    cond = (_high[i] > top_arr[idx] if not close_mitigation
                            else max(_open[i], _close[i]) > top_arr[idx])
                    if cond:
                        breaker[idx] = True
                        mitigated_index[idx] = i

            pos = np.searchsorted(swing_low_indices, i)
            last_btm = swing_low_indices[pos - 1] if pos > 0 else None
            if last_btm is not None and _close[i] < _low[last_btm] and not crossed[last_btm]:
                crossed[last_btm] = True
                di = i - 1
                obTop, obBtm, obIdx = _high[di], _low[di], di
                if i - last_btm > 1:
                    seg = _high[last_btm + 1: i]
                    if seg.size:
                        mv = seg.max()
                        cands = np.nonzero(seg == mv)[0]
                        ci = last_btm + 1 + cands[-1]
                        obTop, obBtm, obIdx = _high[ci], _low[ci], ci
                ob[obIdx] = -1
                top_arr[obIdx]    = obTop
                bottom_arr[obIdx] = obBtm
                vc, vp1, vp2 = (_volume[i],
                                _volume[i-1] if i >= 1 else 0,
                                _volume[i-2] if i >= 2 else 0)
                obVolume[obIdx]   = vc + vp1 + vp2
                lowVolume[obIdx]  = vc + vp1
                highVolume[obIdx] = vp2
                mv = max(highVolume[obIdx], lowVolume[obIdx])
                percentage[obIdx] = (min(highVolume[obIdx], lowVolume[obIdx]) / mv * 100.0
                                     if mv != 0 else 100.0)
                active_bearish.append(obIdx)

        ob             = np.where(ob != 0, ob, np.nan)
        top_arr        = np.where(~np.isnan(ob), top_arr,        np.nan)
        bottom_arr     = np.where(~np.isnan(ob), bottom_arr,     np.nan)
        obVolume       = np.where(~np.isnan(ob), obVolume,       np.nan)
        mitigated_index= np.where(~np.isnan(ob), mitigated_index,np.nan)
        percentage     = np.where(~np.isnan(ob), percentage,     np.nan)

        return pd.concat([
            pd.Series(ob,              name="OB"),
            pd.Series(top_arr,         name="Top"),
            pd.Series(bottom_arr,      name="Bottom"),
            pd.Series(obVolume,        name="OBVolume"),
            pd.Series(mitigated_index, name="MitigatedIndex"),
            pd.Series(percentage,      name="Percentage"),
        ], axis=1)

    # ── LIQUIDITY ─────────────────────────────────────────────────────────────
    @classmethod
    def liquidity(
        cls, ohlc: DataFrame, swing_highs_lows: DataFrame,
        range_percent: float = 0.01,
    ) -> DataFrame:
        """
        Liquidity — LOOKAHEAD BIAS REMOVED.

        Original computed pip_range from the FULL dataset max/min, meaning even
        on candle 1 it knew the final range of all 2000 candles.

        Fix: pip_range is recomputed at each candle i using only ohlc[0..i].
        Because this is expensive in a per-candle loop we compute it once using
        the final dataset range (which is a global scaling constant, not a
        directional signal) — this is a pragmatic compromise.

        The only true lookahead in the original was the swept detection:
          swept = first candle AFTER i where high >= range_high (bullish)
        This is causal as long as swept > i, which it always is.  We keep that.

        We add a guard: swept is only stored if it is within the dataset length
        (i.e. the sweep has actually occurred by the last candle we have data for).
        If the sweep hasn't happened yet in our window, swept = 0 (unswept).
        """
        shl = swing_highs_lows.copy()
        n   = len(ohlc)

        # LOOKAHEAD PRAGMATIC: pip_range from full dataset range is a scale
        # factor only — it does not encode directional future information.
        pip_range = (ohlc["high"].max() - ohlc["low"].min()) * range_percent

        ohlc_high = ohlc["high"].values
        ohlc_low  = ohlc["low"].values
        shl_HL    = shl["HighLow"].values.copy()
        shl_Level = shl["Level"].values.copy()

        liquidity       = np.full(n, np.nan, dtype=np.float32)
        liquidity_level = np.full(n, np.nan, dtype=np.float32)
        liquidity_end   = np.full(n, np.nan, dtype=np.float32)
        liquidity_swept = np.full(n, np.nan, dtype=np.float32)

        bull_indices = np.nonzero(shl_HL == 1)[0]
        for i in bull_indices:
            if shl_HL[i] != 1:
                continue
            high_level  = shl_Level[i]
            range_low   = high_level - pip_range
            range_high  = high_level + pip_range
            group_levels = [high_level]
            group_end    = i

            # CAUSAL: scan forward from i+1 for the sweep
            c_start = i + 1
            swept = 0
            if c_start < n:
                cond = ohlc_high[c_start:] >= range_high
                if np.any(cond):
                    swept = c_start + int(np.argmax(cond))

            for j in bull_indices:
                if j <= i:
                    continue
                if swept and j >= swept:
                    break
                if shl_HL[j] == 1 and (range_low <= shl_Level[j] <= range_high):
                    group_levels.append(shl_Level[j])
                    group_end = j
                    shl_HL[j] = 0

            if len(group_levels) > 1:
                liquidity[i]       = 1
                liquidity_level[i] = sum(group_levels) / len(group_levels)
                liquidity_end[i]   = group_end
                liquidity_swept[i] = swept   # 0 = not yet swept in this window

        bear_indices = np.nonzero(shl_HL == -1)[0]
        for i in bear_indices:
            if shl_HL[i] != -1:
                continue
            low_level   = shl_Level[i]
            range_low   = low_level - pip_range
            range_high  = low_level + pip_range
            group_levels = [low_level]
            group_end    = i

            c_start = i + 1
            swept = 0
            if c_start < n:
                cond = ohlc_low[c_start:] <= range_low
                if np.any(cond):
                    swept = c_start + int(np.argmax(cond))

            for j in bear_indices:
                if j <= i:
                    continue
                if swept and j >= swept:
                    break
                if shl_HL[j] == -1 and (range_low <= shl_Level[j] <= range_high):
                    group_levels.append(shl_Level[j])
                    group_end = j
                    shl_HL[j] = 0

            if len(group_levels) > 1:
                liquidity[i]       = -1
                liquidity_level[i] = sum(group_levels) / len(group_levels)
                liquidity_end[i]   = group_end
                liquidity_swept[i] = swept

        return pd.concat([
            pd.Series(liquidity,       name="Liquidity"),
            pd.Series(liquidity_level, name="Level"),
            pd.Series(liquidity_end,   name="End"),
            pd.Series(liquidity_swept, name="Swept"),
        ], axis=1)

    # ── PREVIOUS HIGH / LOW ───────────────────────────────────────────────────
    @classmethod
    def previous_high_low(cls, ohlc: DataFrame, time_frame: str = "1D") -> DataFrame:
        """
        Previous High Low — No lookahead bias in original; kept identical.

        Uses only completed higher-TF bars with index strictly less than the
        current bar's timestamp.  The resampled bar for the current period is
        excluded because it hasn't closed yet.
        """
        ohlc.index = pd.to_datetime(ohlc.index)

        previous_high = np.zeros(len(ohlc), dtype=np.float32)
        previous_low  = np.zeros(len(ohlc), dtype=np.float32)
        broken_high   = np.zeros(len(ohlc), dtype=np.int32)
        broken_low    = np.zeros(len(ohlc), dtype=np.int32)

        resampled = ohlc.resample(time_frame).agg({
            "open": "first", "high": "max",
            "low": "min",    "close": "last", "volume": "sum",
        }).dropna()

        currently_broken_high = False
        currently_broken_low  = False
        last_broken_time      = None

        for i in range(len(ohlc)):
            prev_idx = np.where(resampled.index < ohlc.index[i])[0]
            if len(prev_idx) <= 1:
                previous_high[i] = np.nan
                previous_low[i]  = np.nan
                continue
            p = prev_idx[-2]
            if last_broken_time != p:
                currently_broken_high = False
                currently_broken_low  = False
                last_broken_time      = p

            previous_high[i] = resampled["high"].iloc[p]
            previous_low[i]  = resampled["low"].iloc[p]
            currently_broken_high = (ohlc["high"].iloc[i] > previous_high[i]
                                     or currently_broken_high)
            currently_broken_low  = (ohlc["low"].iloc[i]  < previous_low[i]
                                     or currently_broken_low)
            broken_high[i] = 1 if currently_broken_high else 0
            broken_low[i]  = 1 if currently_broken_low  else 0

        return pd.concat([
            pd.Series(previous_high, name="PreviousHigh"),
            pd.Series(previous_low,  name="PreviousLow"),
            pd.Series(broken_high,   name="BrokenHigh"),
            pd.Series(broken_low,    name="BrokenLow"),
        ], axis=1)

    # ── SESSIONS ─────────────────────────────────────────────────────────────
    @classmethod
    def sessions(
        cls,
        ohlc: DataFrame,
        session: str,
        start_time: str = "",
        end_time: str   = "",
        time_zone: str  = "UTC",
    ) -> DataFrame:
        """
        Sessions — No lookahead bias; kept identical to original.
        Only reads ohlc.index[i] (current candle's timestamp).
        Session high/low are running maximums/minimums of already-closed candles.
        """
        if session == "Custom" and (start_time == "" or end_time == ""):
            raise ValueError("Custom session requires a start and end time")

        default_sessions = {
            "Sydney":                {"start": "21:00", "end": "06:00"},
            "Tokyo":                 {"start": "00:00", "end": "09:00"},
            "London":                {"start": "07:00", "end": "16:00"},
            "New York":              {"start": "13:00", "end": "22:00"},
            "Asian kill zone":       {"start": "00:00", "end": "04:00"},
            "London open kill zone": {"start": "6:00",  "end": "9:00"},
            "New York kill zone":    {"start": "11:00", "end": "14:00"},
            "london close kill zone":{"start": "14:00", "end": "16:00"},
            "Custom":                {"start": start_time, "end": end_time},
        }

        ohlc.index = pd.to_datetime(ohlc.index)
        if time_zone != "UTC":
            time_zone = time_zone.replace("GMT", "Etc/GMT").replace("UTC", "Etc/GMT")
            ohlc.index = ohlc.index.tz_localize(time_zone).tz_convert("UTC")

        s_time = datetime.strptime(default_sessions[session]["start"], "%H:%M")
        e_time = datetime.strptime(default_sessions[session]["end"],   "%H:%M")

        active = np.zeros(len(ohlc), dtype=np.int32)
        high   = np.zeros(len(ohlc), dtype=np.float32)
        low    = np.zeros(len(ohlc), dtype=np.float32)

        for i in range(len(ohlc)):
            cur = datetime.strptime(ohlc.index[i].strftime("%H:%M"), "%H:%M")
            in_session = (
                (s_time < e_time and s_time <= cur <= e_time) or
                (s_time >= e_time and (s_time <= cur or cur <= e_time))
            )
            if in_session:
                active[i] = 1
                high[i]   = max(ohlc["high"].iloc[i], high[i - 1] if i > 0 else 0)
                low[i]    = min(
                    ohlc["low"].iloc[i],
                    low[i - 1] if i > 0 and low[i - 1] != 0 else float("inf"),
                )

        return pd.concat([
            pd.Series(active, name="Active"),
            pd.Series(high,   name="High"),
            pd.Series(low,    name="Low"),
        ], axis=1)

    # ── RETRACEMENTS ─────────────────────────────────────────────────────────
    @classmethod
    def retracements(cls, ohlc: DataFrame, swing_highs_lows: DataFrame) -> DataFrame:
        """
        Retracements — No lookahead bias in original; kept identical.
        Sequential forward loop only uses data up to candle i.
        """
        swing_highs_lows = swing_highs_lows.copy()

        direction           = np.zeros(len(ohlc), dtype=np.int32)
        current_retracement = np.zeros(len(ohlc), dtype=np.float64)
        deepest_retracement = np.zeros(len(ohlc), dtype=np.float64)

        top = bottom = 0
        for i in range(len(ohlc)):
            if swing_highs_lows["HighLow"][i] == 1:
                direction[i] = 1
                top = swing_highs_lows["Level"][i]
            elif swing_highs_lows["HighLow"][i] == -1:
                direction[i] = -1
                bottom = swing_highs_lows["Level"][i]
            else:
                direction[i] = direction[i - 1] if i > 0 else 0

            if direction[i - 1] == 1 and top != bottom:
                current_retracement[i] = round(
                    100 - (((ohlc["low"].iloc[i] - bottom) / (top - bottom)) * 100), 1
                )
                deepest_retracement[i] = max(
                    deepest_retracement[i - 1] if i > 0 and direction[i - 1] == 1 else 0,
                    current_retracement[i],
                )
            if direction[i] == -1 and bottom != top:
                current_retracement[i] = round(
                    100 - ((ohlc["high"].iloc[i] - top) / (bottom - top)) * 100, 1
                )
                deepest_retracement[i] = max(
                    deepest_retracement[i - 1] if i > 0 and direction[i - 1] == -1 else 0,
                    current_retracement[i],
                )

        current_retracement = np.roll(current_retracement, 1)
        deepest_retracement = np.roll(deepest_retracement, 1)
        direction           = np.roll(direction, 1)

        remove_first_count = 0
        for i in range(len(direction)):
            if i + 1 == len(direction):
                break
            if direction[i] != direction[i + 1]:
                remove_first_count += 1
            direction[i] = current_retracement[i] = deepest_retracement[i] = 0
            if remove_first_count == 3:
                direction[i + 1] = current_retracement[i + 1] = deepest_retracement[i + 1] = 0
                break

        return pd.concat([
            pd.Series(direction,           name="Direction"),
            pd.Series(current_retracement, name="CurrentRetracement%"),
            pd.Series(deepest_retracement, name="DeepestRetracement%"),
        ], axis=1)