#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
═══════════════════════════════════════════════════════════════════════════════
 QUANTUM ULTIMATE v3.0 — Asymmetric Swing Trading Intelligence System
═══════════════════════════════════════════════════════════════════════════════
 מערכת סריקה כמותית מוסדית לאיתור מניות עם פוטנציאל מתמטי, מבני ותזרימי
 לזינוק של +100% ומעלה בטווח של שבועיים עד ארבעה חודשים, תוך הגבלת סיכון
 קשיחה בצד השלילי (Asymmetric Risk/Reward).

 מצבי הפעלה (Dual-Mode):
   1. אפליקציית Streamlit אינטראקטיבית (עברית, RTL, מותאמת מובייל):
        streamlit run quantum_ultimate.py
   2. מצב CLI אוטומטי (Cron / רקע, כולל התראות Telegram ורישום ל-DB):
        python quantum_ultimate.py --cli [--universe broad] [--min-score 65]
        python quantum_ultimate.py --cli --audit   (ביקורת ביצועים היסטורית)

 מודולים:
   • פילטר משטר שוק מאקרו (רמזור SPY/VIX)
   • מנוע זיהוי תבניות: High Tight Flag, TTM Squeeze, Wyckoff Spring,
     Episodic Pivot, Short Squeeze Dynamic
   • מנוע ניקוד קונפלואנס משוקלל (0–100)
   • ניהול סיכונים וחישוב גודל פוזיציה דינמי
   • מועצת AI רב-סוכנית (Gemini 2.5 Flash) עם Fallback כמותי מלא
   • יומן SQLite לומד-עצמית + מעקב ביצועים (Win Rate, TP1/TP2/SL)
   • משגר התראות Telegram

 © Quantum Capital Research — לשימוש מחקרי/חינוכי. אין לראות בפלט ייעוץ השקעות.
═══════════════════════════════════════════════════════════════════════════════
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

try:
    import yfinance as yf
except ImportError as _e:  # pragma: no cover
    yf = None
    print("שגיאה: הספרייה yfinance אינה מותקנת. הרץ: pip install yfinance", file=sys.stderr)

try:
    import pandas_ta as ta  # noqa: F401  (משמש כהאצה אופציונלית; קיים Fallback מלא)
    HAS_PANDAS_TA = True
except Exception:
    HAS_PANDAS_TA = False

try:
    from tabulate import tabulate
    HAS_TABULATE = True
except ImportError:
    HAS_TABULATE = False

# ──────────────────────────────────────────────────────────────────────────────
# הגדרות גלובליות ולוגים
# ──────────────────────────────────────────────────────────────────────────────

APP_NAME = "Quantum Ultimate v3.0"
DB_PATH = os.environ.get("QUANTUM_DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "quantum_journal.db"))
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quantum_config.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("quantum")


@dataclass
class QuantumConfig:
    """קונפיגורציית-על של המערכת — כל הפרמטרים הכמותיים במקום אחד."""

    # ── יקום סריקה ונזילות ──
    min_price: float = 0.70
    max_price: float = 500.00
    min_avg_dollar_volume: float = 1_000_000.0   # מסנן נזילות: 20 ימים
    history_period: str = "1y"
    max_workers: int = 12

    # ── משטר שוק (רמזור) ──
    vix_green_max: float = 22.0
    vix_yellow_max: float = 28.0

    # ── High Tight Flag ──
    htf_runup_pct: float = 0.70          # ראלי מקדים ≥ 70%
    htf_runup_window: int = 40           # בתוך 40 ימי מסחר
    htf_max_depth: float = 0.22          # עומק דגל ≤ 22%
    htf_breakout_rvol: float = 1.8

    # ── TTM Squeeze ──
    squeeze_bb_len: int = 20
    squeeze_bb_std: float = 2.0
    squeeze_kc_len: int = 20
    squeeze_kc_mult: float = 1.5
    squeeze_fire_rvol: float = 2.0

    # ── Wyckoff Spring ──
    spring_support_lookback: int = 20
    spring_recent_bars: int = 4
    spring_close_position: float = 0.70  # סגירה ב-30% העליונים של הנר

    # ── Episodic Pivot ──
    ep_min_gap: float = 0.07             # גאפ ≥ 7%
    ep_min_surge: float = 0.12           # או זינוק יומי ≥ 12%
    ep_min_rvol: float = 3.5

    # ── Short Squeeze ──
    squeeze_min_short_float: float = 0.18
    squeeze_min_cmf: float = 0.15

    # ── ניקוד וסינון ──
    min_score: int = 65

    # ── ניהול סיכונים ──
    atr_stop_mult: float = 2.0
    swing_low_buffer: float = 0.985
    tp1_pct: float = 0.35
    tp2_pct: float = 1.00
    min_rr: float = 2.2

    # ── אינטגרציות ──
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""


def load_config() -> QuantumConfig:
    """טוען קונפיגורציה: ברירות מחדל ← משתני סביבה ← קובץ quantum_config.json."""
    cfg = QuantumConfig()
    cfg.gemini_api_key = os.environ.get("GEMINI_API_KEY", "")
    cfg.telegram_bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    cfg.telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            for key, value in data.items():
                if hasattr(cfg, key) and value not in (None, ""):
                    setattr(cfg, key, value)
    except Exception as exc:
        log.warning("טעינת קובץ הקונפיגורציה נכשלה (%s) — ממשיך עם ברירות מחדל.", exc)
    return cfg


def save_config_secrets(gemini_key: str, tg_token: str, tg_chat: str) -> bool:
    """שומר מפתחות API לקובץ קונפיגורציה מקומי (לשימוש חוזר בין ריצות)."""
    try:
        data: Dict[str, Any] = {}
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        data.update({
            "gemini_api_key": gemini_key,
            "telegram_bot_token": tg_token,
            "telegram_chat_id": tg_chat,
        })
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        return True
    except Exception as exc:
        log.error("שמירת הקונפיגורציה נכשלה: %s", exc)
        return False


# ──────────────────────────────────────────────────────────────────────────────
# מודול 1: יקום השוק (Universe)
# ──────────────────────────────────────────────────────────────────────────────

LEVERAGED_ETFS: List[str] = [
    "TQQQ", "SOXL", "SPXL", "UPRO", "TNA", "LABU", "FNGU", "TECL", "UDOW",
    "NVDL", "TSLL", "CONL", "BITX", "MSTU", "USD", "ROM", "UYG", "ERX",
    "NUGT", "JNUG", "BOIL", "UCO", "AGQ", "YINN", "EDC", "WEBL", "DPST",
    "FAS", "CURE", "NAIL", "DFEN", "UMDD", "URTY", "MIDU", "RETL", "PILL",
]

FAST_UNIVERSE: List[str] = sorted(set([
    # מגה-טק ומומנטום מוביל
    "NVDA", "AMD", "TSLA", "META", "AAPL", "MSFT", "GOOGL", "AMZN", "AVGO",
    "PLTR", "SMCI", "ARM", "MU", "TSM", "QCOM", "MRVL", "CRWD", "PANW",
    "NET", "DDOG", "SNOW", "SHOP", "COIN", "HOOD", "SOFI", "SQ", "PYPL",
    "UBER", "ABNB", "DASH", "RBLX", "U", "APP", "TTD", "CELH", "ELF",
    # AI, שבבים ותשתית
    "VRT", "ANET", "ALAB", "CRDO", "AAOI", "COHR", "LITE", "ONTO", "CLS",
    "MOD", "POWL", "VST", "CEG", "TLN", "OKLO", "SMR", "NNE", "LEU",
    # ביוטק ותנודתיים
    "VKTX", "ALT", "CRSP", "NTLA", "BEAM", "RXRX", "TMDX", "ARDX", "CPRX",
    "AXSM", "SAVA", "IOVA", "MDGL", "KRYS", "ACAD",
    # קריפטו וכרייה
    "MSTR", "MARA", "RIOT", "CLSK", "HUT", "WULF", "IREN", "CORZ", "BTBT",
    "CIFR", "BITF", "HIVE",
    # חלל, ביטחון ו-EV
    "RKLB", "ASTS", "LUNR", "RDW", "ACHR", "JOBY", "RIVN", "LCID", "PONY",
    "AXON", "KTOS", "AVAV", "PL",
    # צמיחה, צריכה ופיננסים
    "DKNG", "AFRM", "UPST", "TOST", "NU", "MELI", "SE", "GRAB", "CVNA",
    "W", "GME", "AMC", "CHWY", "ROKU", "SPOT", "DUOL", "IONQ", "RGTI",
    "QBTS", "QUBT", "BBAI", "SOUN", "AI", "PATH", "TEM", "LMND", "OSCR",
    "HIMS", "TDOC", "OPEN", "Z", "ETSY", "WOLF", "ENPH", "FSLR", "RUN",
    "PLUG", "BE", "GEV", "NRG",
]) | set(LEVERAGED_ETFS))

BROAD_EXTRA: List[str] = sorted(set([
    "AA", "AAL", "ACLS", "ADBE", "AEHR", "AGEN", "AGYS", "AKAM", "ALGN",
    "ALKT", "AMBA", "AMPX", "ANF", "APLD", "APPS", "AR", "ARQQ", "ARRY",
    "ASAN", "ASPI", "ATAT", "AUR", "AVPT", "AXTA", "AZTA", "BA", "BABA",
    "BAC", "BB", "BBIO", "BILI", "BKSY", "BLDE", "BLNK", "BMBL", "BNTX",
    "BROS", "BYND", "BZFD", "C", "CAMT", "CAT", "CAVA", "CDE", "CDNS",
    "CFLT", "CGC", "CHPT", "CLF", "CMG", "COMM", "COST", "CPNG", "CRM",
    "CRNC", "CROX", "CVX", "DAL", "DELL", "DIS", "DOCN", "DOCS", "DT",
    "DVN", "EBAY", "EH", "EOSE", "EQT", "ESTC", "EVGO", "EXAS", "EXPE",
    "F", "FCEL", "FCX", "FIVE", "FLNC", "FOUR", "FROG", "FSLY", "FTNT",
    "FUBO", "FUTU", "GDS", "GILD", "GLBE", "GM", "GOLD", "GTLB", "HAL",
    "HCP", "HL", "HPE", "HSAI", "IBRX", "INDI", "INTC", "IQ", "IRBT",
    "JBLU", "JD", "JMIA", "JPM", "KGC", "KO", "KVYO", "LAZR", "LI",
    "LLY", "LRCX", "LULU", "LYFT", "MA", "MBLY", "MCD", "MDB", "MNDY",
    "MP", "MQ", "MRNA", "MRVI", "MTCH", "NBIS", "NEE", "NFLX", "NIO",
    "NKE", "NOW", "NTES", "NVAX", "NVO", "NXT", "OKTA", "ON", "ORCL",
    "OUST", "OXY", "PAAS", "PBR", "PCT", "PDD", "PENN", "PEP", "PFE",
    "PGY", "PINS", "PR", "PRCT", "PSTG", "PTON", "QS", "RCAT", "RDDT",
    "RDFN", "REAL", "RELY", "RGTX", "RILY", "RIG", "RootIgnore", "ROOT",
    "RUM", "RXT", "S", "SANA", "SATS", "SBUX", "SERV", "SFIX", "SG",
    "SHLS", "SIRI", "SLB", "SMTC", "SNAP", "SPCE", "SPIR", "SSYS", "STNE",
    "SYM", "TAL", "TER", "TGT", "TLRY", "TMC", "TWLO", "TXN", "UAL",
    "UEC", "UUUU", "URA", "V", "VALE", "VERU", "VFC", "VRNA", "VZ",
    "WBA", "WBD", "WDC", "WFC", "WKHS", "WMT", "X", "XOM", "XPEV",
    "YMM", "ZETA", "ZIM", "ZM", "ZS",
]) - {"RootIgnore"})

BROAD_UNIVERSE: List[str] = sorted(set(FAST_UNIVERSE) | set(BROAD_EXTRA))


def get_universe(mode: str = "fast") -> List[str]:
    """מחזיר את יקום הסריקה: 'fast' (ממוקד מומנטום) או 'broad' (רחב)."""
    return list(BROAD_UNIVERSE) if mode == "broad" else list(FAST_UNIVERSE)


# ──────────────────────────────────────────────────────────────────────────────
# שכבת נתונים (yfinance) — Pipeline מרובה-תהליכונים
# ──────────────────────────────────────────────────────────────────────────────

def _flatten_columns(df: pd.DataFrame) -> pd.DataFrame:
    """משטח עמודות MultiIndex שמוחזרות לעיתים מ-yfinance."""
    if isinstance(df.columns, pd.MultiIndex):
        df = df.copy()
        df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]
    return df


