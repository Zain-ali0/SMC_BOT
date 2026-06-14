"""
===============================================================================
MAIN.PY - Silent Sniper SMC Trading Bot (Market Order — Fib Entry)
===============================================================================
FLOW:
  1. Connect to MT5
  2. Register orphan positions from previous sessions
  3. Start control system (Zone scanner thread per symbol)
  4. Start position monitoring (trailing stops)
  5. Listen for signals from control.py (dictionary)
  6. Check global position cap before each order
  7. Execute MARKET orders with Fib-zone SL/TP and fixed LOT

SL RULE:
  SELL → SL = level_price + (20 pts × symbol.point)
  BUY  → SL = level_price - (20 pts × symbol.point)
  Computed correctly in strategy_manager.py using mt5.symbol_info().point.
  No correction block needed here.

[UPDATED] Now expects a DICTIONARY from execution_queue.
===============================================================================
"""

import sys
import MetaTrader5 as mt5
import threading
import time

from setting import connect_mt5, log_message, get_or_set_first_start
from control import start_control, execution_queue, managers
from place_order import open_market_order, close_position
from symbol_timeframes import (
    get_all_symbols,
    RISK_REWARD,
    get_fixed_lot,
    get_max_concurrent_positions,
)
from position_manager import monitor_positions, register_position_for_tracking, register_orphan_positions_on_startup
from strategy_manager import zones_db


# ── Order execution listener ─────────────────────────────────────────────────

def execute_orders():
    log_message(
        "[EXECUTION] Order Execution Listener Started | "
        "Waiting for signals from Silent Sniper...",
        "INFO"
    )

    while True:
        try:
            signal = execution_queue.get()   # now a dictionary

            # Validate required keys
            required_keys = ['direction', 'zone_id', 'symbol', 'zone_data',
                             'sl', 'entry_price', 'tp']
            if not all(k in signal for k in required_keys):
                log_message(
                    f"[EXECUTION] Invalid signal dict (missing keys): {signal}",
                    "ERROR"
                )
                continue

            direction = signal['direction']
            zone_id = signal['zone_id']
            symbol = signal['symbol']
            zone_data = signal['zone_data']
            zone_sl = signal['sl']
            entry_price = signal['entry_price']
            zone_tp = signal['tp']
            fib_entry_level = signal.get('fib_entry_level', '?')
            zone_use_count = signal.get('zone_use_count', '?')
            tp1 = signal.get('tp1')
            tp2 = signal.get('tp2')
            tp3 = signal.get('tp3')

            # ── Global position cap ───────────────────────────────────────────
            all_positions = mt5.positions_get()
            total_open = len(all_positions) if all_positions else 0
            max_pos = get_max_concurrent_positions()

            if total_open >= max_pos:
                log_message(
                    f"[EXECUTION] GLOBAL CAP REACHED | Open={total_open} / Max={max_pos} | "
                    f"Skipping {direction} signal for {symbol} | Zone={zone_id}",
                    "WARNING", symbol
                )
                continue

            # ── ONE TRADE AT A TIME PER SYMBOL (matches test_2.py build_trades rule) ──
            # If ANY position is open on this symbol (any direction), block the signal.
            existing_positions = mt5.positions_get(symbol=symbol)
            if existing_positions and len(existing_positions) > 0:
                log_message(
                    f"[EXECUTION] BLOCKED — position already open for {symbol} | "
                    f"Open={len(existing_positions)} | Skipping {direction} | Zone={zone_id} | "
                    f"Rule: one trade at a time per symbol",
                    "WARNING", symbol
                )
                # Mark the zone in JSON so the audit log shows it was skipped
                mgr = managers.get(symbol)
                if mgr:
                    mgr.mark_zone_blocked(zone_id, reason="POSITION_OPEN")
                continue

            lot_size = get_fixed_lot(symbol)

            log_message(
                f"[EXECUTION][FIB] {direction} MARKET | Entry(close)={entry_price:.5f} | "
                f"SL={zone_sl:.5f} | TP4={zone_tp:.5f} | "
                f"TP1={tp1} TP2={tp2} TP3={tp3} | "
                f"Risk={abs(entry_price - zone_sl):.5f} | RR=1:{RISK_REWARD} | "
                f"Lot={lot_size} | Zone={zone_id} | "
                f"FibLevel={fib_entry_level} | ZoneUse={zone_use_count} | "
                f"TotalPositions={total_open}/{max_pos}",
                "INFO", symbol
            )

            if lot_size <= 0:
                log_message(
                    f"[EXECUTION] Invalid lot size {lot_size} for {symbol} | Aborting",
                    "ERROR", symbol
                )
                continue

            # ── Place MARKET order (FIB ZONE ENTRY) ───────────────────────────
            result = open_market_order(
                symbol=symbol,
                direction=direction,
                lot=lot_size,
                stop_loss=zone_sl,
                take_profit=zone_tp,
                deviation=20,
            )

            if result and result.retcode == mt5.TRADE_RETCODE_DONE:
                log_message(
                    f"[EXECUTION] MARKET ORDER PLACED | Ticket={result.order} | "
                    f"{direction} @ {entry_price:.5f} | Lot={lot_size}",
                    "INFO", symbol
                )

                zones_db.save_confirmed_trade(
                    symbol=symbol,
                    zone_data=zone_data,
                    trade_data={
                        "direction": direction,
                        "entry": round(entry_price, 5),
                        "sl": round(zone_sl, 5),
                        "tp": round(zone_tp, 5),
                        "tp1": tp1,
                        "tp2": tp2,
                        "tp3": tp3,
                        "lot": lot_size,
                        "ticket": result.order,
                        "confirmed_at": None,
                    }
                )

                register_position_for_tracking(
                    result, symbol, lot_size, zone_sl, zone_tp, direction,
                    tp1=tp1, tp2=tp2, tp3=tp3,
                )

            else:
                error_msg = result.comment if result else "Unknown error"
                log_message(
                    f"[EXECUTION] MARKET ORDER FAILED | {direction} @ {entry_price:.5f} | "
                    f"Error: {error_msg}",
                    "ERROR", symbol
                )

        except Exception as e:
            log_message(f"[EXECUTION] Error in order execution: {e}", "ERROR")


