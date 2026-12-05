#!/usr/bin/env python3
"""
Pokemon Stock Watcher
=====================
Checks Montreal-area and Canadian card shops (Shopify stores) for sealed
Pokemon products and alerts you when something NEW is listed or comes BACK
IN STOCK. Single cards are ignored.

How to run it
-------------
  python watcher.py              check once (this is what GitHub Actions runs)
  python watcher.py --loop 120   keep checking every 120 seconds (on your own computer)
  python watcher.py --loop 120 --open
                                 same, and when something new or restocked shows up,
                                 open its page in your browser and play a sound
  python watcher.py --dry-run    show what matches right now; sends and saves nothing
  python watcher.py --test       send a test alert to every channel you set up

Where alerts go (set any of these as environment variables or GitHub secrets)
-----------------------------------------------------------------------------
  DISCORD_WEBHOOK_URL            a Discord channel webhook
  RESEND_API_KEY + ALERT_EMAIL   email through resend.com (ALERT_EMAIL must be
                                 the address you signed up to Resend with)
  NTFY_TOPIC                     push notifications through ntfy.sh (no account;
                                 open ntfy.sh/app in a browser and subscribe)

Edit config.json to change the keywords and shops. No extra packages needed.
"""
import argparse
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")

USER_AGENT = "Mozilla/5.0 (compatible; PokeStockWatcher/1.0; personal restock alerts)"
REQUEST_DELAY = 0.6      # seconds between product-list requests to the same shop (be polite)
SEARCH_DELAY = 2.5       # seconds between searches; shops rate-limit their search faster
PAGE_SIZE = 250          # Shopify's maximum per page
MAX_PAGES = 4            # pages per collection
FAIL_WARN_AFTER = 24     # failed checks in a row before warning you (~2 h at 5 min)

# A product must contain one of these to count as sealed product (or a prerelease ticket).
SEALED_WORDS = [
    "booster", "boosters", "elite trainer", "etb", "bundle", "tin", "tins", "mini tin",
    "collection", "box", "boxes", "blister", "pack", "packs", "deck", "decks",
    "display", "case", "premium", "upc", "spc", "sleeved", "build and battle",
    "prerelease", "pre release", "binder collection", "poster collection",
    # French
    "coffret", "boite", "paquet", "presentoir", "avant premiere",
]

# Anything matching these is skipped (singles, graded cards, accessories, breaks...).
EXCLUDE_PATTERNS = [re.compile(p) for p in [
    r" singles ", r" single (?!booster|pack|blister)", r" (graded|psa|bgs|cgc|slab) ",
    r" (sleeves|playmat|toploaders?|portfolio|pocket|pockets) ",
    r" deck box ", r" code cards? ", r" (break|breaks|slot|slots|spot|spots) ", r" (empty|opened|proxy) ",
    r" carte a l unite ", r" cartes? individuelles? ",
]]
CARD_NUMBER = re.compile(r"\b\d{1,3}\s*/\s*\d{2,3}\b")   # e.g. 025/165 -> a single card
EVENT_WORDS = ["ticket", "tickets", "event", "events", "prerelease", "pre release", "avant premiere", "tournament"]


