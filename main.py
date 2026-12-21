import json
import math
import os
import re
import requests

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
STATE_FILE = "state.json"

# --- منبع اصلی: estjt.ir ---
ESTJT_AJAX_URL = "https://www.estjt.ir/wp-admin/admin-ajax.php"
ESTJT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.estjt.ir/tv/",
    "X-Requested-With": "XMLHttpRequest",
}

# --- منابع پشتیبان: TGJU و Boorsi ---
TGJU_PROFILE_URL = "https://www.tgju.org/profile/geram18"
TGJU_HISTORY_URL = "https://api.tgju.org/v1/market/indicator/summary-table-data/geram18"
BOORSI_URL = "https://api.boorsi.net/api/charting/dossier/%D8%B7%D9%84%D8%A7%20%DB%B1%DB%B8%20%D8%B9%DB%8C%D8%A7%D8%B1"

# --- تنظیمات تحلیل تکنیکال ---
PIVOT_LEFT = 3
PIVOT_RIGHT = 3
LOOKBACK_CANDLES = 60
ZONE_TOLERANCE_PCT = 0.0025
MIN_BREAKOUT_GAIN_PCT = 0.0025
RSI_OVERBOUGHT = 72.0
RSI_OVERSOLD_REBOUND = 55.0

# --- تنظیمات کارمزد و حد سود/ضرر ---
BUY_FEE_PCT = 0.005
SELL_FEE_PCT = 0.005
TARGET_NET_AFTER_BE = 0.01
FALLBACK_SL_PCT = 0.015

BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
    "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.tgju.org/profile/geram18",
    "User-Agent": ESTJT_HEADERS["User-Agent"],
}


def fmt(x):
    return "{:,.0f}".format(x)


def send_telegram(message, reply_markup=None):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        r = requests.post(url, json=payload, timeout=15)
        if r.status_code != 200:
            print(f"Telegram HTTP {r.status_code}: {r.text[:200]}")
            return False
        return True
    except Exception as e:
        print(f"Telegram send error: {e}")
        return False


def answer_callback_query(callback_id, text):
    if not TELEGRAM_TOKEN or not callback_id:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/answerCallbackQuery"
    try:
        requests.post(
            url,
            json={"callback_query_id": callback_id, "text": text, "show_alert": True},
            timeout=10,
        )
    except Exception:
        pass


