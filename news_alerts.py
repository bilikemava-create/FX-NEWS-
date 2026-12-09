#!/usr/bin/env python3
"""
News alerts for trading automation (standard library only).

Covers:
  1. Economic calendar (high-impact USD events): heads-up alerts before release.
  2. Headline news: keyword-filtered RSS feeds, deduplicated.
  3. No-trade window: writes no_trade.json that your bot/strategy can check.

Setup:
  export TELEGRAM_BOT_TOKEN="123456:ABC..."   # from @BotFather
  export TELEGRAM_CHAT_ID="your_chat_id"      # message your bot, then see getUpdates
  python3 news_alerts.py            # run forever
  python3 news_alerts.py --once     # one pass (good for cron / testing)
  python3 news_alerts.py --pine     # print a Pine Script snippet of this week's events
  python3 news_alerts.py --dry      # print alerts instead of sending to Telegram
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

# ------------------------------- CONFIG ---------------------------------
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
COUNTRIES = {"USD"}                 # add "EUR", "GBP" etc. if you trade those
IMPACTS = {"High"}                  # add "Medium" for more events
ALERT_MINUTES_BEFORE = [30, 5]      # heads-up alerts
WINDOW_BEFORE_MIN = 15              # no-trade window starts this long before
WINDOW_AFTER_MIN = 30               # ...and ends this long after the release

RSS_FEEDS = {
    "Fed": "https://www.federalreserve.gov/feeds/press_all.xml",
    "FXStreet": "https://www.fxstreet.com/rss/news",
    "CNBC": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
}
# Headlines must match at least one keyword (case-insensitive).
KEYWORDS = [
    "fed", "fomc", "powell", "rate cut", "rate hike", "interest rate",
    "cpi", "inflation", "ppi", "nfp", "payrolls", "jobless", "unemployment",
    "gdp", "pce", "treasury", "yield", "tariff", "sanction",
    "gold", "xau", "nasdaq", "qq", "tech stocks", "dollar", "dxy",
    "war", "ceasefire", "opec", "oil",
]

POLL_SECONDS = 60
CALENDAR_REFRESH_SECONDS = 30 * 60
RSS_REFRESH_SECONDS = 120

STATE_FILE = "news_state.json"
NO_TRADE_FILE = "no_trade.json"
# ------------------------------------------------------------------------

DRY = "--dry" in sys.argv


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "news-alerts/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if DRY or not token or not chat:
        print("[ALERT]", text, "\n")
        return
    data = urllib.parse.urlencode(
        {"chat_id": chat, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    try:
        urllib.request.urlopen(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20
        ).read()
    except Exception as e:  # keep the loop alive
        print("telegram error:", e, file=sys.stderr)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"sent": [], "seen_headlines": []}


def save_state(state):
    state["sent"] = state["sent"][-500:]
    state["seen_headlines"] = state["seen_headlines"][-1000:]
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


# ------------------------------ calendar ---------------------------------
def parse_events(raw_json):
    """Return sorted list of dicts: {id, title, country, impact, time(utc), forecast, previous}."""
    events = []
    for e in json.loads(raw_json):
        if e.get("country") not in COUNTRIES or e.get("impact") not in IMPACTS:
            continue
        try:
            t = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
        except Exception:
            continue
        events.append(
            {
                "id": f'{e["country"]}|{e["title"]}|{t.isoformat()}',
                "title": e["title"],
                "country": e["country"],
                "impact": e["impact"],
                "time": t,
                "forecast": e.get("forecast") or "-",
                "previous": e.get("previous") or "-",
            }
        )
    return sorted(events, key=lambda x: x["time"])


def fmt_local(dt):
    # Addis Ababa is UTC+3; change if you move.
    return (dt + timedelta(hours=3)).strftime("%a %H:%M")


def check_calendar(events, state, now):
    for ev in events:
        mins = (ev["time"] - now).total_seconds() / 60
        if mins <= 0:
            continue
        # Works with 1-minute polling or 5-minute scheduled runs: alert once for the
        # smallest heads-up threshold we are inside, and mark larger ones as sent.
        due = [m for m in sorted(ALERT_MINUTES_BEFORE) if mins <= m]
        if not due:
            continue
        m = due[0]
        if f'{ev["id"]}|{m}' in state["sent"]:
            continue
        for big in ALERT_MINUTES_BEFORE:
            if big >= m:
                state["sent"].append(f'{ev["id"]}|{big}')
        send_telegram(
            f'\u26a0\ufe0f {ev["country"]} {ev["title"]} in ~{round(mins)} min '
            f'({fmt_local(ev["time"])} UTC+3)\n'
            f'Forecast: {ev["forecast"]} | Previous: {ev["previous"]}\n'
            f"No-trade window: {WINDOW_BEFORE_MIN} min before to {WINDOW_AFTER_MIN} min after."
        )


def update_no_trade(events, now):
    active, reason, until = False, "", None
    for ev in events:
        start = ev["time"] - timedelta(minutes=WINDOW_BEFORE_MIN)
        end = ev["time"] + timedelta(minutes=WINDOW_AFTER_MIN)
        if start <= now <= end:
            active, reason, until = True, f'{ev["country"]} {ev["title"]}', end
            break
    nxt = next((e for e in events if e["time"] > now), None)
    with open(NO_TRADE_FILE, "w") as f:
        json.dump(
            {
                "active": active,
                "reason": reason,
                "until_utc": until.isoformat() if until else None,
                "next_event": nxt["title"] if nxt else None,
                "next_event_utc": nxt["time"].isoformat() if nxt else None,
                "updated_utc": now.isoformat(),
            },
            f,
            indent=2,
        )
    return active


# ------------------------------ headlines --------------------------------
KW_RE = re.compile("|".join(re.escape(k) for k in KEYWORDS), re.I)


def parse_rss(raw_xml):
    root = ET.fromstring(raw_xml)
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        if title:
            items.append((title, link))
    if not items:  # Atom fallback
        ns = "{http://www.w3.org/2005/Atom}"
        for en in root.iter(ns + "entry"):
            title = (en.findtext(ns + "title") or "").strip()
            link_el = en.find(ns + "link")
            link = link_el.get("href", "") if link_el is not None else ""
            if title:
                items.append((title, link))
    return items


def check_headlines(state, first_run):
    for name, url in RSS_FEEDS.items():
        try:
            items = parse_rss(http_get(url))
        except Exception as e:
            print(f"feed {name} failed: {e}", file=sys.stderr)
            continue
        for title, link in items:
            key = re.sub(r"\W+", " ", title.lower()).strip()
            if key in state["seen_headlines"]:
                continue
            state["seen_headlines"].append(key)
            # On the very first run just learn what exists; don't spam old news.
            if first_run:
                continue
            if KW_RE.search(title):
                send_telegram(f"\U0001f4f0 [{name}] {title}\n{link}")


# --------------------------------- pine ----------------------------------
def print_pine(events):
    stamps = ", ".join(str(int(e["time"].timestamp() * 1000)) for e in events)
    print(
        f"""//@version=5