def fetch_history(ticker: str, period: str = "1y", retries: int = 2) -> Optional[pd.DataFrame]:
    """מוריד היסטוריית OHLCV יומית לטיקר בודד, עם Retry ועמידות לשגיאות רשת."""
    if yf is None:
        return None
    for attempt in range(retries + 1):
        try:
            df = yf.download(
                ticker, period=period, interval="1d",
                auto_adjust=True, progress=False, threads=False,
            )
            df = _flatten_columns(df)
            if df is None or df.empty:
                return None
            needed = {"Open", "High", "Low", "Close", "Volume"}
            if not needed.issubset(set(df.columns)):
                return None
            df = df.dropna(subset=["Close", "Volume"])
            if len(df) < 60:
                return None
            return df
        except Exception as exc:
            if attempt == retries:
                log.debug("הורדת נתונים נכשלה עבור %s: %s", ticker, exc)
                return None
            time.sleep(1.0 * (attempt + 1))
    return None


def fetch_ticker_info(ticker: str) -> Dict[str, Any]:
    """מושך מטא-דאטה פונדמנטלית (Short Float, סקטור, שם) — עמיד לכשלים."""
    if yf is None:
        return {}
    try:
        info = yf.Ticker(ticker).info or {}
        return {
            "shortPercentOfFloat": info.get("shortPercentOfFloat"),
            "floatShares": info.get("floatShares"),
            "sector": info.get("sector") or "",
            "industry": info.get("industry") or "",
            "shortName": info.get("shortName") or ticker,
        }
    except Exception:
        return {}


# ──────────────────────────────────────────────────────────────────────────────
# אינדיקטורים טכניים (מימוש עצמאי מלא — ללא תלות חובה ב-pandas_ta)
# ──────────────────────────────────────────────────────────────────────────────

def sma(series: pd.Series, length: int) -> pd.Series:
    """ממוצע נע פשוט."""
    return series.rolling(length, min_periods=length).mean()


def ema(series: pd.Series, length: int) -> pd.Series:
    """ממוצע נע מעריכי."""
    return series.ewm(span=length, adjust=False).mean()


def atr(df: pd.DataFrame, length: int = 14) -> pd.Series:
    """Average True Range (Wilder)."""
    high, low, close = df["High"], df["Low"], df["Close"]
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / length, adjust=False).mean()


def bollinger_bands(close: pd.Series, length: int = 20, num_std: float = 2.0) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """רצועות בולינגר: (תחתונה, אמצע, עליונה)."""
    mid = sma(close, length)
    std = close.rolling(length, min_periods=length).std(ddof=0)
    return mid - num_std * std, mid, mid + num_std * std


def keltner_channels(df: pd.DataFrame, length: int = 20, mult: float = 1.5) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """ערוצי קלטנר מבוססי EMA ו-ATR: (תחתון, אמצע, עליון)."""
    mid = ema(df["Close"], length)
    rng = atr(df, length) * mult
    return mid - rng, mid, mid + rng


def chaikin_money_flow(df: pd.DataFrame, length: int = 20) -> pd.Series:
    """Chaikin Money Flow — מדד הצטברות/חלוקה מוסדית."""
    high, low, close, vol = df["High"], df["Low"], df["Close"], df["Volume"]
    rng = (high - low).replace(0, np.nan)
    mfm = ((close - low) - (high - close)) / rng
    mfv = (mfm * vol).fillna(0.0)
    denom = vol.rolling(length, min_periods=length).sum().replace(0, np.nan)
    return mfv.rolling(length, min_periods=length).sum() / denom


def relative_volume(df: pd.DataFrame, length: int = 20) -> float:
    """RVOL: נפח היום מול ממוצע 20 הימים הקודמים (ללא היום)."""
    vol = df["Volume"]
    if len(vol) < length + 1:
        return 1.0
    base = float(vol.iloc[-(length + 1):-1].mean())
    if base <= 0:
        return 1.0
    return float(vol.iloc[-1]) / base


def avg_dollar_volume(df: pd.DataFrame, length: int = 20) -> float:
    """נפח דולרי ממוצע (Close × Volume) על פני 20 יום."""
    dollar = (df["Close"] * df["Volume"]).iloc[-length:]
    return float(dollar.mean()) if len(dollar) else 0.0


def candle_close_position(df: pd.DataFrame) -> float:
    """מיקום הסגירה בתוך טווח הנר האחרון: 1.0 = סגירה בשיא, 0.0 = בשפל."""
    row = df.iloc[-1]
    rng = float(row["High"]) - float(row["Low"])
    if rng <= 0:
        return 0.5
    return (float(row["Close"]) - float(row["Low"])) / rng


# ──────────────────────────────────────────────────────────────────────────────
# מודול 2: פילטר משטר שוק מאקרו — "מערכת הרמזור"
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class MarketRegime:
    """מצב משטר השוק הרחב — קובע חשיפה תיקית מותרת."""
    regime: str = "YELLOW"        # GREEN / YELLOW / RED
    emoji: str = "🟡"
    exposure_pct: int = 50
    spy_close: float = 0.0
    spy_sma50: float = 0.0
    spy_sma200: float = 0.0
    vix: float = 0.0
    description: str = ""


