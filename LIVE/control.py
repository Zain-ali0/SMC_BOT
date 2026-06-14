"""
===============================================================================
CONTROL MODULE - Two-Thread Architecture  [BIAS THREAD ENABLED]
===============================================================================
CURRENT MODE:
  Bias filter is OFF. One thread per symbol – Zone scanner only.

  Thread 1 — Zone : polls every get_zone_poll_sec()  → M15 OB detection

ALL timeframes/intervals read from symbol_timeframes.py.

[UPDATED] Sends a DICTIONARY to execution_queue (not tuple).
===============================================================================
"""

import time
import threading
from queue import Queue
import MetaTrader5 as mt5
from setting import fetch_candles, log_message, connect_mt5
from symbol_timeframes import (
    get_all_symbols,
    get_zone_tf,
    get_zone_poll_sec,
)
from strategy_manager import StrategyManager

execution_queue = Queue()
managers = {}


# ── Candle Helper ─────────────────────────────────────────────────────────────

def get_last_closed_candle(symbol: str, tf: str) -> dict:
    """
    Returns last CLOSED candle dict for any timeframe.
    [-2] = last closed  |  [-1] = current open (not finished yet)
    """
    df = fetch_candles(symbol, tf, num_candles=3)
    if df is None or len(df) < 2:
        return None
    row = df.iloc[-2]
    return {
        'time': row['time'],
        'open': float(row['open']),
        'high': float(row['high']),
        'low': float(row['low']),
        'close': float(row['close']),
    }


# ── Zone Scanner + OB Entry Detection ─────────────────────────────────────────

def zone_scanner_thread(symbol: str):
    """
    On every new M15 candle close:
      1. Check no existing position/order (no hedging).
      2. Call manager.rebuild_zones_and_scan() — single atomic step that:
           a. Fetches today's candles (broker-timezone-consistent)
           b. Computes swings ONCE
           c. Builds OB+FVG zones in memory
           d. Detects newly confirmed OB using shared swings
      3. If new OB confirmed → Queue MARKET order (dictionary).

    Signal dict contains:
      direction, zone_id, symbol, zone_data, sl, entry_price, tp,
      fib_entry_level, zone_use_count, session, bias
    """
    zone_tf = get_zone_tf(symbol)
    poll_sec = get_zone_poll_sec(symbol)
    manager = managers[symbol]

    # FIX-STALE-1: Initialize last_time to the current closed candle at startup.
    _init_candle = get_last_closed_candle(symbol, zone_tf)
    last_time = str(_init_candle['time']) if _init_candle else None

    log_message(
        f"[CTRL][ZONE] Scanner started for {symbol} | "
        f"TF={zone_tf.upper()} | Poll={poll_sec}s | "
        f"Startup candle={last_time} (FIX-STALE-1: no immediate scan)",
        "INFO", symbol
    )

    while True:
        try:
            candle = get_last_closed_candle(symbol, zone_tf)
            if candle is None:
                time.sleep(poll_sec)
                continue

            key = str(candle['time'])
            if key == last_time:
                time.sleep(poll_sec)
                continue

            # ── New candle closed ─────────────────────────────────────────────
            last_time = key
            log_message(
                f"[CTRL][ZONE] New {zone_tf.upper()} candle: {candle['time']} "
                f"→ rebuild_zones_and_scan()",
                "INFO", symbol
            )

            # Step 2: atomic rebuild + scan
            signal = manager.rebuild_zones_and_scan()

            if signal and signal.get('signal'):
                direction = signal['signal']
                zone_id = signal['zone_id']
                zone_data = signal['zone_info']
                sl = signal['sl']
                entry_price = signal['entry_price']
                tp = signal['tp']

                # ── Send DICTIONARY to queue (not tuple) ─────────────────────
                execution_queue.put({
                    'direction': direction,
                    'zone_id': zone_id,
                    'symbol': symbol,
                    'zone_data': zone_data,
                    'sl': sl,
                    'entry_price': entry_price,
                    'tp': tp,
                    'fib_entry_level': signal.get('fib_entry_level', '?'),
                    'zone_use_count': signal.get('zone_use_count', '?'),
                    'session': signal.get('session', ''),
                    'bias': signal.get('bias', 'DISABLED'),
                })

                log_message(
                    f"[CTRL][ZONE] SIGNAL QUEUED → {direction} MARKET | "
                    f"Zone={zone_id} | Entry(close)={entry_price:.5f} | SL={sl:.5f} | TP={tp:.5f} | "
                    f"FibLevel={signal.get('fib_entry_level', '?')} | "
                    f"ZoneUse={signal.get('zone_use_count', '?')} | "
                    f"OB top={zone_data['top']:.5f} bot={zone_data['bottom']:.5f} | "
                    f"Session={signal.get('session')} | Bias={signal.get('bias')}",
                    "INFO", symbol
                )

            time.sleep(poll_sec)

        except Exception as e:
            log_message(f"[CTRL][ZONE] Scanner error: {e}", "ERROR", symbol)
            time.sleep(poll_sec)


# ── Startup ────────────────────────────────────────────────────────────────────

def control():
    if not connect_mt5():
        log_message("[CTRL] CRITICAL: MT5 connection failed.", "ERROR")
        return

    symbols = get_all_symbols()
    log_message(f"[CTRL] Starting for symbols: {', '.join(symbols)}", "INFO")

    for symbol in symbols:
        log_message(f"[CTRL] Init StrategyManager for {symbol}...", "INFO", symbol)
        managers[symbol] = StrategyManager(symbol)

        # Bias thread is disabled – only zone scanner thread
        threading.Thread(
            target=zone_scanner_thread,
            args=(symbol,),
            daemon=True,
            name=f"Zone-{symbol}"
        ).start()

        log_message(
            f"[CTRL] {symbol} → 1 thread: Zone({get_zone_tf(symbol).upper()}) | "
            f"[BiasFilter=OFF]",
            "INFO", symbol
        )

    log_message(
        f"[CTRL] All systems GO | {len(symbols)} symbols | {len(symbols)} threads | BiasFilter=OFF",
        "INFO"
    )

    while True:
        time.sleep(10)


def start_control():
    log_message("[CTRL] Launching control thread...", "INFO")
    t = threading.Thread(target=control, daemon=True, name="Control-Main")
    t.start()
    return t