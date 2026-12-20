"""
Stock Order Bot
---------------
Watches NSE company filings and sends a Telegram alert when a SMALL company
reports a BIG order (order value compared with its market cap).

Runs on GitHub Actions (see .github/workflows/alerts.yml). Free, open source.
For personal use only. Not investment advice.

Usage:
    python bot.py            # normal run (check filings, send alerts, evening digest)
    python bot.py --test     # send a test message + a summary of the last few days
    python bot.py --dry-run  # do everything but print messages instead of sending
"""

import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import yaml
from curl_cffi import requests as http

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
STATE_FILE = DATA / "state.json"
ORDERS_FILE = DATA / "orders.csv"
MCAP_FILE = DATA / "mcap.json"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

NSE_HOME = "https://www.nseindia.com"
NSE_FILINGS_PAGE = NSE_HOME + "/companies-listing/corporate-filings-announcements"
NSE_RSS = "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml"
MCAP_URLS = [
    "https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR{ddmmyy}.zip",
    "https://archives.nseindia.com/archives/equities/bhavcopy/pr/PR{ddmmyy}.zip",
]

ORDER_COLUMNS = [
    "id", "filed_at_ist", "board", "symbol", "company", "subject", "order_cr",
    "order_raw", "mcap_cr", "pct_of_mcap", "period", "hot", "session", "link", "summary",
]


def log(*args):
    print(*args, flush=True)


def now_ist():
    return dt.datetime.now(IST)


def load_config():
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


# ───────────────────────────── storage ─────────────────────────────

def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"seen": {}, "digest_sent": "", "fail_count": 0, "fail_warned": False, "started": ""}


def save_state(state):
    DATA.mkdir(exist_ok=True)
    cutoff = (now_ist() - dt.timedelta(days=4)).isoformat()
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= cutoff}
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")


def append_orders(rows):
    if not rows:
        return
    DATA.mkdir(exist_ok=True)
    new_file = not ORDERS_FILE.exists()
    with open(ORDERS_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=ORDER_COLUMNS, extrasaction="ignore")
        if new_file:
            w.writeheader()
        for r in rows:
            w.writerow(r)


def read_orders(since_date):
    if not ORDERS_FILE.exists():
        return []
    with open(ORDERS_FILE, newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if r["filed_at_ist"][:10] >= since_date]


# ───────────────────────────── NSE data ─────────────────────────────

