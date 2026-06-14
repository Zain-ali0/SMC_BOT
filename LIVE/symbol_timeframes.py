"""
===============================================================================
SYMBOL TIMEFRAMES & RISK CONFIGURATION
===============================================================================
PURPOSE:
  Single source of truth for ALL trading parameters.
  Every module imports from here – nothing hardcoded elsewhere.

ADDED (aligned with test_2.py):
  - Confluence scoring constants (MIN_SCORE, RETR_MIN, RETR_MAX)
  - Fib reversal confirmation (FIB_REVERSAL_ENABLED, FIB_REVERSAL_MIN_DEPTH)
  - Lookforward window (FIB_ENTRY_LOOKFORWARD)
  - Session filter (ALLOWED_SESSIONS)

SYMBOLS (30 total):
  Metals: XAUUSD.ecn, XAGUSD.ecn, XPTUSD.ecn, COPPER.ecn
  Forex Majors: EURUSD.ecn, GBPUSD.ecn, USDJPY.ecn, USDCAD.ecn, USDCHF.ecn, AUDUSD.ecn, NZDUSD.ecn
  Forex Crosses: GBPJPY.ecn, EURJPY.ecn, AUDJPY.ecn, CADJPY.ecn, NZDJPY.ecn, CHFJPY.ecn
  US Indices: US30.ecn, US100.ecn, US500.ecn
  EU/Asia Indices: GER40.ecn, UK100.ecn, FRA40.ecn, JPN225.ecn, AUS200.ecn, HK50.ecn
  Commodities: USOIL.ecn, UKOIL.ecn, NATGAS.ecn
  Crypto: BTCUSD.ecn, ETHUSD.ecn
===============================================================================
"""

# =============================================================================
# ACTIVE SYMBOLS (30)
# =============================================================================
SYMBOLS = [
    # Metals
    "XAUUSD.ecn",
    #"XAGUSD.ecn",
    #"XPTUSD.ecn",
    #"COPPER.ecn",
    # Forex Majors
    # "EURUSD.ecn",
    # "GBPUSD.ecn",
    # "USDJPY.ecn",
    # "USDCAD.ecn",
    # "USDCHF.ecn",
    # "AUDUSD.ecn",
    # "NZDUSD.ecn",
    # # Forex Crosses
    # "GBPJPY.ecn",
    # "EURJPY.ecn",
    # "AUDJPY.ecn",
    # "CADJPY.ecn",
    # "NZDJPY.ecn",
    # "CHFJPY.ecn",
    # US Indices
    #"US30.ecn",
    # "US100.ecn",
    # #"US500.ecn",
    # # European / Asian Indices
    # #"GER40.ecn",
    # "UK100.ecn",
    # #"FRA40.ecn",
    # #"JPN225.ecn",
    # #"AUS200.ecn",
    # "HK50.ecn",
    # # Commodities
    # #"USOIL.ecn",
    # #"UKOIL.ecn",
    # #"NATGAS.ecn",
    # # Crypto
    #"BTCUSD.ecn",
    #"ETHUSD.ecn",
]

# =============================================================================
# GLOBAL STRATEGY PARAMETERS (aligned with test_2.py)
# =============================================================================

# Confluence Scoring
MIN_SCORE = 4                # minimum total score to allow entry (0-8)
RETR_MIN = 20.0              # minimum Fibonacci retracement % to be "in zone"
RETR_MAX = 90.0              # maximum Fibonacci retracement %

# Fib Reversal Confirmation
FIB_REVERSAL_ENABLED = True
FIB_REVERSAL_MIN_DEPTH = 30.0   # previous bar must be at least this deep (%)

# Lookforward Window (max bars after BOS to wait for entry)
FIB_ENTRY_LOOKFORWARD = 700     # 700 * 15m = ~7.3 days

# Session Filter (only these sessions are allowed – using broker time)
ALLOWED_SESSIONS = ["LONDON_KZ", "LONDON_LATE", "NY_KZ", "NY_LATE"]

