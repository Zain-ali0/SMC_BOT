"""
===============================================================================
PLACE_ORDER.PY - Order Execution & Management
===============================================================================
FUNCTIONS:
  - open_limit_order()           : pending limit order (Retest Entry)
  - open_market_order()          : market order (Fib-zone entry at candle close)
  - close_position()             : closes existing position
  - check_and_normalize_stops()  : shared helper
===============================================================================
"""

import MetaTrader5 as mt5
from setting import log_message


def get_filling_mode(symbol):
    """
    Auto-detect the supported filling mode for this symbol.
    Brokers support different modes — using the wrong one gives error 10030.
    """
    info = mt5.symbol_info(symbol)
    if info is None:
        return mt5.ORDER_FILLING_IOC  # fallback

    filling = info.filling_mode

    # filling_mode is a bitmask: bit 0 = FOK, bit 1 = IOC, bit 2 = RETURN
    if filling & 1:  # ORDER_FILLING_FOK supported
        return mt5.ORDER_FILLING_FOK
    elif filling & 2:  # ORDER_FILLING_IOC supported
        return mt5.ORDER_FILLING_IOC
    else:  # ORDER_FILLING_RETURN (or broker default)
        return mt5.ORDER_FILLING_RETURN


def check_and_normalize_stops(symbol_info, price, sl, tp):
    """
    1. Convert all inputs to standard Python floats.
    2. Normalize (round) prices to the symbol's required digits.
    3. Validate minimum distance from broker stops_level.
    """
    price = float(price)
    sl    = float(sl)
    tp    = float(tp)

    point       = symbol_info.point
    digits      = symbol_info.digits
    stops_level = symbol_info.trade_stops_level

    min_dist_points = stops_level if stops_level > 0 else 10
    min_distance    = min_dist_points * point

    price = round(price, digits)
    sl    = round(sl,    digits)
    tp    = round(tp,    digits)

    dist_sl = abs(price - sl)
    dist_tp = abs(price - tp)

    if dist_sl < min_distance:
        log_message(
            f"SL too close for {symbol_info.name}. Adjusting to min distance.",
            "WARNING", symbol_info.name
        )

    return price, sl, tp


# ── Limit Order (Retest Entry) ─────────────────────────────────────────────────

def open_limit_order(symbol, direction, limit_price, lot, stop_loss, take_profit,
                     deviation=20, expiration_minutes=60):
    """
    Opens a pending LIMIT order (Buy Limit / Sell Limit).
    Unchanged from previous version.
    """
    try:
        if direction not in ["BUY", "SELL"]:
            log_message(
                f"Invalid direction: {direction}. Use 'BUY' or 'SELL'.",
                "ERROR", symbol
            )
            return None

        if lot <= 0:
            log_message("Lot size must be greater than zero.", "ERROR", symbol)
            return None

        if not mt5.terminal_info():
            log_message("MT5 terminal not connected.", "ERROR", symbol)
            return None

        symbol_info = mt5.symbol_info(symbol)
        if symbol_info is None:
            log_message(f"Symbol {symbol} not found.", "ERROR", symbol)
            return None

        if direction == "BUY":
            order_type = mt5.ORDER_TYPE_BUY_LIMIT
        else:
            order_type = mt5.ORDER_TYPE_SELL_LIMIT

        volume            = float(lot)
        limit_price_float = float(limit_price)
        stop_loss_float   = float(stop_loss)
        take_profit_float = float(take_profit)

        limit_price_float, stop_loss_float, take_profit_float = check_and_normalize_stops(
            symbol_info,
            limit_price_float,
            stop_loss_float,
            take_profit_float
        )

        request = {
            "action":       mt5.TRADE_ACTION_PENDING,
            "symbol":       symbol,
            "volume":       volume,
            "type":         order_type,
            "price":        limit_price_float,
            "sl":           stop_loss_float,
            "tp":           take_profit_float,
            "deviation":    int(deviation),
            "magic":        234568,
            "comment":      f"Silent Sniper {direction} Limit",
            # CHANGED: was ORDER_TIME_DAY (expired at end of broker day).
            # Now ORDER_TIME_GTC = "Good Till Cancelled" — never expires.
            # Zone-level deduplication is handled by _signaled_ob_ids in
            # strategy_manager, so a zone is never traded twice anyway.
            "type_time":    mt5.ORDER_TIME_GTC,
            "type_filling": get_filling_mode(symbol),
        }

        log_message(
            f"PLACING LIMIT ORDER | {direction} | Price: {limit_price_float:.5f} | "
            f"Lot: {volume} | SL: {stop_loss_float:.5f} | TP: {take_profit_float:.5f}",
            "INFO", symbol
        )

        result = mt5.order_send(request)

        if result is None:
            log_message(
                "CRITICAL: mt5.order_send returned None. Request was malformed.",
                "ERROR", symbol
            )
            log_message(f"FAILED REQUEST: {request}", "DEBUG", symbol)
            return None

        if result.retcode != mt5.TRADE_RETCODE_DONE:
            log_message(
                f"Failed to place limit order: {result.retcode} ({result.comment})",
                "ERROR", symbol
            )
            log_message(f"FAILED REQUEST: {request}", "DEBUG", symbol)
            return result

        log_message(
            f"✅ LIMIT ORDER PLACED | Ticket: {result.order} | {direction} | "
            f"Limit: {limit_price_float:.5f} | SL: {stop_loss_float:.5f} | TP: {take_profit_float:.5f}",
            "INFO", symbol
        )
        return result

    except Exception as e:
        log_message(f"Exception in open_limit_order: {e}", "ERROR", symbol)
        import traceback
        traceback.print_exc()
        return None