class NSE:
    """Talks to NSE like a normal Chrome browser (NSE blocks plain scripts)."""

    def __init__(self):
        self.s = http.Session(impersonate="chrome")
        self.s.headers.update({"Accept-Language": "en-US,en;q=0.9"})
        self.warm = False

    def _warm_up(self):
        # Opening the page first gives the cookies NSE expects on API calls.
        try:
            r = self.s.get(NSE_FILINGS_PAGE, timeout=30)
            log(f"  NSE page: HTTP {r.status_code} ({r.url})")
        except Exception as exc:
            log(f"  NSE page failed: {exc}")
        self.warm = True

    def announcements(self, board, from_date, to_date):
        if not self.warm:
            self._warm_up()
        params = {
            "index": board,
            "from_date": from_date.strftime("%d-%m-%Y"),
            "to_date": to_date.strftime("%d-%m-%Y"),
        }
        r = self.s.get(
            NSE_HOME + "/api/corporate-announcements",
            params=params,
            headers={
                "Accept": "application/json, text/plain, */*",
                "Referer": NSE_FILINGS_PAGE,
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=45,
        )
        if r.status_code != 200:
            raise RuntimeError(f"NSE API HTTP {r.status_code}")
        data = r.json()
        if isinstance(data, dict):  # some versions wrap the list
            data = data.get("data") or data.get("rows") or []
        return data

    def rss(self):
        r = self.s.get(NSE_RSS, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"NSE RSS HTTP {r.status_code}")
        return r.content

    def get_bytes(self, url):
        r = self.s.get(url, timeout=60)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r.content


def parse_nse_time(text):
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(text.strip(), fmt).replace(tzinfo=IST)
        except (ValueError, AttributeError):
            continue
    return None


def from_api(item, board):
    return {
        "id": f"NSE-{item.get('seq_id') or hashlib.md5(json.dumps(item, sort_keys=True).encode()).hexdigest()[:12]}",
        "board": board,
        "symbol": (item.get("symbol") or "").strip(),
        "company": (item.get("sm_name") or "").strip(),
        "subject": (item.get("desc") or "").strip(),
        "text": (item.get("attchmntText") or "").strip(),
        "summary": (item.get("voiceSummary") or "").strip(),
        "link": (item.get("attchmntFile") or "").strip(),
        "filed_at": parse_nse_time(item.get("an_dt") or item.get("sort_date") or ""),
    }


def from_rss(xml_bytes):
    out = []
    root = ET.fromstring(xml_bytes)
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        desc = (it.findtext("description") or "").strip()
        link = (it.findtext("link") or "").strip()
        subject = ""
        if "|SUBJECT:" in desc:
            desc, subject = [x.strip() for x in desc.split("|SUBJECT:", 1)]
        out.append({
            "id": "NSE-RSS-" + hashlib.md5((link or title + desc).encode()).hexdigest()[:12],
            "board": "equities",
            "symbol": "",
            "company": title,
            "subject": subject,
            "text": desc,
            "summary": "",
            "link": link,
            "filed_at": parse_nse_time(it.findtext("pubDate") or ""),
        })
    return out


def fetch_filings(nse, cfg, days_back=1):
    """Returns (filings, source_note). Tries the NSE API first, then the RSS feed."""
    today = now_ist().date()
    yesterday = today - dt.timedelta(days=days_back)
    filings, errors = [], []
    for board in cfg.get("nse_boards", ["equities"]):
        try:
            items = nse.announcements(board, yesterday, today)
            filings += [from_api(x, board) for x in items]
            log(f"  NSE API {board}: {len(items)} filings")
        except Exception as exc:
            errors.append(f"{board}: {exc}")
            log(f"  NSE API {board} failed: {exc}")
    if filings:
        return filings, "NSE API" + (f" (partly failed: {'; '.join(errors)})" if errors else "")
    try:
        items = from_rss(nse.rss())
        log(f"  NSE RSS: {len(items)} filings")
        return items, "NSE RSS (backup; no summaries, main board only)"
    except Exception as exc:
        errors.append(f"rss: {exc}")
        log(f"  NSE RSS failed: {exc}")
    raise RuntimeError("; ".join(errors))


# ───────────────────────────── order detection ─────────────────────────────

ORDER_SUBJECT = re.compile(r"bagging|receiving of orders|award of order|receipt of order|order win", re.I)
GENERIC_SUBJECT = re.compile(r"^(updates?|general updates?|press release|disclosure|intimation)", re.I)
ORDER_TEXT = re.compile(
    r"(receiv\w*|bagg\w*|secur\w*|bag|won|win\w*|award\w*|bags)\s+(?:an?\s+|the\s+|new\s+|its\s+|repeat\s+|domestic\s+|export\s+|international\s+|major\s+|large\s+|significant\s+){0,3}"
    r"(orders?|contracts?|work\s+orders?|purchase\s+orders?|letters?\s+of\s+(award|intent))"
    r"|letter\s+of\s+(award|acceptance|intent)\b|\bLoA\b|\bLoI\b|lowest\s+bidder|\bL-?1\b\s*(bidder)?|work\s+order",
    re.I,
)


def is_order(f, cfg):
    blob = " ".join([f["subject"], f["text"], f["summary"][:600]]).lower()
    if any(w in blob for w in cfg.get("exclude_words", [])):
        # Tax/court "orders" are not business orders. Keep it only if the
        # exchange itself tagged it as an order win.
        if not ORDER_SUBJECT.search(f["subject"]):
            return False
        if re.search(r"\b(gst|income tax|tribunal|nclt|court)\b", f["subject"], re.I):
            return False
    if ORDER_SUBJECT.search(f["subject"]):
        return True
    if (not f["subject"] or GENERIC_SUBJECT.search(f["subject"])) and ORDER_TEXT.search(f["text"] + " " + f["summary"][:600]):
        return True
    return False


AMOUNT = re.compile(
    r"(?P<cur>₹|rs\.?|inr|usd|us\$|\$|eur|€)?\s*"
    r"(?P<num>\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?P<unit>crores?|cr\b\.?|lakhs?|lacs?|million|mn\b|billion|bn\b)?",
    re.I,
)
CONTEXT = re.compile(r"order|contract|worth|value|valued|size|consideration|aggregat|amount", re.I)
PERIOD = re.compile(
    r"(\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"fifteen|eighteen|twenty[- ]four|thirty[- ]six)\s*\(?\d*\)?\s*(months?|years?|days?)",
    re.I,
)