def _parse_number(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = re.sub(r"<[^>]+>", "", str(val))
    persian_digits = str.maketrans("۰۱۲۳۴۵۶۷۸۹٬", "0123456789,")
    s = s.translate(persian_digits).strip().replace(",", "").replace(" ", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _normalize_toman(raw_price, allow_rial_div=True):
    if raw_price is None or not math.isfinite(raw_price) or raw_price <= 0:
        return None
    price_toman = float(raw_price)
    if allow_rial_div and price_toman > 100_000_000:
        price_toman /= 10.0
    if 1_000_000 <= price_toman <= 200_000_000:
        return price_toman
    return None


def calc_exit_levels(entry_price):
    effective_buy_cost = entry_price * (1.0 + BUY_FEE_PCT)
    breakeven_price = effective_buy_cost / (1.0 - SELL_FEE_PCT)
    tp1_price = breakeven_price * (1.0 + TARGET_NET_AFTER_BE)
    tp2_price = tp1_price * 1.005
    sl_price = entry_price * (1.0 - FALLBACK_SL_PCT)
    return breakeven_price, tp1_price, tp2_price, sl_price


def net_profit_toman(entry_price, current_price):
    total_buy_cost = entry_price * (1.0 + BUY_FEE_PCT)
    net_sell_proceeds = current_price * (1.0 - SELL_FEE_PCT)
    return net_sell_proceeds - total_buy_cost


def force_reply_markup(placeholder="قیمت به تومان را بنویس..."):
    return {
        "force_reply": True,
        "selective": True,
        "input_field_placeholder": placeholder,
    }


def sync_telegram_feedback(state):
    """کلیک دکمه‌ها و عددهای بعدی کاربر را با pending_action ثبت می‌کند"""
    if not TELEGRAM_TOKEN or not CHAT_ID:
        return state

    offset = state.get("tg_offset", 0)
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
    params = {"timeout": 0, "allowed_updates": json.dumps(["callback_query", "message"])}
    if offset:
        params["offset"] = offset

    try:
        r = requests.get(url, params=params, timeout=15)
        if r.status_code != 200:
            return state
        data = r.json()
        updates = data.get("result", []) if isinstance(data, dict) else []
    except Exception as e:
        print(f"getUpdates warning: {e}")
        return state

    new_offset = offset
    for upd in updates:
        upd_id = upd.get("update_id", 0)
        if upd_id >= new_offset:
            new_offset = upd_id + 1

        # 1) کلیک روی دکمه‌ها
        cb = upd.get("callback_query")
        if cb:
            from_chat = str(cb.get("message", {}).get("chat", {}).get("id", ""))
            if from_chat != str(CHAT_ID):
                continue
            cb_data = cb.get("data", "")
            cb_id = cb.get("id")

            if cb_data.startswith("buy_yes:"):
                try:
                    entry_val = float(cb_data.split(":")[1])
                    state["position"] = {"entry": entry_val, "tp1_alerted": False}
                    state["pending_action"] = None
                    answer_callback_query(cb_id, f"✅ خرید با {fmt(entry_val)} ثبت شد")
                    send_telegram(f"✅ خرید با قیمت <b>{fmt(entry_val)}</b> تومان ثبت شد.")
                except ValueError:
                    pass
            elif cb_data == "buy_ask":
                state["pending_action"] = "buy"
                answer_callback_query(cb_id, "✏️ عدد خرید را بفرست")
                send_telegram(
                    "✏️ در ران بعدی، هر عددی (به تومان) بفرستی به عنوان <b>قیمت خرید</b> ثبت می‌شود:",
                    reply_markup=force_reply_markup("مثلاً 24650000"),
                )
            elif cb_data == "buy_no":
                state["position"] = None
                state["pending_action"] = None
                answer_callback_query(cb_id, "❌ خریدی انجام نشد")
                send_telegram("👌 تایید شد. خریدی انجام نشد و منتظر سیگنال بعدی می‌مانیم.")
            elif cb_data == "sell_ask":
                state["pending_action"] = "sell"
                answer_callback_query(cb_id, "💸 عدد فروش را بفرست")
                send_telegram(
                    "💸 در ران بعدی، هر عددی (به تومان) بفرستی به عنوان <b>قیمت فروش</b> ثبت می‌شود:",
                    reply_markup=force_reply_markup("مثلاً 25250000"),
                )
            continue

        # 2) پیام متنی کاربر
        msg = upd.get("message")
        if not msg:
            continue
        from_chat = str(msg.get("chat", {}).get("id", ""))
        if from_chat != str(CHAT_ID):
            continue

        text = (msg.get("text") or "").strip()
        if not text:
            continue

        if text in ("/cancel", "لغو", "صفر"):
            state["pending_action"] = None
            state["position"] = None
            send_telegram("👌 حالت انتظار و پوزیشن فعلی صفر شد.")
            continue

        nums = re.findall(r"[0-9۰-۹,٬]{7,15}", text)
        parsed_price = _normalize_toman(_parse_number(nums[0]), allow_rial_div=False) if nums else None
        pending = state.get("pending_action")

        if parsed_price is not None and pending == "buy":
            state["position"] = {"entry": parsed_price, "tp1_alerted": False}
            state["pending_action"] = None
            be, tp1, tp2, sl = calc_exit_levels(parsed_price)
            send_telegram(
                f"✅ <b>خرید ثبت شد</b>\n"
                f"📥 قیمت ورود: <b>{fmt(parsed_price)}</b> تومان\n"
                f"⚖️ سر‌به‌سر: {fmt(be)} | 🎯 TP1: {fmt(tp1)} | 🛑 SL: {fmt(sl)}"
            )
            continue

        if parsed_price is not None and pending == "sell":
            state["pending_action"] = None
            pos = state.get("position")
            if pos and pos.get("entry"):
                entry = float(pos["entry"])
                net_tmn = net_profit_toman(entry, parsed_price)
                state["position"] = None
                send_telegram(
                    f"🧾 <b>فروش ثبت شد</b>\n"
                    f"📥 خرید: {fmt(entry)} تومان | 📤 فروش: <b>{fmt(parsed_price)}</b> تومان\n"
                    f"💰 سود/زیان خالص ۱ گرم: <b>{net_tmn:+,.0f}</b> تومان"
                )
            else:
                send_telegram("⚠️ پوزیشن فعالی برای ثبت فروش نبود.")
            continue

        # پشتیبانی از دستور متنی صریح حتی بدون دکمه
        if parsed_price is not None and any(k in text for k in ("خرید", "بخر", "buy")):
            state["position"] = {"entry": parsed_price, "tp1_alerted": False}
            state["pending_action"] = None
            send_telegram(f"✅ خرید با قیمت <b>{fmt(parsed_price)}</b> تومان ثبت شد.")
            continue

        if parsed_price is not None and any(k in text for k in ("فروش", "بفروش", "sell")):
            pos = state.get("position")
            if pos and pos.get("entry"):
                entry = float(pos["entry"])
                net_tmn = net_profit_toman(entry, parsed_price)
                state["position"] = None
                state["pending_action"] = None
                send_telegram(
                    f"🧾 <b>فروش ثبت شد</b>\n"
                    f"📥 خرید: {fmt(entry)} تومان | 📤 فروش: <b>{fmt(parsed_price)}</b> تومان\n"
                    f"💰 سود/زیان خالص ۱ گرم: <b>{net_tmn:+,.0f}</b> تومان"
                )
            else:
                send_telegram("⚠️ پوزیشن فعالی برای ثبت فروش نبود.")

    state["tg_offset"] = new_offset
    return state


def get_estjt_live_price():
    try:
        r = requests.post(
            ESTJT_AJAX_URL,
            data={"action": "tablotala_timer"},
            headers=ESTJT_HEADERS,
            timeout=15,
        )
        print(f"estjt HTTP status: {r.status_code}")
        if r.status_code != 200:
            return None, f"estjt HTTP {r.status_code}"
        payload = r.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not payload.get("success") or not isinstance(data, dict):
            return None, "estjt پاسخ نامعتبر داد."
        irg18 = data.get("IRG18")
        raw_val = irg18.get("value") if isinstance(irg18, dict) else irg18
        val = _parse_number(raw_val)
        toman = _normalize_toman(val, allow_rial_div=True)
        if toman:
            return toman, None
        return None, f"estjt مقدار IRG18 نامعتبر داد: {raw_val!r}"
    except Exception as e:
        return None, f"estjt {type(e).__name__}: {e}"


def get_tgju_live_price():
    try:
        r = requests.get(TGJU_PROFILE_URL, headers=BROWSER_HEADERS, timeout=15)
        if r.status_code != 200:
            return None, f"TGJU HTTP {r.status_code}"
        html = r.text
        patterns = [
            r'data-col="info\.last_trade\.PDrCotVal"[^>]*>([^<]+)<',
            r'"p"\s*:\s*"([0-9,]+)"',
            r'نرخ فعلی[^0-9۰-۹]{0,40}([0-9۰-۹,٬]{7,15})',
        ]
        for pat in patterns:
            m = re.search(pat, html)
            if m:
                val = _parse_number(m.group(1))
                toman = _normalize_toman(val)
                if toman:
                    return toman, None
        return None, "TGJU 200 داد اما عدد قیمت در HTML پیدا نشد."
    except Exception as e:
        return None, f"TGJU {type(e).__name__}: {e}"


def get_boorsi_live_price():
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": "https://boorsi.net/",
        "Origin": "https://boorsi.net",
        "User-Agent": ESTJT_HEADERS["User-Agent"],
    }
    try:
        r = requests.get(BOORSI_URL, headers=headers, timeout=15)
        if r.status_code != 200:
            return None, f"Boorsi HTTP {r.status_code}"
        data = r.json()
        quote = data.get("quote") if isinstance(data.get("quote"), dict) else data
        for key in ("price", "lastPrice", "close", "previousClose"):
            if isinstance(quote, dict) and quote.get(key) is not None:
                val = _parse_number(quote.get(key))
                toman = _normalize_toman(val)
                if toman:
                    return toman, None
        return None, "Boorsi قیمت معتبر نداشت."
    except Exception as e:
        return None, f"Boorsi {type(e).__name__}: {e}"


def get_live_price():
    errors = []
    for fn, name in ((get_estjt_live_price, "estjt"), (get_tgju_live_price, "TGJU"), (get_boorsi_live_price, "Boorsi")):
        p, e = fn()
        if p is not None:
            return p, name, None
        errors.append(e)
    return None, None, " | ".join(errors)


def calc_rsi(closes, period=14):
    if len(closes) <= period:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / float(period)
    avg_loss = sum(losses[:period]) / float(period)
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / float(period)
        avg_loss = (avg_loss * (period - 1) + losses[i]) / float(period)
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def detect_floor_and_ceiling(highs, lows, closes):
    n = len(closes)
    start_idx = max(PIVOT_LEFT, n - LOOKBACK_CANDLES)
    end_idx = n - PIVOT_RIGHT
    swing_highs, swing_lows = [], []
    for i in range(start_idx, end_idx):
        h_val, l_val = highs[i], lows[i]
        if all(h_val >= highs[j] for j in range(i - PIVOT_LEFT, i + PIVOT_RIGHT + 1) if j != i):
            swing_highs.append(h_val)
        if all(l_val <= lows[j] for j in range(i - PIVOT_LEFT, i + PIVOT_RIGHT + 1) if j != i):
            swing_lows.append(l_val)
    last_price = closes[-1]
    ceilings_above = [h for h in swing_highs if h > last_price * 0.998]
    ceiling = min(ceilings_above) if ceilings_above else (max(swing_highs[-3:]) if swing_highs else max(highs[-20:]))
    floors_below = [l for l in swing_lows if l < last_price * 1.002]
    floor = max(floors_below) if floors_below else (min(swing_lows[-3:]) if swing_lows else min(lows[-20:]))
    if floor >= ceiling:
        floor, ceiling = min(lows[-15:]), max(highs[-15:])
    return floor, ceiling


def fetch_tgju_history():
    params = {"lang": "fa", "order_dir": "desc", "draw": 1, "start": 0, "length": 80}
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
        "Origin": "https://www.tgju.org",
        "Referer": "https://www.tgju.org/profile/geram18/history",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": BROWSER_HEADERS["User-Agent"],
    }
    try:
        r = requests.get(TGJU_HISTORY_URL, params=params, headers=headers, timeout=15)
        if r.status_code != 200:
            return None, f"TGJU History HTTP {r.status_code}"
        payload = r.json()
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        if not rows:
            return None, "TGJU History خالی است."
        rows = list(reversed(rows))
        highs, lows, closes = [], [], []
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 4:
                continue
            p_low = _normalize_toman(_parse_number(row[1]))
            p_high = _normalize_toman(_parse_number(row[2]))
            p_close = _normalize_toman(_parse_number(row[3]))
            if p_close and p_high and p_low:
                highs.append(p_high)
                lows.append(p_low)
                closes.append(p_close)
        if len(closes) < max(PIVOT_LEFT + PIVOT_RIGHT + 2, 16):
            return None, "کندل کافی نیست."
        floor, ceiling = detect_floor_and_ceiling(highs, lows, closes)
        return {
            "floor": floor,
            "ceiling": ceiling,
            "prev_close": closes[-2],
            "last_close": closes[-1],
            "rsi": calc_rsi(closes, period=14),
            "source": "TGJU",
        }, None
    except Exception as e:
        return None, f"TGJU History {type(e).__name__}: {e}"