# ── Position monitor loop (unchanged) ─────────────────────────────────────────

def position_monitor_loop(symbol: str):
    log_message(f"[EXECUTION] Position Monitor Started for {symbol}", "INFO", symbol)
    while True:
        try:
            monitor_positions(symbol)
            time.sleep(1)
        except Exception as e:
            log_message(f"[EXECUTION] Monitor error: {e}", "ERROR", symbol)
            time.sleep(5)


def start_position_monitoring():
    symbols = get_all_symbols()
    for symbol in symbols:
        threading.Thread(
            target=position_monitor_loop,
            args=(symbol,),
            daemon=True,
            name=f"Monitor-{symbol}"
        ).start()
    log_message(
        f"[EXECUTION] Position Monitoring Started | {len(symbols)} symbols",
        "INFO"
    )


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    history_file = open('history_log.txt', 'a', encoding='utf-8')

    class Tee:
        def __init__(self, *files):
            self.files = files
        def write(self, obj):
            for f in self.files:
                f.write(obj)
                f.flush()
        def flush(self):
            for f in self.files:
                f.flush()

    sys.stdout = Tee(sys.__stdout__, history_file)
    sys.stderr = Tee(sys.__stderr__, history_file)

    print("\n" + "=" * 70)
    print("SILENT SNIPER SMC BOT - STARTING")
    print("=" * 70)

    if not connect_mt5():
        print("[CRITICAL] Could not connect to MT5. Exiting.")
        return

    # ── Resolve & report the persistent FIRST START time ─────────────────────
    first_start = get_or_set_first_start()
    print("=" * 70)
    print(f"  BOT FIRST START: {first_start.strftime('%Y-%m-%d %H:%M:%S')} (broker time)")
    print(f"  Pre-startup filter uses THIS time — not the current restart time.")
    print(f"  To reset, delete history_log.txt and restart the bot.")
    print("=" * 70)

    register_orphan_positions_on_startup(get_all_symbols())
    start_control()
    start_position_monitoring()
    execute_orders()   # Runs in main thread (blocking)


if __name__ == "__main__":
    main()