def to_crore(num, cur, unit, usd_inr):
    """Convert an amount to ₹ crore. Returns None for currencies we don't convert."""
    cur = (cur or "").lower().strip(".")
    unit = (unit or "").lower().rstrip(".")
    if cur in ("eur", "€"):
        return None
    usd = cur in ("usd", "us$", "$")
    if usd:
        mult = {"million": 1e6, "mn": 1e6, "billion": 1e9, "bn": 1e9, "crore": 1e7, "crores": 1e7, "cr": 1e7,
                "lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5}.get(unit, 1)
        return num * mult * usd_inr / 1e7
    if unit in ("crore", "crores", "cr"):
        return num
    if unit in ("lakh", "lakhs", "lac", "lacs"):
        return num / 100
    if unit in ("million", "mn"):
        return num / 10
    if unit in ("billion", "bn"):
        return num * 100
    return num / 1e7  # plain rupees, e.g. "Rs. 8,90,603"


NOT_ORDER = re.compile(
    r"net\s*worth|turnover|revenue|capital|market\s*cap|profit|order\s*book|total\s*orders|"
    r"penalty|demand|interest|guarantee|loan|facility|price|nav",
    re.I,
)


def extract_order_value(text, usd_inr):
    """Best guess of the order size in ₹ crore, plus the text it came from.
    Takes the FIRST amount that sits right after order words (filings state the order
    value first), skipping amounts that describe net worth, order book, loans, etc."""
    first_ctx, best_any = None, None
    for m in AMOUNT.finditer(text):
        cur, unit = m.group("cur"), m.group("unit")
        if not cur and not unit:
            continue  # a bare number like "3" or "2026" is not money
        try:
            num = float(m.group("num").replace(",", ""))
        except ValueError:
            continue
        if not unit and num < 1000:
            continue  # "Rs. 5" with no unit is not an order value
        cr = to_crore(num, cur, unit, usd_inr)
        if cr is None or cr <= 0:
            continue
        raw = m.group(0).strip()
        near = text[max(0, m.start() - 60): m.start()]
        cand = (cr, raw)
        if NOT_ORDER.search(text[max(0, m.start() - 35): m.start()]):
            continue
        if first_ctx is None and CONTEXT.search(near):
            first_ctx = cand
        if best_any is None or cr > best_any[0]:
            best_any = cand
    return first_ctx or best_any or (None, "")


def extract_period(text):
    for m in PERIOD.finditer(text):
        near = text[max(0, m.start() - 80): m.end() + 20].lower()
        if re.search(r"execut|period|complet|within|tenure|duration|delivery|timeline", near):
            return f"{m.group(1)} {m.group(2).lower()}"
    return ""


# ───────────────────────────── market cap ─────────────────────────────

def load_mcap(nse):
    """Symbol → market cap (₹ crore) from NSE's daily MCAP file (refreshed once a day)."""
    today = now_ist().date().isoformat()
    cached = {}
    if MCAP_FILE.exists():
        cached = json.loads(MCAP_FILE.read_text(encoding="utf-8"))
        if cached.get("checked") == today and cached.get("by_symbol"):
            return cached
    day = now_ist().date()
    for back in range(0, 8):
        d = day - dt.timedelta(days=back)
        if d.weekday() >= 5:
            continue
        for tmpl in MCAP_URLS:
            url = tmpl.format(ddmmyy=d.strftime("%d%m%y"))
            try:
                blob = nse.get_bytes(url)
                parsed = parse_mcap_zip(blob)
                if parsed:
                    log(f"  Market caps: {len(parsed['by_symbol'])} companies from {url}")
                    parsed.update({"checked": today, "as_of": d.isoformat(), "source": url})
                    DATA.mkdir(exist_ok=True)
                    MCAP_FILE.write_text(json.dumps(parsed, separators=(",", ":")), encoding="utf-8")
                    return parsed
            except Exception as exc:
                log(f"  Market cap file {url}: {exc}")
    log("  Market caps: could not download a fresh file; using the last saved one (if any).")
    return cached or {"by_symbol": {}, "by_name": {}, "as_of": ""}


def _norm_name(name):
    name = name.lower().replace("&", "and")
    name = re.sub(r"\b(limited|ltd|the|india|private|pvt)\b", " ", name)
    return re.sub(r"[^a-z0-9]", "", name)


def parse_mcap_zip(blob):
    zf = zipfile.ZipFile(io.BytesIO(blob))
    names = [n for n in zf.namelist() if n.lower().startswith("mcap") and n.lower().endswith(".csv")]
    if not names:
        return None
    text = zf.read(names[0]).decode("utf-8", errors="ignore")
    reader = csv.reader(io.StringIO(text))
    header = [h.strip().lower() for h in next(reader)]

    def col(*keys):
        for i, h in enumerate(header):
            if all(k in h for k in keys):
                return i
        return None

    i_sym, i_name, i_cap = col("symbol"), col("security", "name"), col("market", "cap")
    if i_sym is None or i_cap is None:
        return None
    by_symbol, by_name = {}, {}
    for row in reader:
        try:
            sym = row[i_sym].strip()
            cap_cr = float(row[i_cap].replace(",", "").strip()) / 1e7
        except (ValueError, IndexError):
            continue
        if not sym or cap_cr <= 0:
            continue
        cap_cr = round(cap_cr, 2)
        by_symbol[sym] = max(cap_cr, by_symbol.get(sym, 0))
        if i_name is not None:
            by_name[_norm_name(row[i_name])] = sym
    return {"by_symbol": by_symbol, "by_name": by_name}


def find_mcap(f, mcap):
    sym = f["symbol"]
    if not sym and f["company"]:
        sym = mcap.get("by_name", {}).get(_norm_name(f["company"]), "")
        f["symbol"] = sym
    return mcap.get("by_symbol", {}).get(sym)


# ───────────────────────────── Telegram ─────────────────────────────

def send_telegram(text, dry_run=False):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if dry_run or not token or not chat:
        log("\n----- TELEGRAM (not sent: dry run or no secrets) -----\n" + text + "\n" + "-" * 54)
        return False
    for i in range(0, len(text), 3900):
        r = http.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat, "text": text[i:i + 3900], "disable_web_page_preview": "true"},
            timeout=30,
        )
        if r.status_code != 200:
            log(f"  Telegram error: HTTP {r.status_code} {r.text[:200]}")
            return False
    log("  ✓ sent to Telegram")
    return True