def build_fallback_chart(price, price_history):
    history = [float(x) for x in price_history if isinstance(x, (int, float)) and math.isfinite(x) and x > 0]
    history.append(float(price))
    history = history[-60:]
    if len(history) < 6:
        return None
    floor, ceiling = min(history), max(history)
    if floor == ceiling:
        ceiling = floor * 1.005
    return {
        "floor": floor,
        "ceiling": ceiling,
        "prev_close": history[-2],
        "last_close": history[-1],
        "rsi": calc_rsi(history, period=min(14, len(history) - 1)),
        "source": "history_fallback",
    }


def load_state():
    default_state = {"position": None, "last_price": None, "price_history": [], "tg_offset": 0, "pending_action": None}
    if not os.path.exists(STATE_FILE):
        return default_state
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default_state
        pos = data.get("position")
        if isinstance(pos, dict) and pos.get("entry"):
            pos = {"entry": float(pos["entry"]), "tp1_alerted": bool(pos.get("tp1_alerted", False))}
        else:
            pos = None
        last_p = data.get("last_price")
        last_p = float(last_p) if last_p is not None else None
        hist = data.get("price_history") if isinstance(data.get("price_history"), list) else []
        tg_offset = int(data.get("tg_offset", 0) or 0)
        pending = data.get("pending_action") if data.get("pending_action") in ("buy", "sell") else None
        return {"position": pos, "last_price": last_p, "price_history": hist, "tg_offset": tg_offset, "pending_action": pending}
    except Exception:
        return default_state


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def evaluate_buy(price, prev_price, chart):
    if not chart:
        return None
    rsi = chart.get("rsi")
    if rsi is not None and rsi >= RSI_OVERBOUGHT:
        return None
    ref_prev = prev_price if prev_price is not None else chart.get("prev_close", price)
    floor, ceiling = chart["floor"], chart["ceiling"]
    floor_low, floor_high = floor * (1.0 - ZONE_TOLERANCE_PCT), floor * (1.0 + ZONE_TOLERANCE_PCT)
    if ((floor_low <= price <= floor_high) or (floor_low <= ref_prev <= floor_high)) and (price > ref_prev) and (rsi is None or rsi < RSI_OVERSOLD_REBOUND):
        return f"برگشت از کف معتبر (~{fmt(floor)})"
    brk_level = ceiling * (1.0 + MIN_BREAKOUT_GAIN_PCT)
    if ref_prev < brk_level <= price:
        return f"شکست سقف معتبر (~{fmt(ceiling)})"
    return None