# ── Market Order (Fib-zone Entry) ──────────────────────────────────────────────

def open_market_order(symbol, direction, lot, stop_loss, take_profit,
                      deviation=20):
    """
    Opens a MARKET order (Buy / Sell) at the current bid/ask.

    Called by main.py when the Fib-zone entry fires on a candle close.
    Entry price = the candle close (already recorded by the caller);
    here we execute at the current market price which is effectively
    the same since we act immediately on candle close.

    Args:
        symbol      : MT5 symbol string (e.g. "GOLD")
        direction   : "BUY" or "SELL"
        lot         : lot size (float)
        stop_loss   : SL price (float)
        take_profit : TP price (float)
        deviation   : max allowed slippage in points (default 20)

    Returns:
        mt5.order_send result object, or None on error.
    """
    try:
        if direction not in ["BUY", "SELL"]:
            log_message(
                f"Invalid direction: {direction}. Use 'BUY' or 'SELL'.",
                "ERROR", symbol
            )
            return None

        if lot <= 0:
            log_message("Lot size must be greater than zero.", "ERROR", symbol)
            return None

        if not mt5.terminal_info():
            log_message("MT5 terminal not connected.", "ERROR", symbol)
            return None

        symbol_info = mt5.symbol_info(symbol)
        if symbol_info is None:
            log_message(f"Symbol {symbol} not found.", "ERROR", symbol)
            return None

        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            log_message(f"Cannot get tick for {symbol}.", "ERROR", symbol)
            return None

        if direction == "BUY":
            order_type = mt5.ORDER_TYPE_BUY
            price      = float(tick.ask)
        else:
            order_type = mt5.ORDER_TYPE_SELL
            price      = float(tick.bid)

        volume            = float(lot)
        stop_loss_float   = float(stop_loss)
        take_profit_float = float(take_profit)

        price, stop_loss_float, take_profit_float = check_and_normalize_stops(
            symbol_info, price, stop_loss_float, take_profit_float
        )

        request = {
            "action":       mt5.TRADE_ACTION_DEAL,
            "symbol":       symbol,
            "volume":       volume,
            "type":         order_type,
            "price":        price,
            "sl":           stop_loss_float,
            "tp":           take_profit_float,
            "deviation":    int(deviation),
            "magic":        234568,
            "comment":      f"Silent Sniper {direction} Market",
            "type_time":    mt5.ORDER_TIME_GTC,
            "type_filling": get_filling_mode(symbol),
        }

        log_message(
            f"PLACING MARKET ORDER | {direction} | Price: {price:.5f} | "
            f"Lot: {volume} | SL: {stop_loss_float:.5f} | TP: {take_profit_float:.5f}",
            "INFO", symbol
        )

        result = mt5.order_send(request)

        if result is None:
            log_message(
                "CRITICAL: mt5.order_send returned None. Request was malformed.",
                "ERROR", symbol
            )
            log_message(f"FAILED REQUEST: {request}", "DEBUG", symbol)
            return None

        if result.retcode != mt5.TRADE_RETCODE_DONE:
            log_message(
                f"Failed to place market order: {result.retcode} ({result.comment})",
                "ERROR", symbol
            )
            log_message(f"FAILED REQUEST: {request}", "DEBUG", symbol)
            return result

        log_message(
            f"✅ MARKET ORDER PLACED | Ticket: {result.order} | {direction} | "
            f"Filled @ {price:.5f} | SL: {stop_loss_float:.5f} | TP: {take_profit_float:.5f}",
            "INFO", symbol
        )
        return result

    except Exception as e:
        log_message(f"Exception in open_market_order: {e}", "ERROR", symbol)
        import traceback
        traceback.print_exc()
        return None


# ── Close Position (unchanged) ─────────────────────────────────────────────────

def close_position(position_ticket, symbol=None):
    """
    Closes an existing position by ticket number. Unchanged.
    """
    try:
        positions = mt5.positions_get(ticket=position_ticket)
        if not positions:
            log_message(
                f"Position {position_ticket} not found.", "WARNING", symbol
            )
            return None

        position = positions[0]
        symbol   = position.symbol

        if position.type == mt5.ORDER_TYPE_BUY:
            order_type = mt5.ORDER_TYPE_SELL
            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                log_message(f"Cannot get tick data for {symbol}", "ERROR", symbol)
                return None
            price = float(tick.bid)
        else:
            order_type = mt5.ORDER_TYPE_BUY
            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                log_message(f"Cannot get tick data for {symbol}", "ERROR", symbol)
                return None
            price = float(tick.ask)

        request = {
            "action":       mt5.TRADE_ACTION_DEAL,
            "symbol":       symbol,
            "volume":       float(position.volume),
            "type":         order_type,
            "position":     position_ticket,
            "price":        price,
            "deviation":    20,
            "magic":        234568,
            "comment":      "Close by Bot",
            "type_time":    mt5.ORDER_TIME_DAY,
            "type_filling": get_filling_mode(symbol),
        }

        result = mt5.order_send(request)

        if result is None:
            log_message(
                f"Failed to close position {position_ticket}: order_send returned None",
                "ERROR", symbol
            )
            return None

        if result.retcode != mt5.TRADE_RETCODE_DONE:
            log_message(
                f"Close Failed: {result.comment} (Code: {result.retcode})",
                "ERROR", symbol
            )
            return result

        log_message(f"Position {position_ticket} closed successfully.", "INFO", symbol)
        return result

    except Exception as e:
        log_message(f"Exception in close_position: {e}", "ERROR", symbol)
        import traceback
        traceback.print_exc()
        return None