def market_session(t):
    if t is None:
        return "unknown"
    if t.weekday() < 5 and dt.time(9, 15) <= t.time() <= dt.time(15, 30):
        return "live"
    return "after-hours"


def fmt_cr(x):
    if x in (None, ""):
        return "?"
    x = float(x)
    return f"₹{x:,.0f} cr" if x >= 100 else f"₹{x:,.2f} cr"


def alert_text(o, cfg):
    head = "🔴 LIVE – BIG ORDER (market open)" if o["session"] == "live" else "🟡 AFTER-HOURS – BIG ORDER"
    lines = [
        head,
        f"{o['company']} ({o['symbol'] or 'symbol ?'}) · NSE {'SME' if o['board'] == 'sme' else 'main board'}",
        "",
        f"Order: {fmt_cr(o['order_cr'])}  [as written: {o['order_raw']}]",
        f"Market cap: {fmt_cr(o['mcap_cr'])}  →  order = {float(o['pct_of_mcap']):.0f}% of market cap",
    ]
    if o["period"]:
        lines.append(f"Execution period: {o['period']}")
    if "$" in o["order_raw"] or "usd" in o["order_raw"].lower():
        lines.append(f"(Dollar amount converted at an assumed ₹{cfg.get('usd_inr')}/$)")
    lines += [f"Filed: {o['filed_at_ist']} IST", ""]
    if o["summary"]:
        lines.append(o["summary"][:700])
        lines.append("")
    lines.append(f"📄 {o['link']}")
    lines.append("\nCheck the filing yourself before acting. Not investment advice.")
    return "\n".join(lines)


def digest_text(rows, cfg, title):
    if not rows:
        return f"{title}\n\nNo order filings found on NSE in this period. The bot is running fine. ✅"
    rows = sorted(rows, key=lambda r: float(r["pct_of_mcap"] or -1), reverse=True)
    hot = [r for r in rows if r["hot"] == "yes"]
    lines = [title, f"{len(rows)} order filings · {len(hot)} matched your rule "
                    f"(mcap ≤ ₹{cfg['small_cap_max_cr']:,} cr and order ≥ {cfg['min_order_pct_of_mcap']}% of mcap)", ""]
    for r in rows[:20]:
        pct = f"{float(r['pct_of_mcap']):.0f}%" if r["pct_of_mcap"] else "?%"
        mark = "🔥" if r["hot"] == "yes" else "•"
        lines.append(f"{mark} {r['company']} ({r['symbol'] or '?'}) – order {fmt_cr(r['order_cr'])}, "
                     f"mcap {fmt_cr(r['mcap_cr'])}, {pct} · {r['filed_at_ist'][11:16]}")
    if len(rows) > 20:
        lines.append(f"…and {len(rows) - 20} more (see data/orders.csv in the repo)")
    lines.append("\n? = the bot couldn't read that number; open the filing to check.")
    return "\n".join(lines)