# ---------------------------------------------------------------- text helpers
def norm(text):
    """Lowercase, strip accents and punctuation, pad with spaces for whole-word matching."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return " " + text + " "


def has_phrase(normalized_text, phrase):
    return norm(phrase) in normalized_text


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- config & state
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------- fetching
class RateLimited(Exception):
    pass


def http_get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    last_error = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = resp.read().decode("utf-8", "replace")
            try:
                return json.loads(body)
            except ValueError:
                raise ValueError("shop returned a web page instead of data (maybe a bot check)")
        except urllib.error.HTTPError as e:
            last_error = e
            if e.code == 429:
                # The shop asked us to slow down; wait as long as it asks (max 30 s), retry once.
                try:
                    wait = min(30, max(5, int(e.headers.get("Retry-After", "15"))))
                except (TypeError, ValueError):
                    wait = 15
                if attempt == 0:
                    time.sleep(wait)
                    continue
                raise RateLimited(f"shop is rate-limiting searches (HTTP 429)")
            if e.code in (500, 502, 503, 504) and attempt == 0:
                time.sleep(3)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_error = e
            if attempt == 0:
                time.sleep(2)
                continue
            raise
    raise last_error


def _price(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def from_products_json(p, base):
    variants = p.get("variants") or []
    prices = [x for x in (_price(v.get("price")) for v in variants) if x is not None]
    tags = p.get("tags") or []
    return {
        "id": str(p.get("id")),
        "title": p.get("title") or "",
        "handle": p.get("handle") or "",
        "vendor": p.get("vendor") or "",
        "type": p.get("product_type") or "",
        "tags": tags if isinstance(tags, list) else str(tags).split(","),
        "available": any(bool(v.get("available")) for v in variants),
        "price": min(prices) if prices else None,
        "url": f"{base}/products/{p.get('handle')}",
    }


def from_suggest_json(p, base):
    tags = p.get("tags") or []
    return {
        "id": str(p.get("id")),
        "title": p.get("title") or "",
        "handle": p.get("handle") or "",
        "vendor": p.get("vendor") or "",
        "type": p.get("type") or "",
        "tags": tags if isinstance(tags, list) else str(tags).split(","),
        "available": bool(p.get("available")),
        "price": _price(p.get("price")),
        "url": f"{base}/products/{p.get('handle')}",
    }


def fetch_store(store, keywords):
    """Return (products_by_id, errors, successful_requests) for one shop."""
    base = store["url"].rstrip("/")
    products, errors, ok = {}, [], 0

    def add(item):
        if not item["id"] or item["id"] == "None":
            return
        old = products.get(item["id"])
        if old:
            old["available"] = old["available"] or item["available"]
        else:
            products[item["id"]] = item

    def shop_is_down():
        # Three failures and nothing worked: stop hammering this shop until next check.
        return ok == 0 and len(errors) >= 3

    for handle in store.get("collections", []):
        if shop_is_down():
            break
        for page in range(1, MAX_PAGES + 1):
            url = f"{base}/collections/{urllib.parse.quote(handle)}/products.json?limit={PAGE_SIZE}&page={page}"
            try:
                data = http_get_json(url)
                ok += 1
            except Exception as e:
                errors.append(f"collection '{handle}': {e}")
                break
            items = data.get("products") or []
            for p in items:
                add(from_products_json(p, base))
            time.sleep(REQUEST_DELAY)
            if len(items) < PAGE_SIZE:
                break

    if store.get("search", True) and keywords:
        # Start at a different keyword each minute so that, if a shop cuts us off,
        # it's never the same keywords that get skipped.
        start = int(time.time() // 60) % len(keywords)
        for kw in keywords[start:] + keywords[:start]:
            if shop_is_down():
                errors.append("shop looks offline; skipped the rest of this check")
                break
            query = urllib.parse.urlencode({
                "q": kw,
                "resources[type]": "product",
                "resources[limit]": "10",
                "resources[options][unavailable_products]": "show",
            })
            try:
                data = http_get_json(f"{base}/search/suggest.json?{query}")
                ok += 1
            except RateLimited as e:
                errors.append(f"search '{kw}': {e}; skipped remaining searches until next check")
                break
            except Exception as e:
                errors.append(f"search '{kw}': {e}")
                continue
            items = (((data.get("resources") or {}).get("results") or {}).get("products")) or []
            for p in items:
                add(from_suggest_json(p, base))
            time.sleep(SEARCH_DELAY)

    return products, errors, ok


# ---------------------------------------------------------------- matching
def matches(product, cfg, store):
    """Return the keyword this product matched, or None if it shouldn't trigger alerts."""
    title = product["title"]
    t_title = norm(title)
    t_main = norm(f"{title} {product['type']}")
    t_all = norm(" ".join([title, product["type"], product["vendor"], " ".join(product["tags"]), product["handle"]]))

    # Keywords are matched on the product name only (some shops reuse old web addresses).
    keyword = next((k for k in cfg["keywords"] if has_phrase(t_title, k)), None)
    if not keyword:
        return None
    if " pokemon " not in t_all:
        return None
    if CARD_NUMBER.search(title):
        return None
    if any(p.search(t_main) for p in EXCLUDE_PATTERNS):
        return None
    if any(has_phrase(t_main, w) for w in cfg.get("exclude_words", [])):
        return None
    if not any(has_phrase(t_main, w) for w in SEALED_WORDS):
        return None

    is_event = any(has_phrase(t_main, w) for w in EVENT_WORDS) and not any(
        has_phrase(t_main, w) for w in ("booster", "box", "bundle", "tin", "collection", "kit", "coffret"))
    if is_event:
        if store.get("skip_events"):
            return None
        city = store.get("events_must_mention")
        if city and not has_phrase(t_all, city):
            return None
    return keyword


