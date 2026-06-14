"""
===============================================================================
POSITION MANAGER - Fibonacci Expansion TP-Ladder SL Management
===============================================================================
SL trailing logic uses the Fibonacci expansion levels produced by
strategy_manager.fibonacci_expansion():

  Stage 0 (fresh):      SL = original SL from strategy_manager
  price reaches TP1  →  Stage 1: SL → entry price        (breakeven)
  price reaches TP2  →  Stage 2: SL → TP1 price          (collect TP1)
  price reaches TP3  →  Stage 3: SL → TP2 price          (collect TP2)
  price reaches TP4  →  broker closes the position automatically (full win)
  SL hit at any stage → position closes; outcome labelled by stage reached

The broker TP is fixed at TP4 and never modified after order placement.
TP1/TP2/TP3 are internal watch-levels only — never sent to the broker.
===============================================================================
"""

import MetaTrader5 as mt5
from setting import log_message
from strategy_manager import zones_db

# {ticket: {entry, tp, sl, type, stage, symbol, tp1, tp2, tp3}}
position_tracker = {}
MAGIC_NUMBER = 234568  # FIX: must match place_order.py (was 881122 — mismatch prevented position recognition)


def initialize_position_tracking(ticket, entry_price, take_profit, stop_loss,
                                  position_type, symbol,
                                  tp1=None, tp2=None, tp3=None):
    """
    Register a new position for Fibonacci TP-ladder SL management.

    Args:
        position_type : 0 = BUY, 1 = SELL
        take_profit   : TP4 — the broker-level TP (161.8% expansion)
        tp1           : 61.8% expansion level  (SL → entry when hit)
        tp2           : 100%  expansion level  (SL → TP1 when hit)
        tp3           : 127.2% expansion level (SL → TP2 when hit)
    """
    position_tracker[ticket] = {
        "entry_price":   entry_price,
        "take_profit":   take_profit,   # == TP4; never changed
        "stop_loss":     stop_loss,
        "position_type": position_type,
        "stage":         0,             # 0=fresh, 1=BE, 2=TP1 locked, 3=TP2 locked
        "symbol":        symbol,
        "tp1":           tp1,
        "tp2":           tp2,
        "tp3":           tp3,
    }
    log_message(
        f"Tracking started | Ticket={ticket} | Entry={entry_price} | "
        f"SL={stop_loss} | TP4={take_profit} | "
        f"TP1={tp1} TP2={tp2} TP3={tp3}",
        "INFO", symbol
    )


def clear_position_tracking(ticket):
    """Remove a closed position from the tracker."""
    if ticket in position_tracker:
        symbol = position_tracker[ticket].get("symbol")
        del position_tracker[ticket]
        log_message(f"Tracking cleared | Ticket={ticket}", "INFO", symbol)


def adjust_stop_loss(position, current_price):
    """
    Check if SL should be adjusted based on Fibonacci TP-ladder stage.
    Returns new SL value (float) if a stage transition occurred, None otherwise.

    Stage logic (matches backtester fibonacci_expansion TP-ladder exactly):
      Stage 1: price reaches TP1 → SL = entry (breakeven)
      Stage 2: price reaches TP2 → SL = TP1
      Stage 3: price reaches TP3 → SL = TP2

    If tp1/tp2/tp3 are None (orphan positions), returns None — no SL
    adjustment possible until TP-ladder data is available.

    Multiple levels can be crossed in one tick; they are processed in order
    so the final SL always reflects the highest stage reached.
    """
    ticket = position.ticket
    entry  = position.price_open
    p_type = position.type   # 0=BUY, 1=SELL
    symbol = position.symbol

    # Auto-register if not tracked (e.g. filled before registration)
    if ticket not in position_tracker:
        position_tracker[ticket] = {
            "entry_price":   entry,
            "take_profit":   position.tp,
            "stop_loss":     position.sl,
            "position_type": p_type,
            "stage":         0,
            "symbol":        symbol,
            "tp1":           None,
            "tp2":           None,
            "tp3":           None,
        }
        log_message(
            f"Auto-registered position {ticket} ({symbol})", "INFO", symbol
        )

    data  = position_tracker[ticket]
    tp1   = data.get("tp1")
    tp2   = data.get("tp2")
    tp3   = data.get("tp3")
    stage = data["stage"]

    # No TP-ladder data — orphan or pre-ladder position; skip adjustment
    if tp1 is None or tp2 is None or tp3 is None:
        return None

    # Determine which levels have been reached based on direction
    if p_type == 0:   # BUY: targets are above entry
        reached_tp1 = current_price >= tp1
        reached_tp2 = current_price >= tp2
        reached_tp3 = current_price >= tp3
    else:              # SELL: targets are below entry
        reached_tp1 = current_price <= tp1
        reached_tp2 = current_price <= tp2
        reached_tp3 = current_price <= tp3

    new_sl = None

    # Process stages in order so all crossed levels are collected in one tick
    if stage < 1 and reached_tp1:
        new_sl = entry
        stage  = 1
        log_message(
            f"Stage 1 | Ticket={ticket} | price reached TP1={tp1:.5f} | "
            f"SL -> breakeven {new_sl:.5f}",
            "INFO", symbol
        )

    if stage < 2 and reached_tp2:
        new_sl = tp1
        stage  = 2
        log_message(
            f"Stage 2 | Ticket={ticket} | price reached TP2={tp2:.5f} | "
            f"SL -> TP1 {new_sl:.5f}",
            "INFO", symbol
        )

    if stage < 3 and reached_tp3:
        new_sl = tp2
        stage  = 3
        log_message(
            f"Stage 3 | Ticket={ticket} | price reached TP3={tp3:.5f} | "
            f"SL -> TP2 {new_sl:.5f}",
            "INFO", symbol
        )

    data["stage"] = stage
    return new_sl