# Global Safety Limit
MAX_CONCURRENT_POSITIONS = 3

# Risk / Reward (1:2)
RISK_REWARD = 2.0

# =============================================================================
# FIXED LOT – Per‑Symbol Configuration
# =============================================================================
_FIXED_CONFIG = {
    # Metals
    "XAUUSD.ecn": {"lot": 0.2},
    "XAGUSD.ecn": {"lot": 0.2},
    "XPTUSD.ecn": {"lot": 0.1},
    "COPPER.ecn": {"lot": 0.1},
    # Forex Majors
    "EURUSD.ecn": {"lot": 0.1},
    "GBPUSD.ecn": {"lot": 0.1},
    "USDJPY.ecn": {"lot": 0.1},
    "USDCAD.ecn": {"lot": 0.1},
    "USDCHF.ecn": {"lot": 0.1},
    "AUDUSD.ecn": {"lot": 0.1},
    "NZDUSD.ecn": {"lot": 0.1},
    # Forex Crosses
    "GBPJPY.ecn": {"lot": 0.1},
    "EURJPY.ecn": {"lot": 0.1},
    "AUDJPY.ecn": {"lot": 0.1},
    "CADJPY.ecn": {"lot": 0.1},
    "NZDJPY.ecn": {"lot": 0.1},
    "CHFJPY.ecn": {"lot": 0.1},
    # US Indices
    "US30.ecn":   {"lot": 0.1},
    "US100.ecn":  {"lot": 0.1},
    "US500.ecn":  {"lot": 0.1},
    # European / Asian Indices
    "GER40.ecn":  {"lot": 0.1},
    "UK100.ecn":  {"lot": 0.1},
    "FRA40.ecn":  {"lot": 0.1},
    "JPN225.ecn": {"lot": 0.1},
    "AUS200.ecn": {"lot": 0.1},
    "HK50.ecn":   {"lot": 0.1},
    # Commodities
    "USOIL.ecn":  {"lot": 0.1},
    "UKOIL.ecn":  {"lot": 0.1},
    "NATGAS.ecn": {"lot": 0.1},
    # Crypto (smaller lot due to volatility)
    "BTCUSD.ecn": {"lot": 0.01},
    "ETHUSD.ecn": {"lot": 0.01},
}

def get_fixed_lot(symbol: str) -> float:
    return _FIXED_CONFIG.get(symbol, {}).get("lot", 0.01)

# =============================================================================
# ZONE / SCAN TIMEFRAMES (all use 15m – can be overridden per symbol)
# =============================================================================
def get_zone_tf(symbol: str) -> str:
    return "15m"

def get_zone_poll_sec(symbol: str) -> int:
    return 60

def get_zone_candles(symbol: str) -> int:
    return 200

# =============================================================================
# BIAS DETECTION TIMEFRAMES (unused when bias filter is disabled)
# =============================================================================
def get_bias_tf(symbol: str) -> str:
    return "4h"

def get_bias_candles(symbol: str) -> int:
    return 100

def get_bias_interval_sec(symbol: str) -> int:
    return 14400

# =============================================================================
# SWING DETECTION
# =============================================================================
def get_swing_length(symbol: str) -> int:
    return 5   # same for all symbols

# =============================================================================
# STOP-LOSS BUFFER (used in liquidity SL – not used for Fib entry)
# =============================================================================
def get_sl_buffer(symbol: str) -> float:
    # Default 2.0; can adjust per symbol if needed
    return 2.0

# =============================================================================
# ENTRY PADDING (unused in Fib entry)
# =============================================================================
def get_entry_padding(symbol: str) -> float:
    return 0.0

# =============================================================================
# CONVENIENCE
# =============================================================================
def get_all_symbols() -> list:
    return list(SYMBOLS)

def get_max_concurrent_positions() -> int:
    return MAX_CONCURRENT_POSITIONS