# ---------------------------------------------------------------- alerts
def money(p):
    return f"${p:,.2f}" if p is not None else ""


_NOISE = re.compile(
    r"\(.*?\)|\[.*?\]|\bmax(imum)?\b.*$|\blimit\b.*$|\bpre-?orders?\b|\bprecommandes?\b|"
    r"\bpok[eé]mon\s*(tcg|jcc)?\b|\btcg\b|[:|–—-]", re.I)


def resale_query(title):
    """Turn a shop's product name into a clean search for resale prices."""
    q = _NOISE.sub(" ", title)
    q = re.sub(r"\s+", " ", q).strip()
    return f"pokemon {q}"


def resale_links(title):
    q = urllib.parse.quote_plus(resale_query(title))
    return {
        "eBay sold": f"https://www.ebay.ca/sch/i.html?_nkw={q}&LH_Sold=1&LH_Complete=1&_sop=13",
        "PriceCharting": f"https://www.pricecharting.com/search-products?q={q}&type=prices",
    }


_LIMIT = re.compile(r"\b(?:max(?:imum)?|limit(?:e)?)\.?\s*(?:of\s*)?(\d{1,2})\b(?:\s*(?:per|par|/)\s*(\w+))?", re.I)


def buy_limit(title):
    m = _LIMIT.search(title)
    if not m:
        return None
    return f"Limit {m.group(1)} per {m.group(2).lower() if m.group(2) else 'customer'}"


def is_preorder(title):
    return bool(re.search(r"pre-?order|pr[eé]-?commande|precommande", title, re.I))


def make_alert(kind, store, p):
    label = {"NEW": "New listing", "RESTOCK": "Back in stock"}.get(kind, kind)
    if kind == "NEW" and is_preorder(p["title"]):
        label = "Pre-order open"
    return {"kind": kind, "label": label, "store": store["name"], "title": p["title"], "url": p["url"],
            "price": p["price"], "limit": buy_limit(p["title"]), "resale": resale_links(p["title"])}


def details_line(a):
    bits = [money(a.get("price"))] if a.get("price") else []
    if a.get("limit"):
        bits.append(a["limit"])
    return " · ".join(bits)


def send_discord(webhook, alerts, heading):
    colours = {"NEW": 0x2ECC71, "RESTOCK": 0xF1C40F, "INFO": 0x3498DB}
    for i in range(0, len(alerts), 10):
        chunk = alerts[i:i + 10]
        embeds = []
        for a in chunk:
            desc = f"**{a['label']}** at {a['store']}"
            if details_line(a):
                desc += f"\n{details_line(a)}"
            if a.get("resale"):
                desc += "\nResale check: " + " · ".join(f"[{k}]({v})" for k, v in a["resale"].items())
            embeds.append({"title": a["title"][:250], "url": a["url"], "description": desc[:4000],
                           "color": colours.get(a["kind"], 0x95A5A6)})
        payload = {"username": "Pokémon Stock Watcher", "content": heading if i == 0 else None, "embeds": embeds}
        _post_json(webhook, payload)


def send_email(api_key, to, alerts, heading):
    first = alerts[0]
    subject = f"{first['label']}: {first['title']} @ {first['store'].split(' (')[0]}"
    if len(alerts) > 1:
        subject += f" (+{len(alerts) - 1} more)"
    def row(a):
        links = ""
        if a.get("resale"):
            links = "<br><span style='font-size:13px'>Resale check: " + " · ".join(
                f"<a href='{html.escape(v)}'>{html.escape(k)}</a>" for k, v in a["resale"].items()) + "</span>"
        extra = f" · {html.escape(details_line(a))}" if details_line(a) else ""
        return (f"<li style='margin-bottom:12px'><b>{html.escape(a['label'])}</b> — "
                f"<a href='{html.escape(a['url'])}'>{html.escape(a['title'])}</a><br>"
                f"<span style='color:#555'>{html.escape(a['store'])}{extra}</span>{links}</li>")
    rows = "".join(row(a) for a in alerts)
    body = (f"<div style='font-family:Arial,sans-serif;font-size:15px'><p>{html.escape(heading)}</p>"
            f"<ul style='padding-left:18px'>{rows}</ul>"
            f"<p style='color:#888;font-size:12px'>Sent by your Pokémon Stock Watcher.</p></div>")
    _post_json("https://api.resend.com/emails", {
        "from": "Pokemon Stock Watcher <onboarding@resend.dev>",
        "to": [to],
        "subject": subject[:200],
        "html": body,
    }, headers={"Authorization": f"Bearer {api_key}"})