def main():
    state = load_state()
    state = sync_telegram_feedback(state)

    price, price_src, err = get_live_price()
    if price is None:
        send_telegram(f"⚠️ خطا در دریافت قیمت لحظه‌ای:\n<code>{err}</code>")
        save_state(state)
        return

    prev_price = state.get("last_price")
    pos = state.get("position")
    price_history = state.get("price_history", [])

    chart, _ = fetch_tgju_history()
    if not chart:
        chart = build_fallback_chart(price, price_history)

    sell_btn = {"inline_keyboard": [[{"text": "💸 ثبت فروش با قیمت من", "callback_data": "sell_ask"}]]}

    if pos:
        entry = pos["entry"]
        be, tp1, tp2, sl = calc_exit_levels(entry)
        net_tmn = net_profit_toman(entry, price)
        if price <= sl:
            send_telegram(f"🔴 <b>حد ضرر (SL)</b>\n💰 {fmt(price)} | 📥 ورود: {fmt(entry)}\n📉 سود/زیان: <b>{net_tmn:+,.0f}</b> ت", reply_markup=sell_btn)
            state["position"] = None
        elif price >= tp2:
            send_telegram(f"🟢🟢 <b>هدف دوم (TP2)</b>\n💰 {fmt(price)} | 📥 ورود: {fmt(entry)}\n📈 سود: <b>{net_tmn:+,.0f}</b> ت", reply_markup=sell_btn)
            state["position"] = None
        elif price >= tp1 and not pos.get("tp1_alerted"):
            pos["tp1_alerted"] = True
            state["position"] = pos
            send_telegram(f"🟢 <b>هدف اول (TP1)</b>\n💰 {fmt(price)} | 📥 ورود: {fmt(entry)} | ⚖️ BE: {fmt(be)}\n📈 سود: <b>{net_tmn:+,.0f}</b> ت", reply_markup=sell_btn)
    else:
        signal = evaluate_buy(price, prev_price, chart)
        if signal:
            be, tp1, tp2, sl = calc_exit_levels(price)
            p1_net = net_profit_toman(price, tp1)
            sl_net = net_profit_toman(price, sl)
            rsi_txt = f"RSI: {chart['rsi']:.1f}" if (chart and chart.get("rsi") is not None) else "RSI: N/A"
            floor_txt = fmt(chart["floor"]) if chart else "-"
            ceil_txt = fmt(chart["ceiling"]) if chart else "-"
            src_txt = chart["source"] if chart else "نامشخص"
            buttons = {
                "inline_keyboard": [
                    [
                        {"text": "✅ خرید شد", "callback_data": f"buy_yes:{int(price)}"},
                        {"text": "✏️ قیمت خرید من", "callback_data": "buy_ask"},
                        {"text": "❌ خرید نشد", "callback_data": "buy_no"},
                    ]
                ]
            }
            send_telegram(
                f"🟢 <b>سیگنال خرید [{signal}]</b>\n"
                f"💰 {fmt(price)} ت ({price_src}) | {rsi_txt}\n"
                f"🧱 کف: {floor_txt} | سقف: {ceil_txt} ({src_txt})\n"
                f"⚖️ سر‌به‌سر: {fmt(be)} | 🎯 TP1: {fmt(tp1)} ({p1_net:+,.0f}) | 🛑 SL: {fmt(sl)} ({sl_net:+,.0f})",
                reply_markup=buttons,
            )

    price_history.append(float(price))
    state["price_history"] = price_history[-60:]
    state["last_price"] = float(price)
    save_state(state)


if __name__ == "__main__":
    main()