// High-impact event times (UTC ms) for this week. Regenerate weekly with: python3 news_alerts.py --pine
newsTimes = array.from({stamps})
beforeMs = {WINDOW_BEFORE_MIN} * 60 * 1000
afterMs  = {WINDOW_AFTER_MIN} * 60 * 1000

inNewsWindow = false
for t in newsTimes
    if time >= t - beforeMs and time <= t + afterMs
        inNewsWindow := true

// Use it: gate your entries, e.g.  longCond = baseLongCond and not inNewsWindow
bgcolor(inNewsWindow ? color.new(color.red, 85) : na)"""
    )


# --------------------------------- main ----------------------------------
def main():
    state = load_state()
    first_run = not state["seen_headlines"]
    events, last_cal, last_rss = [], 0, 0
    once = "--once" in sys.argv

    while True:
        now = datetime.now(timezone.utc)
        t = time.time()
        if t - last_cal > CALENDAR_REFRESH_SECONDS or not events:
            try:
                events = parse_events(http_get(CALENDAR_URL))
                last_cal = t
            except Exception as e:
                print("calendar fetch failed:", e, file=sys.stderr)
                last_cal = t - CALENDAR_REFRESH_SECONDS + 60  # retry in 1 min
        check_calendar(events, state, now)
        update_no_trade(events, now)

        if t - last_rss > RSS_REFRESH_SECONDS:
            check_headlines(state, first_run)
            first_run = False
            last_rss = t

        save_state(state)
        if once:
            break
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    if "--pine" in sys.argv:
        print_pine(parse_events(http_get(CALENDAR_URL)))
    else:
        main()