def analyze_market_regime(cfg: QuantumConfig) -> MarketRegime:
    """
    מנתח את SPY ו-VIX ומחזיר משטר שוק:
      🟢 GREEN  — SPY > SMA50 > SMA200 וגם VIX < 22  → חשיפה 100%
      🟡 YELLOW — SPY > SMA200 אך תנודתי / VIX 22–28 → חשיפה 50%
      🔴 RED    — SPY < SMA200 או VIX > 28           → חשיפה 0% (מזומן)
    """
    regime = MarketRegime()
    try:
        spy = fetch_history("SPY", period="2y")
        vix_df = fetch_history("^VIX", period="6mo")
        if spy is None or len(spy) < 200:
            regime.description = "נתוני SPY חסרים — ברירת מחדל: משטר זהירות (צהוב)."
            return regime

        close = float(spy["Close"].iloc[-1])
        s50 = float(sma(spy["Close"], 50).iloc[-1])
        s200 = float(sma(spy["Close"], 200).iloc[-1])
        vix_val = float(vix_df["Close"].iloc[-1]) if vix_df is not None and len(vix_df) else 20.0

        regime.spy_close, regime.spy_sma50, regime.spy_sma200, regime.vix = close, s50, s200, vix_val

        if close < s200 or vix_val > cfg.vix_yellow_max:
            regime.regime, regime.emoji, regime.exposure_pct = "RED", "🔴", 0
            regime.description = (
                f"משטר הגנתי: SPY מתחת ל-SMA200 או VIX גבוה ({vix_val:.1f}). "
                "שימור מזומן — אין פתיחת פוזיציות חדשות."
            )
        elif close > s50 > s200 and vix_val < cfg.vix_green_max:
            regime.regime, regime.emoji, regime.exposure_pct = "GREEN", "🟢", 100
            regime.description = (
                f"משטר Risk-On אגרסיבי: SPY במבנה שורי מלא (מחיר > SMA50 > SMA200), "
                f"VIX רגוע ({vix_val:.1f}). חשיפה מלאה מותרת."
            )
        else:
            regime.regime, regime.emoji, regime.exposure_pct = "YELLOW", "🟡", 50
            regime.description = (
                f"משטר נייטרלי/זהיר: SPY מעל SMA200 אך המבנה אינו מושלם או VIX מוגבר "
                f"({vix_val:.1f}). חשיפה מומלצת: 50%, גדלי פוזיציה מוקטנים."
            )
    except Exception as exc:
        log.error("ניתוח משטר השוק נכשל: %s", exc)
        regime.description = "שגיאת רשת בניתוח המאקרו — ברירת מחדל: משטר זהירות (צהוב)."
    return regime


# ──────────────────────────────────────────────────────────────────────────────
# מודול 3: מנוע זיהוי תבניות מתפרצות (+100% Setups)
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class PatternHit:
    """תוצאת זיהוי תבנית בודדת."""
    name: str
    name_he: str
    points: int
    detail: str


def detect_high_tight_flag(df: pd.DataFrame, cfg: QuantumConfig, rvol: float) -> Optional[PatternHit]:
    """
    High Tight Flag (Minervini / O'Neil):
    ראלי ≥ 70% ב-40 ימי מסחר, קונסולידציה בעומק ≤ 22%, ופריצה מעל שיא 20 יום
    בליווי RVOL ≥ 1.8.
    """
    try:
        if len(df) < cfg.htf_runup_window + 25:
            return None
        highs, lows, closes = df["High"], df["Low"], df["Close"]

        # איתור שיא הדגל: השיא הגבוה ביותר ב-20 הימים האחרונים (ללא היום)
        flag_window = highs.iloc[-21:-1]
        peak_pos = int(np.argmax(flag_window.values))
        peak_idx = len(df) - 21 + peak_pos
        peak_high = float(highs.iloc[peak_idx])

        # ראלי מקדים: שפל 40 הימים שלפני השיא → השיא
        run_start = max(0, peak_idx - cfg.htf_runup_window)
        base_low = float(lows.iloc[run_start:peak_idx + 1].min())
        if base_low <= 0:
            return None
        runup = peak_high / base_low - 1.0
        if runup < cfg.htf_runup_pct:
            return None

        # עומק הקונסולידציה מאז השיא
        post_peak_low = float(lows.iloc[peak_idx:].min())
        depth = 1.0 - post_peak_low / peak_high
        if depth > cfg.htf_max_depth:
            return None

        # פריצה: סגירה מעל שיא 20 יום קודם, בנפח יחסי גבוה
        prior_high20 = float(highs.iloc[-21:-1].max())
        last_close = float(closes.iloc[-1])
        if last_close <= prior_high20 or rvol < cfg.htf_breakout_rvol:
            return None

        return PatternHit(
            name="HTF", name_he="דגל צמוד גבוה (HTF)", points=30,
            detail=f"ראלי מקדים {runup*100:.0f}%, עומק דגל {depth*100:.1f}%, פריצת שיא 20 יום ב-RVOL {rvol:.1f}x",
        )
    except Exception:
        return None


def detect_ttm_squeeze(df: pd.DataFrame, cfg: QuantumConfig, rvol: float) -> Optional[PatternHit]:
    """
    TTM Squeeze (John Carter): רצועות בולינגר (20, 2.0) נלחצות בתוך ערוצי קלטנר
    (20, 1.5 ATR), ואז ירייה — פריצה נפיצה מעל הרצועה העליונה עם RVOL ≥ 2.0.
    """
    try:
        if len(df) < cfg.squeeze_bb_len + 15:
            return None
        bb_lo, _, bb_up = bollinger_bands(df["Close"], cfg.squeeze_bb_len, cfg.squeeze_bb_std)
        kc_lo, _, kc_up = keltner_channels(df, cfg.squeeze_kc_len, cfg.squeeze_kc_mult)

        squeeze_on = (bb_up < kc_up) & (bb_lo > kc_lo)
        recent = squeeze_on.iloc[-8:-1]
        was_squeezed = int(recent.sum()) >= 3

        fired_today = bool(not squeeze_on.iloc[-1]) and bool(squeeze_on.iloc[-8:-1].any())
        last_close = float(df["Close"].iloc[-1])
        broke_upper = last_close > float(bb_up.iloc[-1])

        if was_squeezed and fired_today and broke_upper and rvol >= cfg.squeeze_fire_rvol:
            days_in = int(squeeze_on.iloc[-15:].sum())
            return PatternHit(
                name="TTM_SQUEEZE", name_he="לחיצת TTM והתפרצות", points=26,
                detail=f"סקוויז של ~{days_in} ימים שוחרר; סגירה מעל בולינגר עליון עם RVOL {rvol:.1f}x",
            )
        return None
    except Exception:
        return None


def detect_wyckoff_spring(df: pd.DataFrame, cfg: QuantumConfig, rvol: float) -> Optional[PatternHit]:
    """
    Wyckoff Spring / Bear Trap (Phase C): המחיר חודר תמיכת סווינג של 20 יום
    ב-4 הנרות האחרונים, אך משתלט חזרה על הטווח היום בנפח כבד וסגירה
    ב-30% העליונים של הנר.
    """
    try:
        lookback = cfg.spring_support_lookback
        recent = cfg.spring_recent_bars
        if len(df) < lookback + recent + 10:
            return None
        lows, closes = df["Low"], df["Close"]

        support = float(lows.iloc[-(lookback + recent):-recent].min())
        pierced = bool((lows.iloc[-recent:] < support).any())
        if not pierced:
            return None

        last_close = float(closes.iloc[-1])
        reclaim = last_close > support
        pos = candle_close_position(df)
        vol_ratio = rvol if rvol > 0 else 1.0

        if reclaim and pos >= cfg.spring_close_position and vol_ratio >= 1.3:
            return PatternHit(
                name="WYCKOFF_SPRING", name_he="קפיץ וויקוף (מלכודת דובים)", points=22,
                detail=f"חדירת תמיכה {support:.2f} והשתלטות מחודשת; סגירה ב-{pos*100:.0f}% העליונים, נפח {vol_ratio:.1f}x",
            )
        return None
    except Exception:
        return None


def detect_episodic_pivot(df: pd.DataFrame, cfg: QuantumConfig, rvol: float) -> Optional[PatternHit]:
    """
    Episodic Pivot (גאפ מוסדי): גאפ ≥ +7% (או זינוק יומי ≥ +12%) על RVOL ≥ 3.5,
    כשהמחיר מחזיק קרוב לשיא היומי — טביעת רגל של קנייה מוסדית אגרסיבית.
    """
    try:
        if len(df) < 25:
            return None
        prev_close = float(df["Close"].iloc[-2])
        today_open = float(df["Open"].iloc[-1])
        today_close = float(df["Close"].iloc[-1])
        if prev_close <= 0:
            return None

        gap = today_open / prev_close - 1.0
        surge = today_close / prev_close - 1.0
        pos = candle_close_position(df)

        if (gap >= cfg.ep_min_gap or surge >= cfg.ep_min_surge) and rvol >= cfg.ep_min_rvol and pos >= 0.65:
            return PatternHit(
                name="EPISODIC_PIVOT", name_he="ציר אפיזודי (גאפ מוסדי)", points=28,
                detail=f"גאפ {gap*100:+.1f}% / שינוי יומי {surge*100:+.1f}% על RVOL {rvol:.1f}x, סגירה סמוך לשיא היום",
            )
        return None
    except Exception:
        return None


def detect_short_squeeze(df: pd.DataFrame, cfg: QuantumConfig, info: Dict[str, Any]) -> Optional[PatternHit]:
    """
    Short Squeeze Dynamic: שורט ≥ 18% מהצף בשילוב CMF > 0.15 (הצטברות מוסדית
    חיובית) — דלק מבני לסחיטת שורטים כשהמחיר מעל ממוצע 20 יום.
    """
    try:
        short_float = info.get("shortPercentOfFloat")
        if short_float is None:
            return None
        short_float = float(short_float)
        if short_float < cfg.squeeze_min_short_float:
            return None

        cmf_series = chaikin_money_flow(df, 20)
        cmf_val = float(cmf_series.iloc[-1]) if not math.isnan(float(cmf_series.iloc[-1])) else 0.0
        above_sma20 = float(df["Close"].iloc[-1]) > float(sma(df["Close"], 20).iloc[-1])

        if cmf_val > cfg.squeeze_min_cmf and above_sma20:
            return PatternHit(
                name="SHORT_SQUEEZE", name_he="דינמיקת שורט-סקוויז", points=20,
                detail=f"שורט {short_float*100:.1f}% מהצף + CMF {cmf_val:.2f} (הצטברות מוסדית) מעל SMA20",
            )
        return None
    except Exception:
        return None


