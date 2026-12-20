import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

BASE_URL = "https://api.binance.com"
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()

# Pattern settings. The weak-pullback interpretation is a retracement of
# 50% or less of the impulse from the sweep low to the impulse high.
MIN_PULLBACK_RETRACE = float(os.getenv("MIN_PULLBACK_RETRACE", "0.50"))
MIN_IMPULSE_PCT = float(os.getenv("MIN_IMPULSE_PCT", "0.08"))  # 8%
MAX_SYMBOLS = int(os.getenv("MAX_SYMBOLS", "0"))  # 0 = all eligible USDT spot pairs
REQUEST_PAUSE = float(os.getenv("REQUEST_PAUSE", "0.12"))
STATE_FILE = Path(".state/sent.json")

session = requests.Session()
session.headers.update({"User-Agent": "D1-H4-Pattern-Scanner/1.0"})


def api_get(path, params=None):
    response = session.get(BASE_URL + path, params=params, timeout=20)
    response.raise_for_status()
    return response.json()


def get_symbols():
    info = api_get("/api/v3/exchangeInfo")
    symbols = [
        item["symbol"] for item in info["symbols"]
        if item.get("status") == "TRADING"
        and item.get("quoteAsset") == "USDT"
        and item.get("isSpotTradingAllowed", False)
        and not any(tag in item["baseAsset"] for tag in ("UP", "DOWN", "BULL", "BEAR"))
    ]
    if MAX_SYMBOLS > 0:
        tickers = api_get("/api/v3/ticker/24hr")
        volumes = {t["symbol"]: float(t.get("quoteVolume", 0)) for t in tickers}
        symbols.sort(key=lambda s: volumes.get(s, 0), reverse=True)
        symbols = symbols[:MAX_SYMBOLS]
    return symbols


def klines(symbol, interval, limit=120):
    rows = api_get("/api/v3/klines", {
        "symbol": symbol, "interval": interval, "limit": limit
    })
    # Binance kline: open time, open, high, low, close, volume, close time...
    return [{
        "time": int(r[0]),
        "open": float(r[1]),
        "high": float(r[2]),
        "low": float(r[3]),
        "close": float(r[4]),
        "close_time": int(r[6]),
    } for r in rows]


def ema(values, period):
    if len(values) < period:
        return None
    alpha = 2 / (period + 1)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = value * alpha + result * (1 - alpha)
    return result


def pivot_lows(candles, left=2, right=2):
    points = []
    for i in range(left, len(candles) - right):
        low = candles[i]["low"]
        if all(low < candles[j]["low"] for j in range(i-left, i)) and \
           all(low <= candles[j]["low"] for j in range(i+1, i+right+1)):
            points.append((i, low))
    return points


def find_daily_setup(candles):
    # Use completed daily candles only; the last candle may still be forming.
    candles = candles[:-1]
    if len(candles) < 35:
        return None

    pivots = pivot_lows(candles)
    if len(pivots) < 2:
        return None

    # Look for a prior confirmed swing low, a later sweep below it,
    # then a strong bullish impulse and a shallow pullback.
    for prior_idx, prior_low in reversed(pivots[:-1]):
        search_end = min(len(candles) - 8, prior_idx + 25)
        for sweep_idx in range(prior_idx + 3, search_end):
            if candles[sweep_idx]["low"] >= prior_low:
                continue

            post_sweep = candles[sweep_idx + 1:]
            if len(post_sweep) < 5:
                continue

            impulse_idx_rel = max(range(len(post_sweep)), key=lambda k: post_sweep[k]["high"])
            impulse_idx = sweep_idx + 1 + impulse_idx_rel
            impulse_high = candles[impulse_idx]["high"]
            sweep_low = candles[sweep_idx]["low"]

            if impulse_idx - sweep_idx < 3 or impulse_idx >= len(candles) - 2:
                continue

            impulse_pct = (impulse_high - sweep_low) / max(sweep_low, 1e-12)
            if impulse_pct < MIN_IMPULSE_PCT:
                continue

            current_close = candles[-1]["close"]
            if impulse_high <= sweep_low:
                continue
            retracement = (impulse_high - current_close) / (impulse_high - sweep_low)

            # Current price should be in a pullback, not already below the sweep.
            if not (MIN_PULLBACK_RETRACE < retracement < 1.0):
                continue
            if current_close >= impulse_high:
                continue

            return {
                "sweep_low": sweep_low,
                "prior_low": prior_low,
                "impulse_high": impulse_high,
                "impulse_pct": impulse_pct,
                "retracement": retracement,
                "daily_time": candles[-1]["time"],
            }
    return None


def h1_confirmation(candles):
    candles = candles[:-1]  # completed H4 candles only
    if len(candles) < 55:
        return False
    closes = [c["close"] for c in candles]
    e20, e50 = ema(closes, 20), ema(closes, 50)
    last = candles[-1]
    previous = candles[-2]
    bullish_candle = last["close"] > last["open"]
    improving_close = last["close"] > previous["close"]
    return bool(e20 and e50 and e20 > e50 and last["close"] > e20
                and bullish_candle and improving_close)


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


def send_telegram(message):
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError("Missing BOT_TOKEN or CHAT_ID GitHub Actions secrets.")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    response = requests.post(url, json={
        "chat_id": CHAT_ID,
        "text": message,
        "disable_web_page_preview": True
    }, timeout=20)
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")


def main():
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError("Set BOT_TOKEN and CHAT_ID in GitHub Secrets first.")

    symbols = get_symbols()
    state = load_state()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # Keep only recent keys to prevent state file growing indefinitely.
    state = {k: v for k, v in state.items() if v.get("day") == today}

    checked = 0
    alerts = 0
    errors = 0

    print(f"Scanning {len(symbols)} Binance USDT spot pairs...")
    for symbol in symbols:
        try:
            daily = klines(symbol, "1d", 100)
            setup = find_daily_setup(daily)
            if setup and h1_confirmation(klines(symbol, "1h", 100)):
                key = f"{symbol}:{setup['daily_time']}"
                if key not in state:
                    message = (
                        f"🔎 D1 + H1 Pattern Scanner\n\n"
                        f"جفت‌ارز: {symbol}\n"
                        f"الگو: شکست کف سوئینگ + صعود قوی + اصلاح ضعیف\n"
                        f"کف سوئینگ قبلی: {setup['prior_low']:.8g}\n"
                        f"کف شکست: {setup['sweep_low']:.8g}\n"
                        f"سقف حرکت صعودی: {setup['impulse_high']:.8g}\n"
                        f"قدرت حرکت صعودی: {setup['impulse_pct']*100:.1f}%\n"
                        f"میزان اصلاح: {setup['retracement']*100:.1f}%\n"
                        f"تأیید H1: مثبت\n\n"
                        f"این فقط هشدار الگوریتمی است، نه توصیه خرید یا فروش."
                    )
                    send_telegram(message)
                    state[key] = {"day": today}
                    alerts += 1
            checked += 1
        except Exception as exc:
            errors += 1
            print(f"Error {symbol}: {exc}")
        time.sleep(REQUEST_PAUSE)

    save_state(state)
    print(f"Finished. Checked={checked}, alerts={alerts}, errors={errors}")


if __name__ == "__main__":
    main()
