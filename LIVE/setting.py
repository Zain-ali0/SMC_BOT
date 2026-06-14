import os
import MetaTrader5 as mt5
import pandas as pd
import time
from datetime import datetime, timezone, timedelta

BIAS_FILTER = True


# ══════════════════════════════════════════════════════════════════════════════
# BROKER TIME HELPER
# ══════════════════════════════════════════════════════════════════════════════

def get_broker_time() -> datetime:
    """
    Returns the current broker server time as a naive datetime.

    MT5 timestamps (candles, ticks) are all measured from the broker's
    own epoch — NOT from the UTC epoch.  Using datetime.now(utc) would
    introduce an offset when the broker is on a non-UTC timezone (e.g.
    XM Global uses EET = UTC+2 / UTC+3 in DST).

    We read the latest tick time and convert it with utcfromtimestamp()
    so that the result is in the SAME reference frame as the candle
    timestamps returned by copy_rates_from_pos().  This makes "now" and
    "today" always consistent with the candle data — regardless of the
    timezone of the machine running the bot.

    Falls back to datetime.utcnow() if MT5 is unavailable.
    """
    try:
        tick = mt5.symbol_info_tick("EURUSD")
        if tick and tick.time:
            return datetime.utcfromtimestamp(tick.time)
    except Exception:
        pass
    return datetime.utcnow()   # fallback (offline / tests)


# ══════════════════════════════════════════════════════════════════════════════
# PERSISTENT FIRST-START TIMESTAMP
# ══════════════════════════════════════════════════════════════════════════════

_FIRST_START_MARKER = "FIRST_START:"
_FIRST_START_FILE   = "history_log.txt"