# ──────────────────────────────────────────────────────────────────────────────
# מודול 4+5: מנוע ניקוד קונפלואנס + ניהול סיכונים וגודל פוזיציה
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class Signal:
    """סיגנל מסחר מלא — תוצר סופי של המנוע הכמותי."""
    ticker: str
    name: str = ""
    sector: str = ""
    score: int = 0
    patterns: List[PatternHit] = field(default_factory=list)
    entry: float = 0.0
    stop: float = 0.0
    tp1: float = 0.0
    tp2: float = 0.0
    rr: float = 0.0
    rvol: float = 1.0
    cmf: float = 0.0
    atr_value: float = 0.0
    short_float: Optional[float] = None
    avg_dollar_vol: float = 0.0
    dist_52w_high: float = 0.0
    ai_analysis: Optional[Dict[str, Any]] = None

    @property
    def pattern_names_he(self) -> str:
        """שמות התבניות בעברית, מופרדים בפסיקים."""
        return ", ".join(p.name_he for p in self.patterns)

    @property
    def pattern_codes(self) -> str:
        """קודי התבניות באנגלית (לרישום ב-DB)."""
        return ",".join(p.name for p in self.patterns)


def compute_confluence_score(patterns: List[PatternHit], rvol: float, cmf_val: float,
                             df: pd.DataFrame, short_float: Optional[float]) -> int:
    """
    מנוע ניקוד קונפלואנס (0–100): תבניות + מכפילי RVOL + הצטברות CMF +
    מבנה מגמה + קרבה לשיא 52 שבועות + דלק שורט.
    """
    score = float(sum(p.points for p in patterns))

    # מכפיל נפח יחסי — עוצמת הביקוש
    if rvol >= 5.0:
        score += 15
    elif rvol >= 3.0:
        score += 12
    elif rvol >= 2.0:
        score += 8
    elif rvol >= 1.5:
        score += 5

    # הצטברות מוסדית (Chaikin Money Flow)
    if cmf_val > 0.25:
        score += 13
    elif cmf_val > 0.15:
        score += 10
    elif cmf_val > 0.05:
        score += 5

    # מבנה מגמה
    try:
        close = float(df["Close"].iloc[-1])
        s50 = sma(df["Close"], 50)
        if not math.isnan(float(s50.iloc[-1])) and close > float(s50.iloc[-1]):
            score += 5
        if len(df) >= 200:
            s200 = sma(df["Close"], 200)
            if float(s50.iloc[-1]) > float(s200.iloc[-1]):
                score += 4
    except Exception:
        pass

    # קרבה לשיא 52 שבועות — מומנטום בריא
    try:
        high_52w = float(df["High"].iloc[-252:].max())
        if high_52w > 0 and float(df["Close"].iloc[-1]) >= 0.85 * high_52w:
            score += 6
    except Exception:
        pass

    # דלק שורט נוסף (גם ללא תבנית סקוויז מלאה)
    if short_float is not None and short_float >= 0.12:
        score += 4

    return int(min(100, round(score)))


def build_risk_plan(df: pd.DataFrame, cfg: QuantumConfig) -> Tuple[float, float, float, float, float, float]:
    """
    בונה תוכנית סיכון: (כניסה, סטופ, TP1, TP2, יחס R:R, ATR).
      • סטופ דינמי: max(כניסה − 2×ATR, שפל סווינג 20 יום × 0.985)
      • TP1 = כניסה +35% (מימוש 50% והזזת סטופ לנקודת האיזון)
      • TP2 = כניסה +100%
    """
    entry = float(df["Close"].iloc[-1])
    atr_val = float(atr(df, 14).iloc[-1])
    swing_low = float(df["Low"].iloc[-cfg.spring_support_lookback:].min())
    stop = max(entry - cfg.atr_stop_mult * atr_val, swing_low * cfg.swing_low_buffer)
    # הגנה: סטופ חייב להיות מתחת לכניסה (מינימום מרחק 2%)
    if stop >= entry:
        stop = entry * 0.98
    tp1 = entry * (1.0 + cfg.tp1_pct)
    tp2 = entry * (1.0 + cfg.tp2_pct)
    risk = entry - stop
    rr = (tp1 - entry) / risk if risk > 0 else 0.0
    return entry, stop, tp1, tp2, rr, atr_val


def position_size(account_size: float, risk_pct: float, entry: float, stop: float) -> Tuple[int, float, float]:
    """
    משוואת גודל פוזיציה:
      מניות = ⌊(הון × (סיכון% / 100)) / (כניסה − סטופ)⌋
    מחזיר: (מספר מניות, הקצאה דולרית, סיכון דולרי בפועל).
    """
    risk_per_share = entry - stop
    if risk_per_share <= 0 or entry <= 0 or account_size <= 0 or risk_pct <= 0:
        return 0, 0.0, 0.0
    shares = int(math.floor((account_size * (risk_pct / 100.0)) / risk_per_share))
    # תקרת בטיחות: הקצאה לא תעלה על 25% מההון בפוזיציה בודדת
    max_shares_by_alloc = int(math.floor((account_size * 0.25) / entry))
    shares = max(0, min(shares, max_shares_by_alloc))
    return shares, shares * entry, shares * risk_per_share


# ──────────────────────────────────────────────────────────────────────────────
# ליבת הסריקה — הערכת טיקר בודד + סורק מרובה-תהליכונים
# ──────────────────────────────────────────────────────────────────────────────

def evaluate_ticker(ticker: str, cfg: QuantumConfig) -> Optional[Signal]:
    """
    צינור הערכה מלא לטיקר בודד: נתונים → מסנני נזילות/מחיר → תבניות →
    ניקוד קונפלואנס → תוכנית סיכון → סינון R:R. מחזיר Signal או None.
    """
    try:
        df = fetch_history(ticker, cfg.history_period)
        if df is None:
            return None

        last_close = float(df["Close"].iloc[-1])
        if not (cfg.min_price <= last_close <= cfg.max_price):
            return None

        adv = avg_dollar_volume(df, 20)
        if adv < cfg.min_avg_dollar_volume:
            return None

        rvol = relative_volume(df, 20)
        cmf_series = chaikin_money_flow(df, 20)
        cmf_raw = float(cmf_series.iloc[-1])
        cmf_val = 0.0 if math.isnan(cmf_raw) else cmf_raw

        patterns: List[PatternHit] = []
        for detector in (detect_high_tight_flag, detect_ttm_squeeze,
                         detect_wyckoff_spring, detect_episodic_pivot):
            hit = detector(df, cfg, rvol)
            if hit:
                patterns.append(hit)

        # מטא-דאטה (כולל Short Float) נמשך רק למועמדים חיים — חיסכון בזמן
        info: Dict[str, Any] = {}
        prelim = sum(p.points for p in patterns)
        if prelim > 0 or (cmf_val > cfg.squeeze_min_cmf and rvol >= 1.5):
            info = fetch_ticker_info(ticker)
            squeeze_hit = detect_short_squeeze(df, cfg, info)
            if squeeze_hit:
                patterns.append(squeeze_hit)

        if not patterns:
            return None

        short_float = info.get("shortPercentOfFloat")
        short_float = float(short_float) if short_float is not None else None

        score = compute_confluence_score(patterns, rvol, cmf_val, df, short_float)
        if score < cfg.min_score:
            return None

        entry, stop, tp1, tp2, rr, atr_val = build_risk_plan(df, cfg)
        if rr < cfg.min_rr:
            return None

        high_52w = float(df["High"].iloc[-252:].max())
        dist_52w = (last_close / high_52w - 1.0) * 100.0 if high_52w > 0 else 0.0

        return Signal(
            ticker=ticker,
            name=str(info.get("shortName") or ticker),
            sector=str(info.get("sector") or ""),
            score=score,
            patterns=patterns,
            entry=round(entry, 4),
            stop=round(stop, 4),
            tp1=round(tp1, 4),
            tp2=round(tp2, 4),
            rr=round(rr, 2),
            rvol=round(rvol, 2),
            cmf=round(cmf_val, 3),
            atr_value=round(atr_val, 4),
            short_float=short_float,
            avg_dollar_vol=adv,
            dist_52w_high=round(dist_52w, 1),
        )
    except Exception as exc:
        log.debug("הערכת %s נכשלה: %s", ticker, exc)
        return None


def run_scan(cfg: QuantumConfig, universe: List[str],
             progress_cb: Optional[Callable[[int, int, str], None]] = None) -> List[Signal]:
    """
    סורק את היקום במקביליות גבוהה (ThreadPoolExecutor) ומחזיר סיגנלים
    ממוינים לפי ציון קונפלואנס יורד.
    """
    signals: List[Signal] = []
    total = len(universe)
    done = 0
    with ThreadPoolExecutor(max_workers=cfg.max_workers) as pool:
        futures = {pool.submit(evaluate_ticker, t, cfg): t for t in universe}
        for fut in as_completed(futures):
            ticker = futures[fut]
            done += 1
            try:
                sig = fut.result()
                if sig:
                    signals.append(sig)
                    log.info("✅ סיגנל: %s | ציון %d | %s", sig.ticker, sig.score, sig.pattern_codes)
            except Exception as exc:
                log.debug("חריגה בעיבוד %s: %s", ticker, exc)
            if progress_cb:
                try:
                    progress_cb(done, total, ticker)
                except Exception:
                    pass
    signals.sort(key=lambda s: s.score, reverse=True)
    return signals


# ──────────────────────────────────────────────────────────────────────────────
# מודול 6: מועצת AI רב-סוכנית (Gemini) + Fallback כמותי מלא
# ──────────────────────────────────────────────────────────────────────────────