# ───────────────────────────── main ─────────────────────────────

def run(test=False, dry_run=False):
    cfg = load_config()
    state = load_state()
    nse = NSE()
    t0 = now_ist()
    log(f"Run at {t0:%Y-%m-%d %H:%M} IST")

    first_run = not state.get("started")
    if first_run:
        state["started"] = t0.isoformat()

    try:
        days_back = 3 if (first_run or test) else 1
        filings, source = fetch_filings(nse, cfg, days_back)
        if state.get("fail_warned"):
            send_telegram("✅ Stock Order Bot: NSE data is reachable again.", dry_run)
        state["fail_count"], state["fail_warned"] = 0, False
    except Exception as exc:
        state["fail_count"] = state.get("fail_count", 0) + 1
        log(f"Could not get filings ({state['fail_count']} runs in a row): {exc}")
        if state["fail_count"] >= 6 and not state.get("fail_warned"):
            send_telegram("⚠️ Stock Order Bot: NSE has not answered for the last 6 checks. "
                          f"Alerts may be missed until it recovers.\nLast error: {exc}", dry_run)
            state["fail_warned"] = True
        save_state(state)
        return 1

    log(f"Source: {source}; {len(filings)} filings")
    mcap = load_mcap(nse)
    usd_inr = float(cfg.get("usd_inr", 88))

    new_orders = []
    for f in filings:
        if f["id"] in state["seen"]:
            continue
        if not is_order(f, cfg):
            continue
        state["seen"][f["id"]] = t0.isoformat()
        body = " ".join([f["summary"], f["text"]])
        order_cr, raw = extract_order_value(body, usd_inr)
        cap = find_mcap(f, mcap)
        pct = (order_cr / cap * 100) if (order_cr and cap) else None
        hot = bool(pct is not None and cap <= cfg["small_cap_max_cr"] and pct >= cfg["min_order_pct_of_mcap"])
        filed = f["filed_at"] or t0
        new_orders.append({
            "id": f["id"], "filed_at_ist": filed.strftime("%Y-%m-%d %H:%M"), "board": f["board"],
            "symbol": f["symbol"], "company": f["company"], "subject": f["subject"],
            "order_cr": round(order_cr, 2) if order_cr else "", "order_raw": raw,
            "mcap_cr": cap if cap else "", "pct_of_mcap": round(pct, 1) if pct is not None else "",
            "period": extract_period(body), "hot": "yes" if hot else "no",
            "session": market_session(f["filed_at"]), "link": f["link"],
            "summary": (f["summary"] or f["text"])[:900],
        })
    log(f"New order filings: {len(new_orders)} ({sum(o['hot'] == 'yes' for o in new_orders)} match the rule)")
    append_orders(new_orders)

    if first_run or test:
        send_telegram(
            "✅ Stock Order Bot is live.\n\n"
            f"Rule: market cap ≤ ₹{cfg['small_cap_max_cr']:,} cr and order ≥ {cfg['min_order_pct_of_mcap']}% of market cap.\n"
            "• 🔴 / 🟡 alerts come as soon as a matching filing is seen\n"
            f"• A summary of all order filings comes every evening around {cfg['digest_hour_ist']}:00\n\n"
            f"Data: {source}. Market caps as of {mcap.get('as_of') or 'unknown'}.\n"
            "Not investment advice.", dry_run)
        since = (t0 - dt.timedelta(days=days_back)).date().isoformat()
        send_telegram(digest_text(read_orders(since), cfg, f"📋 Order filings – last {days_back + 1} days (test)"), dry_run)
    else:
        for o in new_orders:
            if o["hot"] == "yes":
                send_telegram(alert_text(o, cfg), dry_run)

    today = t0.date().isoformat()
    if t0.hour >= int(cfg.get("digest_hour_ist", 21)) and state.get("digest_sent") != today:
        rows = read_orders(today)
        send_telegram(digest_text(rows, cfg, f"📋 Today's order filings – {t0:%d %b %Y}"), dry_run)
        state["digest_sent"] = today

    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(run(test="--test" in sys.argv, dry_run="--dry-run" in sys.argv))