def modify_position_stop_loss(ticket, new_sl):
    """Send SL modification request to MT5."""
    positions = mt5.positions_get(ticket=ticket)
    if not positions:
        log_message(f"Position {ticket} not found for SL modify.", "WARNING")
        return False

    pos = positions[0]
    request = {
        "action":   mt5.TRADE_ACTION_SLTP,
        "symbol":   pos.symbol,
        "position": ticket,
        "sl":       float(new_sl),
        "tp":       float(pos.tp),
        "magic":    MAGIC_NUMBER,
    }
    result = mt5.order_send(request)
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        code = result.retcode if result else "None"
        log_message(f"SL modify failed | Ticket={ticket} | Code={code}", "ERROR")
        return False

    log_message(f"SL modified | Ticket={ticket} | New SL={new_sl:.5f}", "INFO", pos.symbol)
    return True



def _record_closed_trade(ticket: int, symbol: str):
    """
    Records the result of a closed position in zones_db.json.
    Called automatically when a position disappears from MT5.

    Outcome mapping (Fibonacci TP-ladder):
      stage 0 → SL hit before TP1 = LOSS  |  TP4 hit directly = TP4_WIN
      stage 1 → SL hit at breakeven       = BREAKEVEN  |  TP4 hit = TP4_WIN
      stage 2 → SL hit at TP1 level       = LOCKED_TP1 |  TP4 hit = TP4_WIN
      stage 3 → SL hit at TP2 level       = LOCKED_TP2 |  TP4 hit = TP4_WIN

    "Closed via TP4" is detected by comparing close_price to the stored
    take_profit (TP4): if within 5 points of TP4 it is treated as a broker
    TP close (TP4_WIN).  All other closes are SL closes at the current stage.
    """
    data = position_tracker.get(ticket)
    if not data:
        return

    entry  = data["entry_price"]
    tp4    = data["take_profit"]   # broker TP == TP4
    tp1    = data.get("tp1")
    p_type = data["position_type"]
    stage  = data["stage"]

    # Fetch close price from MT5 deal history
    history = mt5.history_deals_get(position=ticket)
    if history:
        last_deal   = history[-1]
        close_price = last_deal.price
        close_time  = str(last_deal.time)
    else:
        close_price = entry
        close_time  = None

    if p_type == 0:   # BUY
        pnl = round(close_price - entry, 5)
    else:              # SELL
        pnl = round(entry - close_price, 5)

    # Detect TP4 close: close_price within 5 points of TP4
    symbol_info = mt5.symbol_info(symbol)
    point       = symbol_info.point if symbol_info else 0.00001
    tp4_tolerance = 5 * point
    closed_via_tp4 = tp4 is not None and abs(close_price - tp4) <= tp4_tolerance

    if closed_via_tp4:
        outcome = "TP4_WIN"
    elif stage == 0:
        outcome = "LOSS"
    elif stage == 1:
        outcome = "BREAKEVEN"
    elif stage == 2:
        outcome = "LOCKED_TP1"
    else:   # stage == 3
        outcome = "LOCKED_TP2"

    zones_db.update_trade_result(symbol, ticket, {
        "close_time":  close_time,
        "close_price": close_price,
        "outcome":     outcome,
        "stage":       stage,
        "pnl_points":  pnl,
    })