COUNCIL_PROMPT_TEMPLATE = """You are a 3-agent institutional trading council evaluating a swing-trade setup.
Respond ONLY with valid JSON (no markdown fences) in EXACTLY this schema, with all
free-text values written in professional Hebrew:

{{
  "agent1_quant": {{"grade": "A/B/C", "analysis": "..."}},
  "agent2_catalyst": {{"grade": "A/B/C", "analysis": "..."}},
  "agent3_risk": {{"verdict": "Approved" or "Conditional", "pitfalls": "...", "analysis": "..."}},
  "final_verdict": "Approved" or "Conditional",
  "conviction": 1-10
}}

Agent 1 (Quant Specialist): evaluate breakout structure, relative volume and squeeze physics.
Agent 2 (Catalyst & Order-Flow): evaluate CMF institutional accumulation, sector tailwinds, short-squeeze fuel.
Agent 3 (Chief Risk Officer — Devil's Advocate): identify failure modes and issue the final verdict.

SETUP DATA:
Ticker: {ticker} ({name}) | Sector: {sector}
Confluence Score: {score}/100
Patterns detected: {patterns}
Pattern details: {details}
RVOL: {rvol}x | CMF(20): {cmf} | Short % of Float: {short_float}
Entry: ${entry} | Stop: ${stop} | TP1(+35%): ${tp1} | TP2(+100%): ${tp2} | R:R: {rr}
Distance from 52-week high: {dist}%
Market regime: {regime} (exposure {exposure}%)
"""


def _quant_fallback_council(sig: Signal, regime: MarketRegime) -> Dict[str, Any]:
    """
    מועצה כמותית דטרמיניסטית — Fallback מלא כשאין מפתח Gemini או שה-API נכשל.
    משחזרת את שלושת הסוכנים על בסיס חוקים כמותיים בלבד.
    """
    # סוכן 1 — קוונט
    q_grade = "A" if (sig.score >= 80 and sig.rvol >= 2.5) else ("B" if sig.score >= 70 else "C")
    q_text = (
        f"מבנה הפריצה נתמך בציון קונפלואנס {sig.score}/100 ובנפח יחסי של {sig.rvol}x. "
        f"התבניות הפעילות ({sig.pattern_names_he}) מצביעות על דחיסת תנודתיות שהשתחררה לכיוון מעלה. "
        + ("עוצמת הנפח מאשרת השתתפות מוסדית רחבה." if sig.rvol >= 2.0 else "נדרש אישור נפח נוסף בימי ההמשך.")
    )

    # סוכן 2 — קטליזטורים וזרימת פקודות
    fuel = sig.short_float is not None and sig.short_float >= 0.15
    c_grade = "A" if (sig.cmf > 0.15 and fuel) else ("B" if sig.cmf > 0.05 else "C")
    c_text = (
        f"מדד ה-CMF עומד על {sig.cmf:.2f} — "
        + ("הצטברות מוסדית חיובית מובהקת. " if sig.cmf > 0.15 else
           ("הצטברות מתונה. " if sig.cmf > 0 else "זרימת הכספים עדיין אינה תומכת. "))
        + (f"שורט של {sig.short_float*100:.0f}% מהצף מהווה דלק משמעותי לסקוויז. " if fuel else "אין דלק שורט חריג. ")
        + (f"סקטור: {sig.sector}." if sig.sector else "")
    )

    # סוכן 3 — קצין סיכונים ראשי (פרקליט השטן)
    pitfalls: List[str] = []
    if regime.regime == "RED":
        pitfalls.append("משטר שוק אדום — הסביבה המאקרו עוינת לפוזיציות לונג חדשות")
    if regime.regime == "YELLOW":
        pitfalls.append("משטר שוק צהוב — מומלץ חצי גודל פוזיציה בלבד")
    if sig.rvol >= 6.0:
        pitfalls.append("נפח קיצוני עלול לשקף שיא קליימקס קצר-טווח — סכנת Gap-Fill")
    if sig.dist_52w_high < -35:
        pitfalls.append("המרחק מהשיא השנתי גדול — ייתכן ראלי נגדי בתוך מגמת ירידה")
    if (sig.entry - sig.stop) / sig.entry > 0.15:
        pitfalls.append("מרחק הסטופ רחב (>15%) — לצמצם גודל פוזיציה בהתאם")
    if not pitfalls:
        pitfalls.append("לא זוהו דגלים אדומים מבניים; הסיכון העיקרי הוא כשל פריצה (Failed Breakout)")

    approved = (regime.regime != "RED") and sig.score >= 72 and sig.rr >= 2.2
    verdict = "Approved" if approved else "Conditional"
    r_text = (
        f"יחס הסיכוי/סיכון עומד על 1:{sig.rr:.1f} מול TP1. "
        f"נקודות התורפה: {'; '.join(pitfalls)}. "
        + ("העסקה מאושרת בכפוף למשמעת סטופ מוחלטת." if approved
           else "אישור מותנה בלבד — להמתין לאישור מחיר/נפח נוסף או להקטין חשיפה.")
    )

    conviction = max(1, min(10, round(sig.score / 10) - (2 if regime.regime == "RED" else 0)))
    return {
        "agent1_quant": {"grade": q_grade, "analysis": q_text},
        "agent2_catalyst": {"grade": c_grade, "analysis": c_text},
        "agent3_risk": {"verdict": verdict, "pitfalls": "; ".join(pitfalls), "analysis": r_text},
        "final_verdict": verdict,
        "conviction": conviction,
        "source": "מנוע כמותי (ללא AI)",
    }


def run_ai_council(sig: Signal, regime: MarketRegime, cfg: QuantumConfig) -> Dict[str, Any]:
    """
    מפעיל את מועצת שלושת הסוכנים דרך Gemini 2.5 Flash ומחזיר JSON מובנה.
    בכל כשל (מפתח חסר, שגיאת רשת, JSON פגום) — נסיגה חלקה ל-Fallback הכמותי.
    """
    if not cfg.gemini_api_key:
        return _quant_fallback_council(sig, regime)
    try:
        import google.generativeai as genai
        genai.configure(api_key=cfg.gemini_api_key)
        model = genai.GenerativeModel(cfg.gemini_model)
        prompt = COUNCIL_PROMPT_TEMPLATE.format(
            ticker=sig.ticker, name=sig.name, sector=sig.sector or "לא ידוע",
            score=sig.score, patterns=sig.pattern_codes,
            details=" | ".join(p.detail for p in sig.patterns),
            rvol=sig.rvol, cmf=sig.cmf,
            short_float=(f"{sig.short_float*100:.1f}%" if sig.short_float is not None else "N/A"),
            entry=sig.entry, stop=sig.stop, tp1=sig.tp1, tp2=sig.tp2, rr=sig.rr,
            dist=sig.dist_52w_high, regime=regime.regime, exposure=regime.exposure_pct,
        )
        response = model.generate_content(
            prompt,
            generation_config={"temperature": 0.3, "response_mime_type": "application/json"},
        )
        text = (response.text or "").strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
        result = json.loads(text)
        for key in ("agent1_quant", "agent2_catalyst", "agent3_risk", "final_verdict"):
            if key not in result:
                raise ValueError(f"שדה חסר בתשובת ה-AI: {key}")
        result["source"] = f"Gemini ({cfg.gemini_model})"
        return result
    except Exception as exc:
        log.warning("מועצת ה-AI נכשלה עבור %s (%s) — מעבר ל-Fallback כמותי.", sig.ticker, exc)
        return _quant_fallback_council(sig, regime)


# ──────────────────────────────────────────────────────────────────────────────
# מודול 7: יומן SQLite לומד-עצמית + מעקב ביצועים
# ──────────────────────────────────────────────────────────────────────────────