def send_ntfy(topic, alerts, heading):
    for a in alerts[:5]:
        msg = f"{a['label']} at {a['store']} {details_line(a)}".strip()
        headers = {"Title": a["title"][:200].encode("ascii", "ignore").decode() or "Pokemon alert",
                   "Click": a["url"], "Tags": "rotating_light", "User-Agent": USER_AGENT}
        if a.get("resale"):
            headers["Actions"] = "; ".join(f"view, {k}, {v}" for k, v in a["resale"].items())
        req = urllib.request.Request(
            f"https://ntfy.sh/{urllib.parse.quote(topic)}", data=msg.encode("utf-8"), method="POST",
            headers=headers)
        urllib.request.urlopen(req, timeout=20).close()
    if len(alerts) > 5:
        req = urllib.request.Request(
            f"https://ntfy.sh/{urllib.parse.quote(topic)}", method="POST",
            data=f"{len(alerts) - 5} more alerts - check Discord or email".encode(),
            headers={"Title": "More Pokemon alerts", "User-Agent": USER_AGENT})
        urllib.request.urlopen(req, timeout=20).close()


def _post_json(url, payload, headers=None):
    data = json.dumps(payload).encode("utf-8")
    h = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def notify(alerts, heading):
    """Send alerts to every configured channel. Returns number of channels that worked."""
    if not alerts:
        return 0
    sent, channels = 0, 0
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    email = os.environ.get("ALERT_EMAIL", "").strip()
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    for name, enabled, fn in [
        ("Discord", bool(webhook), lambda: send_discord(webhook, alerts, heading)),
        ("email", bool(resend_key and email), lambda: send_email(resend_key, email, alerts, heading)),
        ("ntfy", bool(topic), lambda: send_ntfy(topic, alerts, heading)),
    ]:
        if not enabled:
            continue
        channels += 1
        try:
            fn()
            sent += 1
            log(f"  sent to {name}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            log(f"  !! {name} failed: HTTP {e.code} {detail}")
        except Exception as e:
            log(f"  !! {name} failed: {e}")
    if channels == 0 and not QUIET_NO_CHANNELS:
        log("  (no alert channels set up — set DISCORD_WEBHOOK_URL, RESEND_API_KEY + ALERT_EMAIL, or NTFY_TOPIC)")
    return sent


QUIET_NO_CHANNELS = False   # set when running on your own computer with --open


def open_alerts(alerts, max_tabs, with_resale=False):
    """Open each new/restocked product in the default browser and play a sound.
    with_resale also opens the eBay sold-listings search next to each product."""
    to_open = [a for a in alerts if a["kind"] in ("NEW", "RESTOCK")]
    if not to_open:
        return 0
    opened = 0
    for a in to_open[:max_tabs]:
        urls = [a["url"]]
        if with_resale and a.get("resale"):
            urls.append(a["resale"]["eBay sold"])
        for url in urls:
            try:
                if webbrowser.open_new_tab(url):
                    opened += 1
                    time.sleep(0.4)   # give the browser a moment between tabs
            except Exception as e:
                log(f"  !! couldn't open {url}: {e}")
    if len(to_open) > max_tabs:
        log(f"  opened the first {max_tabs} of {len(to_open)} (change max_tabs in config.json for more)")
    log(f"  opened {opened} tab(s) in your browser")
    try:
        import winsound   # Windows only
        for _ in range(3):
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            time.sleep(0.35)
    except Exception:
        print("\a", end="", flush=True)   # terminal bell elsewhere
    return opened


# ---------------------------------------------------------------- main check
def run_check(cfg, state, dry_run=False):
    stores = cfg["stores"]
    keywords = cfg["keywords"]
    state.setdefault("stores", {})
    alerts, startup = [], []

    with ThreadPoolExecutor(max_workers=min(6, len(stores))) as pool:
        results = list(pool.map(lambda s: (s, fetch_store(s, keywords)), stores))

    for store, (products, errors, ok) in results:
        key = store["url"].rstrip("/")
        st = state["stores"].setdefault(key, {"seen": {}, "fails": 0})
        first_run = not st.get("initialized")
        matched = [(p, kw) for p in products.values() if (kw := matches(p, cfg, store))]
        in_stock = [p for p, _ in matched if p["available"]]
        log(f"{store['name']}: {len(products)} products checked, {len(matched)} match, "
            f"{len(in_stock)} in stock" + (f", {len(errors)} errors" if errors else ""))
        for e in errors[:4]:
            log(f"   error: {e}")

        if dry_run:
            for p, kw in sorted(matched, key=lambda x: (not x[0]["available"], x[0]["title"])):
                flag = "IN STOCK " if p["available"] else "sold out "
                log(f"   {flag} {p['title']}  {money(p['price'])}  [{kw}]")
            continue

        if ok == 0:
            st["fails"] = st.get("fails", 0) + 1
            if st["fails"] == FAIL_WARN_AFTER:
                alerts.append({"kind": "INFO", "label": "Can't reach shop", "store": store["name"],
                               "title": f"{store['name']} has failed {FAIL_WARN_AFTER} checks in a row",
                               "url": key, "price": None})
            continue
        st["fails"] = 0

        seen = st["seen"]
        for p, kw in matched:
            prev = seen.get(p["id"])
            now = 1 if p["available"] else 0
            if not first_run and now == 1 and prev != 1:
                alerts.append(make_alert("NEW" if prev is None else "RESTOCK", store, p))
            seen[p["id"]] = now
        if first_run:
            st["initialized"] = True
            for p in in_stock:
                a = make_alert("INFO", store, p)
                a["label"] = "In stock now"
                startup.append(a)

    if not dry_run:
        if startup:
            log(f"First check for some shops — sending a summary of {len(startup)} items in stock now")
            notify(startup[:30], "✅ Watcher is live. Here's what's in stock right now (you'll only hear about changes from now on):")
        if alerts:
            log(f"{len(alerts)} alert(s)!")
            for a in alerts:
                log(f"   {a['label']}: {a['title']} @ {a['store']} {details_line(a)}")
            notify(alerts, "🔔 Pokémon stock alert!")
        else:
            log("No changes.")
    return alerts


def main():
    ap = argparse.ArgumentParser(description="Pokemon sealed-product stock watcher")
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="keep checking every N seconds (min 60)")
    ap.add_argument("--dry-run", action="store_true", help="show matches only; no alerts, nothing saved")
    ap.add_argument("--test", action="store_true", help="send a test alert to your channels")
    ap.add_argument("--open", action="store_true",
                    help="open new/restocked products in your browser and play a sound (use on your own computer)")
    args = ap.parse_args()

    cfg = load_json(CONFIG_PATH, None)
    if not cfg:
        sys.exit(f"Can't find {CONFIG_PATH}")

    global QUIET_NO_CHANNELS
    QUIET_NO_CHANNELS = args.open
    max_tabs = int(cfg.get("max_tabs", 20))

    if args.test:
        ok = notify([{"kind": "INFO", "label": "Test alert", "store": "Pokémon Stock Watcher",
                      "title": "If you can read this, alerts are working!",
                      "url": "https://github.com", "price": None}], "🧪 Test from your Pokémon Stock Watcher")
        sys.exit(0 if ok else 1)

    if args.loop:
        log(f"Watching {len(cfg['stores'])} shops every {max(60, args.loop)} seconds."
            + (" New or restocked products will open in your browser." if args.open else ""))
        log("Leave this window open (you can minimize it). Close it to stop.")

    try:
        while True:
            try:
                state = load_json(STATE_PATH, {"stores": {}})
                before = json.dumps(state, sort_keys=True)
                alerts = run_check(cfg, state, dry_run=args.dry_run)
                if not args.dry_run and json.dumps(state, sort_keys=True) != before:
                    save_json(STATE_PATH, state)
                if args.open and not args.dry_run:
                    open_alerts(alerts, max_tabs, with_resale=bool(cfg.get("open_ebay_sold_tab", True)))
            except Exception as e:
                if not args.loop:
                    raise
                log(f"!! check failed ({e}); trying again next round")
            if not args.loop:
                break
            time.sleep(max(60, args.loop))
    except KeyboardInterrupt:
        log("Stopped.")


if __name__ == "__main__":
    main()