def monitor_positions(symbol: str):
    """
    Called every second by the position monitor thread in main.py.
    Checks each open position for this symbol and adjusts SL if needed.
    """
    positions = mt5.positions_get(symbol=symbol)
    if not positions:
        return

    for pos in positions:
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            continue

        current_price = tick.bid if pos.type == 0 else tick.ask
        new_sl        = adjust_stop_loss(pos, current_price)

        if new_sl is not None:
            modify_position_stop_loss(pos.ticket, new_sl)

    # Clean up tracker — فقط tickets تخص هذا الـ symbol
    live_tickets = {p.ticket for p in positions}
    for ticket in list(position_tracker.keys()):
        if position_tracker[ticket].get("symbol") == symbol and ticket not in live_tickets:
            # الصفقة أُغلقت — سجّل النتيجة في zones_db.json
            _record_closed_trade(ticket, symbol)
            clear_position_tracking(ticket)


def register_position_for_tracking(result, symbol, lot, stop_loss,
                                    take_profit, direction,
                                    tp1=None, tp2=None, tp3=None):
    """
    Called by main.py after a market order is filled.

    Args:
        result      : mt5.order_send result object
        direction   : "BUY" or "SELL"
        take_profit : TP4 — broker-level TP (161.8% expansion)
        tp1         : 61.8% expansion level  (internal SL watch-level)
        tp2         : 100%  expansion level  (internal SL watch-level)
        tp3         : 127.2% expansion level (internal SL watch-level)
    """
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        return

    ticket    = result.order
    positions = mt5.positions_get(ticket=ticket)
    if not positions:
        return

    pos    = positions[0]
    p_type = 0 if direction == "BUY" else 1

    initialize_position_tracking(
        ticket        = ticket,
        entry_price   = pos.price_open,
        take_profit   = take_profit,
        stop_loss     = stop_loss,
        position_type = p_type,
        symbol        = symbol,
        tp1           = tp1,
        tp2           = tp2,
        tp3           = tp3,
    )


def register_orphan_positions_on_startup(symbols: list):
    """
    FIX-ORPHAN: Called once at bot startup (from main.py) to register any
    positions that were open before the bot launched (or survived a restart).

    WHY THIS MATTERS:
      Without this fix, positions opened in a previous session are tracked by
      MT5 but invisible to position_tracker.  Two problems follow:
        1. monitor_positions() calls _record_closed_trade() when they close,
           but position_tracker has no entry → zones_db.update_trade_result()
           prints "[WARNING] no record found for Ticket=XXXXXX" and the result
           is never stored.
        2. The TP-ladder SL logic (adjust_stop_loss) is bypassed for these
           positions because they are not in position_tracker.

    HOW IT WORKS:
      For each symbol, reads all currently open MT5 positions.  For each ticket
      not already in position_tracker, calls initialize_position_tracking() with
      the live MT5 position data (price_open, sl, tp, type).  Stage is set to 0
      and tp1/tp2/tp3 are set to None.

    SIDE EFFECT:
      Orphan positions resume at stage 0 with NO TP-ladder data, so
      adjust_stop_loss() will return None for them (no SL moves) until
      tp1/tp2/tp3 are populated.

    TODO: Optionally recover tp1/tp2/tp3 from zones_db.json by ticket number.
      Look up the trade record via zones_db and read the stored tp1/tp2/tp3
      fields from trade_data.  This would allow orphan positions to resume
      full TP-ladder tracking after a restart.
    """
    if not symbols:
        return

    for symbol in symbols:
        positions = mt5.positions_get(symbol=symbol)
        if not positions:
            continue

        for pos in positions:
            if pos.ticket in position_tracker:
                continue   # already registered (e.g. filled this session)

            p_type = pos.type   # 0 = BUY, 1 = SELL

            # tp1/tp2/tp3 are None for orphans — no TP-ladder data available
            # from the MT5 position object.  See TODO above to recover from DB.
            initialize_position_tracking(
                ticket        = pos.ticket,
                entry_price   = pos.price_open,
                take_profit   = pos.tp,
                stop_loss     = pos.sl,
                position_type = p_type,
                symbol        = symbol,
                tp1           = None,
                tp2           = None,
                tp3           = None,
            )
            log_message(
                f"[ORPHAN] Startup registration | Ticket={pos.ticket} | "
                f"{'BUY' if p_type == 0 else 'SELL'} | "
                f"Entry={pos.price_open} | SL={pos.sl} | TP={pos.tp} | "
                f"tp1/tp2/tp3=None (no ladder data — see TODO in docstring)",
                "WARNING", symbol
            )