def db_connect() -> sqlite3.Connection:
    """פותח חיבור SQLite (חיבור פר-פעולה — בטוח לריבוי תהליכונים)."""
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def db_init() -> None:
    """יוצר את סכמת היומן אם אינה קיימת."""
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                ticker TEXT NOT NULL,
                score INTEGER NOT NULL,
                patterns TEXT NOT NULL,
                entry REAL NOT NULL,
                stop REAL NOT NULL,
                tp1 REAL NOT NULL,
                tp2 REAL NOT NULL,
                rvol REAL NOT NULL,
                cmf REAL,
                regime TEXT,
                verdict TEXT,
                status TEXT NOT NULL DEFAULT 'OPEN',
                exit_note TEXT,
                UNIQUE(ts, ticker)
            );
        """)
        conn.commit()


def db_log_signals(signals: List[Signal], regime: MarketRegime) -> int:
    """רושם רשימת סיגנלים ליומן (מונע כפילויות של אותו טיקר באותו יום)."""
    if not signals:
        return 0
    db_init()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    written = 0
    with db_connect() as conn:
        for sig in signals:
            try:
                exists = conn.execute(
                    "SELECT 1 FROM signals WHERE ticker=? AND ts LIKE ? AND status='OPEN'",
                    (sig.ticker, f"{today}%"),
                ).fetchone()
                if exists:
                    continue
                verdict = ""
                if sig.ai_analysis:
                    verdict = str(sig.ai_analysis.get("final_verdict", ""))
                conn.execute(
                    """INSERT OR IGNORE INTO signals
                       (ts, ticker, score, patterns, entry, stop, tp1, tp2, rvol, cmf, regime, verdict, status)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'OPEN')""",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     sig.ticker, sig.score, sig.pattern_codes, sig.entry, sig.stop,
                     sig.tp1, sig.tp2, sig.rvol, sig.cmf, regime.regime, verdict),
                )
                written += 1
            except Exception as exc:
                log.error("רישום %s ליומן נכשל: %s", sig.ticker, exc)
        conn.commit()
    return written


def db_fetch_signals(limit: int = 500) -> pd.DataFrame:
    """מחזיר את היומן ההיסטורי כ-DataFrame (חדש → ישן)."""
    db_init()
    try:
        with db_connect() as conn:
            return pd.read_sql_query(
                "SELECT id, ts, ticker, score, patterns, entry, stop, tp1, tp2, rvol, regime, verdict, status "
                "FROM signals ORDER BY id DESC LIMIT ?",
                conn, params=(limit,),
            )
    except Exception as exc:
        log.error("שליפת היומן נכשלה: %s", exc)
        return pd.DataFrame()


def audit_performance(max_signals: int = 200) -> Dict[str, Any]:
    """
    מבקר ביצועים היסטורי: עובר על סיגנלים פתוחים, מושך את היסטוריית המחירים
    שלאחר הסיגנל, וקובע אם הושגו TP1 / TP2 או שהסטופ הופעל (בסדר כרונולוגי,
    סטופ נבדק ראשון בכל יום — גישה שמרנית). מעדכן סטטוסים ומחזיר סטטיסטיקה.
    """
    db_init()
    stats = {"total": 0, "open": 0, "tp1": 0, "tp2": 0, "stopped": 0,
             "win_rate": 0.0, "tp1_rate": 0.0, "tp2_rate": 0.0, "updated": 0}
    try:
        with db_connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, ticker, entry, stop, tp1, tp2, status FROM signals "
                "ORDER BY id DESC LIMIT ?", (max_signals,),
            ).fetchall()

        updates: List[Tuple[str, str, int]] = []
        for row in rows:
            sid, ts, ticker, entry, stop, tp1, tp2, status = row
            if status != "OPEN":
                continue
            try:
                sig_date = datetime.fromisoformat(ts.replace("Z", "+00:00")).date()
            except Exception:
                continue
            days_since = (datetime.now(timezone.utc).date() - sig_date).days
            if days_since < 1:
                continue
            hist = fetch_history(ticker, period="1y")
            if hist is None:
                continue
            hist = hist[hist.index.date > sig_date] if hasattr(hist.index, "date") else hist
            if hist.empty:
                continue

            new_status, note = "OPEN", ""
            hit_tp1 = False
            effective_stop = float(stop)
            for _, bar in hist.iterrows():
                lo, hi = float(bar["Low"]), float(bar["High"])
                if lo <= effective_stop:
                    new_status = "TP1_HIT" if hit_tp1 else "STOPPED"
                    note = ("TP1 הושג ולאחר מכן סטופ בנקודת האיזון" if hit_tp1
                            else "הסטופ הופעל")
                    break
                if not hit_tp1 and hi >= float(tp1):
                    hit_tp1 = True
                    effective_stop = float(entry)  # הזזת סטופ לנקודת האיזון
                    new_status, note = "TP1_HIT", "TP1 (+35%) הושג — סטופ הוזז לאיזון"
                if hi >= float(tp2):
                    new_status, note = "TP2_HIT", "TP2 (+100%) הושג — ראנר מלא 🚀"
                    break
            # סיגנל בן 120+ ימים שלא הכריע — נסגר כפג-תוקף
            if new_status == "OPEN" and days_since > 120:
                new_status, note = "EXPIRED", "חלון 4 החודשים חלף ללא הכרעה"
            if new_status != "OPEN":
                updates.append((new_status, note, sid))

        if updates:
            with db_connect() as conn:
                conn.executemany("UPDATE signals SET status=?, exit_note=? WHERE id=?", updates)
                conn.commit()
        stats["updated"] = len(updates)

        with db_connect() as conn:
            counts = dict(conn.execute(
                "SELECT status, COUNT(*) FROM signals GROUP BY status").fetchall())
        stats["total"] = sum(counts.values())
        stats["open"] = counts.get("OPEN", 0)
        stats["tp1"] = counts.get("TP1_HIT", 0)
        stats["tp2"] = counts.get("TP2_HIT", 0)
        stats["stopped"] = counts.get("STOPPED", 0)
        closed = stats["tp1"] + stats["tp2"] + stats["stopped"]
        if closed > 0:
            stats["win_rate"] = round(100.0 * (stats["tp1"] + stats["tp2"]) / closed, 1)
            stats["tp1_rate"] = round(100.0 * (stats["tp1"] + stats["tp2"]) / closed, 1)
            stats["tp2_rate"] = round(100.0 * stats["tp2"] / closed, 1)
    except Exception as exc:
        log.error("ביקורת הביצועים נכשלה: %s", exc)
    return stats


# ──────────────────────────────────────────────────────────────────────────────
# מודול 8: משגר התראות Telegram
# ──────────────────────────────────────────────────────────────────────────────

def format_telegram_card(sig: Signal, regime: MarketRegime) -> str:
    """מעצב כרטיס מסחר עשיר-אימוג'ים בפורמט Markdown לשליחה בטלגרם."""
    verdict_line = ""
    if sig.ai_analysis:
        v = sig.ai_analysis.get("final_verdict", "")
        conviction = sig.ai_analysis.get("conviction", "")
        v_emoji = "✅" if v == "Approved" else "⚠️"
        verdict_line = f"\n🤖 *מועצת AI:* {v_emoji} {v} (ביטחון {conviction}/10)"
    short_line = (f"\n🔥 *שורט מהצף:* {sig.short_float*100:.1f}%"
                  if sig.short_float is not None and sig.short_float >= 0.10 else "")
    return (
        f"🚀 *{APP_NAME} — סיגנל חדש!*\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"💎 *{sig.ticker}* — {sig.name}\n"
        f"⭐ *ציון קונפלואנס:* {sig.score}/100\n"
        f"🧩 *תבניות:* {sig.pattern_names_he}\n"
        f"📊 *RVOL:* {sig.rvol}x | *CMF:* {sig.cmf}{short_line}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🎯 *כניסה:* ${sig.entry:,.2f}\n"
        f"🛑 *סטופ:* ${sig.stop:,.2f} ({(sig.stop/sig.entry-1)*100:.1f}%)\n"
        f"🥇 *יעד 1 (+35%):* ${sig.tp1:,.2f}\n"
        f"🏆 *יעד 2 (+100%):* ${sig.tp2:,.2f}\n"
        f"⚖️ *R:R:* 1:{sig.rr}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{regime.emoji} *משטר שוק:* {regime.regime} (חשיפה {regime.exposure_pct}%)"
        f"{verdict_line}\n"
        f"_אין לראות באמור ייעוץ השקעות._"
    )


def send_telegram_alert(text: str, cfg: QuantumConfig) -> bool:
    """שולח הודעת Markdown לטלגרם דרך Bot API, עם עמידות לשגיאות רשת."""
    if not cfg.telegram_bot_token or not cfg.telegram_chat_id:
        log.info("Telegram לא מוגדר — מדלג על שליחת התראה.")
        return False
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage"
    payload = {"chat_id": cfg.telegram_chat_id, "text": text, "parse_mode": "Markdown"}
    for attempt in range(3):
        try:
            resp = requests.post(url, json=payload, timeout=15)
            if resp.status_code == 200 and resp.json().get("ok"):
                return True
            log.warning("Telegram השיב %s: %s", resp.status_code, resp.text[:200])
            if resp.status_code == 400:  # Markdown פגום — ניסיון ללא עיצוב
                payload.pop("parse_mode", None)
        except Exception as exc:
            log.warning("שליחת Telegram נכשלה (ניסיון %d): %s", attempt + 1, exc)
        time.sleep(2 ** attempt)
    return False


# ──────────────────────────────────────────────────────────────────────────────
# מצב CLI / Cron — הפעלה אוטומטית ברקע
# ──────────────────────────────────────────────────────────────────────────────

def _fmt_signal_row(sig: Signal) -> List[Any]:
    """שורת טבלה תמציתית לפלט CLI."""
    return [
        sig.ticker, sig.score, sig.pattern_codes,
        f"${sig.entry:,.2f}", f"${sig.stop:,.2f}",
        f"${sig.tp1:,.2f}", f"${sig.tp2:,.2f}",
        f"{sig.rvol}x", f"1:{sig.rr}",
    ]