def get_or_set_first_start() -> datetime:
    """
    Returns the bot's original first-start time (broker time, naive datetime).

    On the very first run (or if history_log.txt was deleted):
      - Reads current broker time via get_broker_time()
      - Writes a marker line "FIRST_START:YYYY-MM-DD HH:MM:SS" to history_log.txt
      - Returns that time

    On every subsequent restart:
      - Scans history_log.txt for the FIRST_START marker
      - Parses and returns the original time (unchanged)

    This means the startup_time cutoff in StrategyManager is always anchored
    to the bot's original launch — not reset on every restart.
    To reset: delete history_log.txt and restart the bot.
    """
    # Try to read existing marker
    try:
        if os.path.exists(_FIRST_START_FILE):
            with open(_FIRST_START_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith(_FIRST_START_MARKER):
                        ts_str = line[len(_FIRST_START_MARKER):]
                        return datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
    except Exception:
        pass

    # Not found — write it now
    now = get_broker_time()
    try:
        with open(_FIRST_START_FILE, "a", encoding="utf-8") as f:
            f.write(f"{_FIRST_START_MARKER}{now.strftime('%Y-%m-%d %H:%M:%S')}\n")
    except Exception as e:
        log_message(f"[SETTING] Could not write FIRST_START marker: {e}", "WARNING")

    return now


def log_message(message, level="INFO", symbol=None):
    levels = {"INFO": True, "DEBUG": True, "ERROR": True, "WARNING": True}
    if levels.get(level, False):
        symbol_str = f"[{symbol}]" if symbol else "[SYSTEM]"
        print(f"[{level}] {symbol_str}: {message}")

MT5_ACCOUNT = {"login" :2002074298 , "password": "zain@Poilkmn7", "server": "JustMarkets-Demo"}


def connect_mt5(retries=3, retry_delay=5):
    if mt5.initialize():
        log_message("MT5 already initialized.", "DEBUG")
    else:
        log_message(f"Failed to initialize MT5: {mt5.last_error()}", "ERROR")
        return False
    
    for attempt in range(1, retries + 1):
        if mt5.login(MT5_ACCOUNT["login"], password=MT5_ACCOUNT["password"], server=MT5_ACCOUNT["server"]):
            log_message("Connected to MT5 successfully.", "INFO")
            return True
        else:
            log_message(f"Attempt {attempt} failed to log in: {mt5.last_error()}", "ERROR")
            if attempt < retries:
                time.sleep(retry_delay)
    
    mt5.shutdown()
    return False


def fetch_candles(symbol, timeframe_str, num_candles=100, target_time=None, offset=0):
    tf_map = {
        "1m":  mt5.TIMEFRAME_M1,  "1M":  mt5.TIMEFRAME_M1,
        "3m":  mt5.TIMEFRAME_M3,  "3M":  mt5.TIMEFRAME_M3,   # ← ADDED: M3 entry TF
        "5m":  mt5.TIMEFRAME_M5,  "5M":  mt5.TIMEFRAME_M5,
        "15m": mt5.TIMEFRAME_M15, "15M": mt5.TIMEFRAME_M15,
        "1h":  mt5.TIMEFRAME_H1,  "1H":  mt5.TIMEFRAME_H1,
        "4h":  mt5.TIMEFRAME_H4,  "4H":  mt5.TIMEFRAME_H4,
        "1d":  mt5.TIMEFRAME_D1,  "1D":  mt5.TIMEFRAME_D1,
    }
    
    timeframe = tf_map.get(timeframe_str, mt5.TIMEFRAME_M15)
    
    try:
        if target_time:
            rates = mt5.copy_rates_from(symbol, timeframe, target_time, num_candles)
        else:
            rates = mt5.copy_rates_from_pos(symbol, timeframe, offset, num_candles)
            
        if rates is None or len(rates) == 0:
            log_message(f"No candles received for {symbol} (market may be closed)", "WARNING", symbol)
            return None

        df = pd.DataFrame(rates)
        df['time'] = pd.to_datetime(df['time'], unit='s')
        
        if 'tick_volume' in df.columns:
            df = df.rename(columns={'tick_volume': 'volume'})
        elif 'real_volume' in df.columns:
            df = df.rename(columns={'real_volume': 'volume'})
            
        if 'volume' not in df.columns:
            df['volume'] = 0

        required_cols = ['time', 'open', 'high', 'low', 'close', 'volume']
        if not all(col in df.columns for col in required_cols):
            log_message(f"Missing required columns: {list(df.columns)}", "ERROR", symbol)
            return None

        df = df[required_cols]
        df.columns = [c.lower() for c in df.columns]
        return df

    except Exception as e:
        log_message(f"Exception in fetch_candles: {e}", "ERROR", symbol)
        return None


def calculate_lot_size(symbol, risk_percent, stop_loss, entry_price):
    try:
        account_info = mt5.account_info()
        if not account_info:
            return 0.01
        
        balance = account_info.balance
        risk_amount = balance * (risk_percent / 100.0)
        
        symbol_info = mt5.symbol_info(symbol)
        if not symbol_info:
            return 0.01

        contract_size = symbol_info.trade_contract_size
        sl_distance = abs(entry_price - stop_loss)
        
        if sl_distance == 0:
            return symbol_info.volume_min

        raw_lot = risk_amount / (sl_distance * contract_size)
        
        step = symbol_info.volume_step
        min_lot = symbol_info.volume_min
        max_lot = symbol_info.volume_max
        
        lot = round(raw_lot / step) * step
        if lot < min_lot:
            lot = min_lot
        elif lot > max_lot:
            lot = max_lot
            
        return float("{:.2f}".format(lot))

    except Exception as e:
        log_message(f"Lot Calc Error: {e}", "ERROR", symbol=symbol)
        return 0.01


# ==============================================================================
# MARKET OPEN/CLOSE HELPERS (Hibernate Mode)
# ==============================================================================

def is_market_open(symbol: str, max_tick_age_seconds: int = 120) -> bool:
    info = mt5.symbol_info(symbol)
    if info is None:
        return False
    if getattr(info, "trade_mode", 0) in (0, 3):
        return False
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        return False
    now = datetime.now(timezone.utc).timestamp()
    tick_age = now - float(tick.time)
    if tick_age > max_tick_age_seconds:
        return False
    return True


def estimate_seconds_until_next_forex_open_utc(now_utc: datetime) -> int:
    now_utc = now_utc.astimezone(timezone.utc)
    wd = now_utc.weekday()
    if wd == 5:
        target = (now_utc + timedelta(days=1)).replace(hour=22, minute=0, second=0, microsecond=0)
        return max(0, int((target - now_utc).total_seconds()))
    if wd == 6:
        target = now_utc.replace(hour=22, minute=0, second=0, microsecond=0)
        if now_utc < target:
            return max(0, int((target - now_utc).total_seconds()))
        return 0
    return 0


def format_seconds_hms(seconds: int) -> str:
    seconds = max(0, int(seconds))
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def sleep_until_market_open(symbol: str, check_every_seconds: int = 60, announce_word: str = "LOKK"):
    while True:
        if is_market_open(symbol):
            log_message("Market is OPEN again. Resuming.", "INFO", symbol)
            return
        now_utc = datetime.now(timezone.utc)
        eta_sec = estimate_seconds_until_next_forex_open_utc(now_utc)
        eta_str = format_seconds_hms(eta_sec) if eta_sec > 0 else "UNKNOWN"
        log_message(f"Market is CLOSED. Hibernate mode... ({announce_word}) | ETA to open (UTC, approx): {eta_str}", "WARNING", symbol)
        time.sleep(check_every_seconds)


def wait_for_market_open_on_startup(symbols, check_every_seconds: int = 60, announce_word: str = "LOKK"):
    if not symbols:
        return
    while True:
        open_any = False
        for s in symbols:
            if is_market_open(s):
                open_any = True
                break
        if open_any:
            log_message("Startup check: market is OPEN. Starting system.", "INFO")
            return
        now_utc = datetime.now(timezone.utc)
        eta_sec = estimate_seconds_until_next_forex_open_utc(now_utc)
        eta_str = format_seconds_hms(eta_sec) if eta_sec > 0 else "UNKNOWN"
        log_message(f"Startup check: market is CLOSED. Waiting... ({announce_word}) | ETA to open (UTC, approx): {eta_str}", "WARNING")
        time.sleep(check_every_seconds)