def run_cli(args: argparse.Namespace) -> int:
    """
    מצב CLI מלא: משטר שוק → סריקה → מועצת AI → רישום DB → התראות Telegram.
    מיועד לתזמון Cron בסופי שבוע: 0 9 * * 6 python quantum_ultimate.py --cli
    """
    cfg = load_config()
    if args.min_score:
        cfg.min_score = args.min_score

    print(f"\n{'═'*70}\n  🚀 {APP_NAME} — מצב CLI אוטומטי\n  {datetime.now().strftime('%Y-%m-%d %H:%M')}\n{'═'*70}\n")

    if args.audit:
        print("🔍 מריץ ביקורת ביצועים היסטורית על היומן...\n")
        stats = audit_performance()
        print(f"  📒 סה\"כ סיגנלים ביומן: {stats['total']}")
        print(f"  🔓 פתוחים: {stats['open']} | עודכנו כעת: {stats['updated']}")
        print(f"  🥇 השיגו TP1: {stats['tp1']} | 🏆 השיגו TP2: {stats['tp2']} | 🛑 נעצרו: {stats['stopped']}")
        print(f"  📈 אחוז הצלחה (Win Rate): {stats['win_rate']}% | שיעור TP2: {stats['tp2_rate']}%\n")
        return 0

    # שלב 1: משטר שוק
    regime = analyze_market_regime(cfg)
    print(f"{regime.emoji} משטר שוק: {regime.regime} | חשיפה מותרת: {regime.exposure_pct}%")
    print(f"   {regime.description}\n")
    if regime.regime == "RED" and not args.force:
        print("🔴 משטר אדום — הסריקה מדלגת על איתותי לונג (הוסף --force לעקיפה).\n")
        send_telegram_alert(
            f"🔴 *{APP_NAME}*\nמשטר שוק אדום — אין סיגנלים חדשים היום. שימור מזומן. 💰",
            cfg,
        )
        return 0

    # שלב 2: סריקה
    universe = get_universe(args.universe)
    print(f"🔎 סורק {len(universe)} נכסים (יקום: {args.universe})...\n")
    t0 = time.time()
    signals = run_scan(cfg, universe)
    elapsed = time.time() - t0
    print(f"\n⏱️  הסריקה הסתיימה תוך {elapsed:.0f} שניות | נמצאו {len(signals)} סיגנלים (ציון ≥ {cfg.min_score}).\n")

    if not signals:
        print("😴 לא נמצאו איתותים העומדים בכל הקריטריונים היום.\n")
        return 0

    signals = signals[: args.limit]

    # שלב 3: מועצת AI
    for sig in signals:
        sig.ai_analysis = run_ai_council(sig, regime, cfg)

    # שלב 4: פלט טבלאי
    headers = ["טיקר", "ציון", "תבניות", "כניסה", "סטופ", "TP1", "TP2", "RVOL", "R:R"]
    rows = [_fmt_signal_row(s) for s in signals]
    if HAS_TABULATE:
        print(tabulate(rows, headers=headers, tablefmt="fancy_grid"))
    else:
        print(" | ".join(headers))
        for r in rows:
            print(" | ".join(str(x) for x in r))
    print()
    for sig in signals:
        v = sig.ai_analysis.get("final_verdict", "?") if sig.ai_analysis else "?"
        print(f"  🤖 {sig.ticker}: פסיקת המועצה — {v} | {sig.pattern_names_he}")
    print()

    # שלב 5: רישום ליומן
    written = db_log_signals(signals, regime)
    print(f"💾 נרשמו {written} סיגנלים חדשים ליומן ({DB_PATH}).")

    # שלב 6: התראות Telegram
    if not args.no_telegram:
        sent = 0
        for sig in signals:
            if send_telegram_alert(format_telegram_card(sig, regime), cfg):
                sent += 1
        print(f"📨 נשלחו {sent}/{len(signals)} התראות Telegram.\n")

    print("✅ הריצה הושלמה בהצלחה.\n")
    return 0


# ──────────────────────────────────────────────────────────────────────────────
# ממשק Streamlit — אפליקציית ווב/מובייל בעברית (RTL)
# ──────────────────────────────────────────────────────────────────────────────

RTL_CSS = """
<style>
    .stApp { direction: rtl; }
    .stApp, .stMarkdown, p, h1, h2, h3, h4, label, .stTabs { text-align: right; }
    .stTabs [data-baseweb="tab-list"] { direction: rtl; gap: 4px; }
    .stTabs [data-baseweb="tab"] { font-weight: 600; }
    div[data-testid="stMetric"] { direction: rtl; text-align: right; }

    .q-card {
        background: linear-gradient(145deg, #101826 0%, #1a2740 100%);
        border: 1px solid #2c3e5d; border-radius: 16px;
        padding: 18px 20px; margin: 12px 0; color: #eef2f8;
        box-shadow: 0 4px 14px rgba(0,0,0,0.35);
    }
    .q-card h3 { margin: 0 0 6px 0; color: #ffffff; }
    .q-sub { color: #9fb0c9; font-size: 0.85rem; margin-bottom: 10px; }
    .q-badges { display: flex; flex-wrap: wrap; gap: 8px; direction: rtl; }
    .q-badge {
        border-radius: 10px; padding: 6px 12px; font-size: 0.86rem;
        font-weight: 700; color: #fff; display: inline-block;
    }
    .q-entry { background: #1f6feb; }
    .q-stop  { background: #d1242f; }
    .q-tp1   { background: #bf8700; }
    .q-tp2   { background: #1a7f37; }
    .q-score { background: #6f42c1; }
    .q-rvol  { background: #0d7d8c; }
    .q-patterns { margin-top: 10px; color: #cdd9ec; font-size: 0.9rem; }
    .q-regime {
        border-radius: 14px; padding: 14px 18px; margin: 8px 0 16px 0;
        font-weight: 600; color: #fff;
    }
    .q-regime.GREEN  { background: linear-gradient(90deg,#1a7f37,#2ea043); }
    .q-regime.YELLOW { background: linear-gradient(90deg,#9a6700,#bf8700); }
    .q-regime.RED    { background: linear-gradient(90deg,#a40e26,#d1242f); }
</style>
"""


def _render_signal_card(st_mod: Any, sig: Signal, regime: MarketRegime, cfg: QuantumConfig) -> None:
    """מרנדר כרטיס סיגנל ויזואלי בודד, כולל מגירת ניתוח מועצת ה-AI."""
    stop_pct = (sig.stop / sig.entry - 1) * 100
    short_txt = (f" | שורט מהצף: {sig.short_float*100:.1f}%"
                 if sig.short_float is not None and sig.short_float >= 0.10 else "")
    st_mod.markdown(
        f"""
        <div class="q-card">
          <h3>💎 {sig.ticker} <span style="font-size:0.8rem;color:#9fb0c9;">{sig.name}</span></h3>
          <div class="q-sub">{sig.sector or 'סקטור לא ידוע'} | CMF: {sig.cmf}{short_txt} |
               מרחק משיא 52ש': {sig.dist_52w_high}%</div>
          <div class="q-badges">
            <span class="q-badge q-score">⭐ ציון {sig.score}/100</span>
            <span class="q-badge q-entry">🎯 כניסה ${sig.entry:,.2f}</span>
            <span class="q-badge q-stop">🛑 סטופ ${sig.stop:,.2f} ({stop_pct:.1f}%)</span>
            <span class="q-badge q-tp1">🥇 TP1 ${sig.tp1:,.2f}</span>
            <span class="q-badge q-tp2">🏆 TP2 ${sig.tp2:,.2f}</span>
            <span class="q-badge q-rvol">📊 RVOL {sig.rvol}x | R:R 1:{sig.rr}</span>
          </div>
          <div class="q-patterns">🧩 <b>תבניות:</b> {sig.pattern_names_he}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    with st_mod.expander(f"🤖 ניתוח מועצת ה-AI — {sig.ticker}"):
        if st_mod.button("הפעל ניתוח מועצה", key=f"ai_{sig.ticker}"):
            with st_mod.spinner("שלושת הסוכנים מתדיינים..."):
                sig.ai_analysis = run_ai_council(sig, regime, cfg)
                st_mod.session_state[f"ai_result_{sig.ticker}"] = sig.ai_analysis
        result = st_mod.session_state.get(f"ai_result_{sig.ticker}")
        if result:
            a1 = result.get("agent1_quant", {})
            a2 = result.get("agent2_catalyst", {})
            a3 = result.get("agent3_risk", {})
            verdict = result.get("final_verdict", "?")
            v_emoji = "✅" if verdict == "Approved" else "⚠️"
            st_mod.markdown(f"**🔬 סוכן 1 — מומחה קוונט (ציון {a1.get('grade','?')}):** {a1.get('analysis','')}")
            st_mod.markdown(f"**⚡ סוכן 2 — קטליזטורים וזרימת פקודות (ציון {a2.get('grade','?')}):** {a2.get('analysis','')}")
            st_mod.markdown(f"**🛡️ סוכן 3 — קצין סיכונים ראשי:** {a3.get('analysis','')}")
            st_mod.markdown(f"### {v_emoji} פסיקה סופית: **{verdict}** | ביטחון: {result.get('conviction','?')}/10")
            st_mod.caption(f"מקור הניתוח: {result.get('source','')}")
        else:
            st_mod.caption("לחץ על הכפתור להפעלת דיון שלושת הסוכנים (או Fallback כמותי ללא מפתח API).")


def run_streamlit_app() -> None:
    """נקודת הכניסה לאפליקציית ה-Streamlit — 4 טאבים, עברית מלאה, RTL."""
    import streamlit as st

    st.set_page_config(page_title=APP_NAME, page_icon="🚀", layout="centered")
    st.markdown(RTL_CSS, unsafe_allow_html=True)

    cfg = load_config()
    if "gemini_key" in st.session_state and st.session_state["gemini_key"]:
        cfg.gemini_api_key = st.session_state["gemini_key"]
    if "tg_token" in st.session_state and st.session_state["tg_token"]:
        cfg.telegram_bot_token = st.session_state["tg_token"]
    if "tg_chat" in st.session_state and st.session_state["tg_chat"]:
        cfg.telegram_chat_id = st.session_state["tg_chat"]

    st.title("🚀 Quantum Ultimate v3.0")
    st.caption("מערכת סריקה כמותית לאיתור מניות עם פוטנציאל +100% | סווינג אסימטרי 2 שבועות–4 חודשים")

    tab_scan, tab_sizer, tab_journal, tab_settings = st.tabs(
        ["🚀 סורק חי", "📐 מחשבון פוזיציה", "📈 יומן ולמידה", "⚙️ הגדרות"]
    )

    # ── טאב 1: סורק חי ──
    with tab_scan:
        col1, col2 = st.columns(2)
        with col1:
            uni_mode = st.radio("היקף סריקה", ["⚡ מהיר (ממוקד)", "🌐 רחב (מלא)"], horizontal=True)
        with col2:
            min_score = st.slider("סף ציון קונפלואנס", 50, 95, cfg.min_score, 1)
        cfg.min_score = int(min_score)

        if st.button("🔍 סרוק את השוק עכשיו", type="primary", use_container_width=True):
            with st.spinner("מנתח משטר שוק מאקרו (SPY / VIX)..."):
                regime = analyze_market_regime(cfg)
            st.session_state["regime"] = regime

            st.markdown(
                f"""<div class="q-regime {regime.regime}">{regime.emoji}
                משטר שוק: {regime.regime} | חשיפה מותרת: {regime.exposure_pct}%<br>
                <span style="font-weight:400;font-size:0.9rem;">{regime.description}</span></div>""",
                unsafe_allow_html=True,
            )

            universe = get_universe("broad" if "רחב" in uni_mode else "fast")
            progress = st.progress(0, text=f"סורק {len(universe)} נכסים...")

            def _cb(done: int, total: int, ticker: str) -> None:
                progress.progress(min(1.0, done / total), text=f"נסרק: {ticker} ({done}/{total})")

            t0 = time.time()
            signals = run_scan(cfg, universe, progress_cb=_cb)
            progress.progress(1.0, text=f"הסריקה הושלמה תוך {time.time()-t0:.0f} שניות ✅")
            st.session_state["signals"] = signals

            if signals:
                written = db_log_signals(signals, regime)
                st.success(f"נמצאו {len(signals)} סיגנלים איכותיים! ({written} נרשמו ליומן)")
            else:
                st.info("😴 לא נמצאו איתותים העומדים בכל הקריטריונים כרגע. השוק לא מציע כעת עסקאות אסימטריות — וזה בסדר גמור. סבלנות היא יתרון תחרותי.")

        regime_state: Optional[MarketRegime] = st.session_state.get("regime")
        for sig in st.session_state.get("signals", []):
            _render_signal_card(st, sig, regime_state or MarketRegime(), cfg)

    # ── טאב 2: מחשבון פוזיציה ──
    with tab_sizer:
        st.subheader("📐 מחשבון גודל פוזיציה דינמי")
        st.caption("מניות לקנייה = ⌊(הון × סיכון%) ÷ (כניסה − סטופ)⌋ | תקרת הקצאה: 25% מההון")
        account = st.number_input("💰 הון בחשבון ($)", min_value=100.0, value=10000.0, step=500.0)
        risk_pct = st.number_input("⚠️ סיכון לעסקה (%)", min_value=0.1, max_value=5.0, value=1.0, step=0.1)

        scanned: List[Signal] = st.session_state.get("signals", [])
        if scanned:
            pick = st.selectbox("בחר סיגנל מהסריקה האחרונה", [s.ticker for s in scanned])
            chosen = next(s for s in scanned if s.ticker == pick)
            entry_val, stop_val = chosen.entry, chosen.stop
            st.caption(f"נטען אוטומטית: כניסה ${entry_val:,.2f} | סטופ ${stop_val:,.2f}")
        else:
            entry_val = st.number_input("🎯 מחיר כניסה ($)", min_value=0.01, value=10.0, step=0.01)
            stop_val = st.number_input("🛑 מחיר סטופ ($)", min_value=0.01, value=9.0, step=0.01)

        shares, alloc, dollar_risk = position_size(account, risk_pct, entry_val, stop_val)
        c1, c2, c3 = st.columns(3)
        c1.metric("🧮 מניות לקנייה", f"{shares:,}")
        c2.metric("💵 הקצאה דולרית", f"${alloc:,.0f}")
        c3.metric("🩸 סיכון בפועל", f"${dollar_risk:,.0f}")
        if shares == 0 and entry_val > stop_val:
            st.warning("ההון או אחוז הסיכון נמוכים מדי ביחס למרחק הסטופ — הפוזיציה המחושבת היא 0 מניות.")
        elif entry_val <= stop_val:
            st.error("מחיר הסטופ חייב להיות נמוך ממחיר הכניסה.")
        else:
            st.info(
                f"💡 תוכנית: קנה {shares:,} מניות. ב-TP1 (+35%) מכור מחצית והזז סטופ לנקודת האיזון. "
                f"היתרה רצה ליעד +100%."
            )

    # ── טאב 3: יומן ולמידה ──
    with tab_journal:
        st.subheader("📈 מרכז הלמידה ויומן הסיגנלים")
        if st.button("🔄 עדכן ביצועים (ביקורת היסטורית)", use_container_width=True):
            with st.spinner("מבקר את ביצועי הסיגנלים ההיסטוריים מול נתוני השוק..."):
                st.session_state["audit"] = audit_performance()
        stats = st.session_state.get("audit")
        if stats is None:
            with db_connect() as _conn:
                db_init()
            stats = {"total": len(db_fetch_signals()), "win_rate": 0.0, "tp2": 0, "open": 0,
                     "tp1": 0, "stopped": 0, "tp2_rate": 0.0}
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("📒 סה\"כ סיגנלים", f"{stats.get('total', 0)}")
        m2.metric("🏆 אחוז הצלחה", f"{stats.get('win_rate', 0.0)}%")
        m3.metric("🚀 פגיעות TP2", f"{stats.get('tp2', 0)}")
        m4.metric("🔓 פתוחים", f"{stats.get('open', 0)}")

        journal_df = db_fetch_signals()
        if journal_df.empty:
            st.info("היומן ריק עדיין — הרץ סריקה ראשונה כדי להתחיל לצבור היסטוריה ולמידה.")
        else:
            st.dataframe(journal_df, use_container_width=True, hide_index=True)

    # ── טאב 4: הגדרות ──
    with tab_settings:
        st.subheader("⚙️ הגדרות אינטגרציה")
        st.caption("המפתחות נשמרים מקומית בלבד (quantum_config.json) ולעולם אינם נשלחים לשרת חיצוני.")
        gemini_key = st.text_input("🔑 Gemini API Key", value=cfg.gemini_api_key, type="password")
        tg_token = st.text_input("🤖 Telegram Bot Token", value=cfg.telegram_bot_token, type="password")
        tg_chat = st.text_input("💬 Telegram Chat ID", value=cfg.telegram_chat_id)
        if st.button("💾 שמור הגדרות", use_container_width=True):
            st.session_state["gemini_key"] = gemini_key
            st.session_state["tg_token"] = tg_token
            st.session_state["tg_chat"] = tg_chat
            if save_config_secrets(gemini_key, tg_token, tg_chat):
                st.success("ההגדרות נשמרו בהצלחה! ✅")
            else:
                st.error("שמירת ההגדרות לקובץ נכשלה — הן פעילות לסשן הנוכחי בלבד.")
        if st.button("📨 שלח הודעת בדיקה לטלגרם"):
            cfg.telegram_bot_token, cfg.telegram_chat_id = tg_token, tg_chat
            ok = send_telegram_alert(f"✅ *{APP_NAME}* — חיבור הטלגרם תקין!", cfg)
            st.success("ההודעה נשלחה!") if ok else st.error("השליחה נכשלה — בדוק Token ו-Chat ID.")

        st.divider()
        st.markdown(
            """
            **⏰ תזמון אוטומטי (Cron) לסופי שבוע:**
            ```bash
            0 9 * * 6 /usr/bin/python3 quantum_ultimate.py --cli --universe broad
            ```
            **📱 התקנה כאפליקציית מובייל (PWA):** פתח את הכתובת בדפדפן הנייד ← תפריט ← "הוסף למסך הבית".
            """
        )
        st.caption("⚠️ המערכת מיועדת למחקר ולימוד בלבד ואינה מהווה ייעוץ השקעות.")


# ──────────────────────────────────────────────────────────────────────────────
# נקודת כניסה ראשית
# ──────────────────────────────────────────────────────────────────────────────

def main() -> int:
    """ניתוב בין מצב CLI (דגל --cli) לבין אפליקציית Streamlit."""
    parser = argparse.ArgumentParser(
        prog="quantum_ultimate.py",
        description=f"{APP_NAME} — סורק סווינג אסימטרי (+100%) | מצב CLI ומצב Streamlit",
    )
    parser.add_argument("--cli", action="store_true", help="הפעלה במצב CLI/Cron ללא ממשק גרפי")
    parser.add_argument("--universe", choices=["fast", "broad"], default="fast", help="היקף היקום לסריקה")
    parser.add_argument("--min-score", type=int, default=0, help="סף ציון קונפלואנס (ברירת מחדל: 65)")
    parser.add_argument("--limit", type=int, default=10, help="מספר סיגנלים מרבי לדיווח")
    parser.add_argument("--no-telegram", action="store_true", help="ביטול שליחת התראות Telegram")
    parser.add_argument("--audit", action="store_true", help="הרצת ביקורת ביצועים היסטורית בלבד")
    parser.add_argument("--force", action="store_true", help="סריקה גם במשטר שוק אדום")
    args, _unknown = parser.parse_known_args()

    if args.cli:
        try:
            return run_cli(args)
        except KeyboardInterrupt:
            print("\n⛔ הריצה הופסקה על ידי המשתמש.")
            return 130
        except Exception:
            log.error("שגיאה קריטית במצב CLI:\n%s", traceback.format_exc())
            return 1

    # מצב Streamlit
    try:
        run_streamlit_app()
        return 0
    except ImportError:
        print(
            "שגיאה: streamlit אינו מותקן. התקן עם: pip install streamlit\n"
            "או הרץ במצב CLI: python quantum_ultimate.py --cli",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
