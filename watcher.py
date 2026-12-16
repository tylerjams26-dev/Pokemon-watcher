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
  python watcher.py --preview    email a sample alert (with the price check) using what's in stock now

Where alerts go (set any of these as environment variables or GitHub secrets)
-----------------------------------------------------------------------------
  DISCORD_WEBHOOK_URL            a Discord channel webhook
  RESEND_API_KEY + ALERT_EMAIL   email through resend.com (ALERT_EMAIL must be
                                 the address you signed up to Resend with)
  NTFY_TOPIC                     push notifications through ntfy.sh (no account;
                                 open ntfy.sh/app in a browser and subscribe)

By default you only hear about items that are worth flipping (✅ or 🔥); change alert_only_for
in config.json to hear about more. Every new or restocked item gets a price check: what it usually sells for (TCGplayer's market
price from recent sales, converted to CAD), how the shop's price compares, the profit after tax,
fees and shipping (for one, and for 10), the same item at your other shops, and a verdict on whether
it's worth flipping.

Edit config.json to change the keywords, shops and profit math. No extra packages needed.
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
from datetime import datetime, timedelta, timezone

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
    label = {"NEW": "New listing", "RESTOCK": "Back in stock", "PREVIEW": "In stock now"}.get(kind, kind)
    if kind == "NEW" and is_preorder(p["title"]):
        label = "Pre-order open"
    return {"kind": kind, "label": label, "store": store["name"], "title": p["title"], "url": p["url"],
            "price": p["price"], "limit": buy_limit(p["title"]), "resale": resale_links(p["title"])}


# ---------------------------------------------------------------- price check: is it worth flipping?
# "Average sold" comes from TCGplayer's market price (worked out from recent sales), via tcgcsv.com,
# a free daily copy of TCGplayer's prices. It's in US dollars, so it's converted with the Bank of
# Canada's daily rate. eBay doesn't give out sold prices for free, so the eBay link stays for a hand check.
TCGCSV = "https://tcgcsv.com/tcgplayer/3"          # Pokémon is category 3
FX_URL = "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json?recent=1"
CACHE_SECONDS = 6 * 3600                           # TCGplayer prices only change once a day
ANALYZE_KINDS = ("NEW", "RESTOCK", "PREVIEW")

FLIP_DEFAULTS = {
    "tax_rate_pct": 14.975,        # GST + QST you pay when buying
    "selling_fee_pct": 13.25,      # eBay.ca fee for trading cards
    "selling_fee_fixed": 0.40,     # eBay per-order fee
    "shipping_cost": 5.0,          # what shipping + supplies cost YOU per sale
    "safety_margin_pct": 10,       # assume you sell this much under the average, to stay safe
    "great_min_profit": 25, "great_min_roi_pct": 40,
    "worth_min_profit": 10, "worth_min_roi_pct": 20,
    "usd_to_cad_backup": 1.40,     # used only if the Bank of Canada rate can't be fetched
    "bulk_quantity": 10,           # the "if you sell 10" section in each alert
}
VERDICTS = {
    "great": "🔥 Great flip",
    "worth": "✅ Worth it",
    "thin": "🤔 Thin margin",
    "skip": "❌ Not worth flipping",
    "check": "❓ Check the match",
}
VERDICT_ORDER = ["great", "worth", "thin", "check", "skip"]

# Kind of sealed product, most specific first. Both the shop's name and TCGplayer's name must agree.
KIND_RULES = [(k, re.compile(p)) for k, p in [
    ("pc etb", r" pokemon center (elite trainer|etb) "),
    ("etb", r" (elite trainer|etb|etbs|coffret dresseur d elite) "),
    ("half booster box", r" half booster "),
    ("art bundle", r" art bundle "),
    ("booster bundle", r" (booster bundle|booster bundles|bundle de boosters?|lot de boosters?) "),
    ("build and battle", r" (build and battle|prerelease kit|kit avant premiere) "),
    ("sleeved booster", r" sleeved "),
    ("mini tin display", r" mini tins? display "),
    ("mini tin", r" mini tins? "),
    ("tin", r" tins? "),
    ("upc", r" (ultra premium collection|upc) "),
    ("spc", r" (super premium collection|spc) "),
    ("premium collection", r" premium collection "),
    ("ex box", r" ex (box|boxes|collection box) "),
    ("battle deck", r" battle decks? "),
    ("blister", r" (blister|blisters|checklane) "),
    ("booster box", r" (booster box|booster boxes|booster display|display box|boite de boosters|36 (booster )?packs) "),
    ("collection", r" collection "),
    ("booster pack", r" (booster pack|booster packs|booster|single pack) "),
]]
KIND_WORDS = set("""elite trainer etb etbs box boxes booster boosters bundle bundles tin tins mini display blister
    blisters pack packs pk deck decks battle build premium ultra super upc spc collection case cases sleeved half
    art kit prerelease""".split())
STOP_WORDS = set("""pokemon tcg jcc the of and a an with en eng english anglais version international edition new
    sealed factory preorder pre order orders precommande precommandes limit limite max maximum per par customer
    customers client clients only ex wave""".split())
SERIES_NAMES = {"mega evolution", "scarlet and violet", "sword and shield", "sun and moon", "xy", "black and white"}
SET_ALIASES = {"scarlet and violet 151": ["151"]}
NOT_FALLBACK_GROUPS = re.compile(r"mcdonald|trainer kit|pop series|prize pack|energies|player placement|"
                                 r"countdown|burger king|professor|miscellaneous|world collection", re.I)
FOREIGN = re.compile(r"\b(french|fran[cç]ais|francaise|japanese|japonais|jp|jpn|chinese|chinois|"
                     r"simplified|traditional|korean|cor[eé]en|thai|indonesian|spanish|espa[nñ]ol|german|"
                     r"deutsch|italian|italiano|portuguese)\b|\bcards in french\b|\bvf\b", re.I)

_cache = {}
_match_memo = {}


def cached(key, loader):
    """Keep downloaded price data for a few hours; remember failures for 5 minutes."""
    hit = _cache.get(key)
    if hit:
        age, value = time.time() - hit[0], hit[1]
        if isinstance(value, Exception):
            if age < 300:
                raise value
        elif age < CACHE_SECONDS:
            return value
    try:
        value = loader()
    except Exception as e:
        _cache[key] = (time.time(), e)
        raise
    _cache[key] = (time.time(), value)
    return value


def flip_settings(cfg):
    s = dict(FLIP_DEFAULTS)
    s.update({k: v for k, v in (cfg.get("flip_math") or {}).items() if not k.startswith("_")})
    return s


def usd_to_cad(flip):
    try:
        obs = cached("fx", lambda: http_get_json(FX_URL))["observations"][-1]
        return float(obs["FXUSDCAD"]["v"]), f"Bank of Canada rate for {obs['d']}"
    except Exception as e:
        log(f"   (couldn't get today's exchange rate: {e}; using the backup rate)")
        return float(flip["usd_to_cad_backup"]), "backup rate from config.json"


def product_kind(t):
    """t is norm()'d text. Returns e.g. 'etb', 'booster bundle', 'booster box case', or None."""
    kind = next((k for k, rx in KIND_RULES if rx.search(t)), None)
    if kind and re.search(r" cases? ", t):
        kind += " case"
    return kind


def distinct_tokens(text, drop_names=()):
    """The words that tell versions apart (e.g. 'sylveon', 'day'), minus set names and filler."""
    t = norm(_LIMIT.sub(" ", str(text)))
    t = re.sub(r" (\d+) ?pk ", r" \1 pack ", t)
    for phrase in list(drop_names) + sorted(SERIES_NAMES):
        if phrase:
            t = t.replace(f" {phrase} ", " ")
    return {w for w in t.split() if w not in STOP_WORDS and w not in KIND_WORDS
            and not re.fullmatch(r"(me|sv|swsh|sm)\d*[a-z]?|\d+[a-z]*c|set|of", w)}


def tcg_groups():
    def load():
        out = []
        for g in http_get_json(f"{TCGCSV}/groups").get("results") or []:
            name = g.get("name") or ""
            m = re.match(r"^[A-Za-z]{1,5}\d{0,3}[a-z]?\s*:\s*(.+)$", name)
            set_name = norm(m.group(1) if m else name).strip()
            out.append({"id": g.get("groupId"), "name": name, "set": set_name,
                        "names": [set_name] + SET_ALIASES.get(set_name, []),
                        "published": (g.get("publishedOn") or "")[:10]})
        return out
    return cached("groups", load)


def tcg_items(group):
    """Sealed products in one set, joined with their prices."""
    def load():
        products = http_get_json(f"{TCGCSV}/{group['id']}/products").get("results") or []
        prices = http_get_json(f"{TCGCSV}/{group['id']}/prices").get("results") or []
        price_by_id = {}
        for pr in prices:
            if pr.get("marketPrice") is None and pr.get("lowPrice") is None:
                continue
            old = price_by_id.get(pr.get("productId"))
            if old is None or (old.get("marketPrice") is None and pr.get("marketPrice") is not None):
                price_by_id[pr.get("productId")] = pr
        items = []
        for p in products:
            if {e.get("name") for e in p.get("extendedData") or []} & {"Number", "Rarity"}:
                continue   # a single card
            name = p.get("name") or ""
            kind = product_kind(norm(name))
            pr = price_by_id.get(p.get("productId"))
            if not kind or not pr or " code card " in norm(name):
                continue
            items.append({"id": p.get("productId"), "name": name, "url": p.get("url"), "kind": kind,
                          "tokens": distinct_tokens(name, group["names"]), "all_tokens": distinct_tokens(name),
                          "market": pr.get("marketPrice"), "low": pr.get("lowPrice"), "group": group["name"]})
        return items
    return cached(f"items:{group['id']}", load)


def match_tcg(title):
    """Find this shop product on TCGplayer. Returns (match, reason_if_none)."""
    if title in _match_memo:
        return _match_memo[title]
    result = _match_tcg(title)
    _match_memo[title] = result
    return result


def _match_tcg(title):
    t = norm(title)
    kind = product_kind(t)
    if not kind:
        return None, "couldn't tell what kind of product this is"
    groups = tcg_groups()
    found = []
    for g in groups:
        hit = next((n for n in g["names"] if n and f" {n} " in t), None)
        if hit:
            found.append(((hit in SERIES_NAMES), -len(hit), g))
    if found:
        found.sort(key=lambda x: (x[0], x[1]))
        best = found[0][:2]
        search_groups = [g for s, n, g in found if (s, n) == best]
        mode = "set"
    else:
        # Name doesn't say the set (e.g. "Mega Charizard X ex UPC"): look through recent sets.
        cutoff = (datetime.now(timezone.utc) - timedelta(days=540)).strftime("%Y-%m-%d")
        search_groups = sorted((g for g in groups if g["published"] >= cutoff
                                and not NOT_FALLBACK_GROUPS.search(g["name"])),
                               key=lambda g: g["published"], reverse=True)[:14]
        mode = "search"

    title_tokens = distinct_tokens(title, [n for g in search_groups for n in g["names"]] if mode == "set" else ())
    pc_title, set_of_title = " pokemon center " in t, bool(re.search(r" (set|lot|bundle) of ", t))
    scored = []
    for g in search_groups:
        for it in tcg_items(g):
            if it["kind"] != kind:
                continue
            n = norm(it["name"])
            if (" pokemon center " in n and not pc_title) or (" set of " in n and not set_of_title):
                continue
            words = it["tokens"] if mode == "set" else it["all_tokens"]
            score = len(words & title_tokens) / len(words) if words else (1.0 if mode == "set" else 0.0)
            scored.append((score, it, words))
    if not scored:
        return None, "this product isn't on TCGplayer yet" if mode == "set" else "couldn't find it on TCGplayer"
    best = max(s for s, _, _ in scored)
    if mode == "search" and best < 0.6:
        return None, "couldn't find this exact product on TCGplayer"
    # Shop name fits several versions (e.g. "Tech Sticker Collection" vs [Lucario] / [Exeggutor]): compare them all.
    covering = [it for s, it, w in scored if title_tokens and title_tokens <= w] if best < 1 else []
    if mode == "set" and len(covering) > 1:
        top = covering
    elif best >= 0.5:
        top = [it for s, it, _ in scored if s == best]
    elif not title_tokens and mode == "set":
        top = [it for _, it, _ in scored]       # shop didn't say which version: compare all of them
    else:
        return None, "couldn't tell which version this is on TCGplayer"
    vals = [it["market"] or it["low"] for it in top]
    if len(top) > 1 and max(vals) > 2.5 * min(vals):
        return None, "several versions on TCGplayer with very different prices"
    confidence = "exact" if len(top) == 1 and best == 1 else ("close" if len(top) == 1 else "range")
    return {"items": top, "confidence": confidence, "mode": mode}, None


def is_foreign(title):
    return bool(FOREIGN.search(title))


def short_store(name):
    return name.split(" (")[0]


def same_product_elsewhere(alert, match, catalog):
    """Other watched shops that carry the same TCGplayer product (from this check)."""
    ids = {it["id"] for it in match["items"]}
    sets = {norm(it["group"].split(":", 1)[-1]) for it in match["items"]}
    out, seen = [], set()
    for store_name, p in catalog:
        if p["url"] == alert["url"] or p.get("price") is None or is_foreign(p["title"]):
            continue
        t = norm(p["title"])
        if match["mode"] == "set" and not any(s in t for s in sets):
            continue
        m, _ = match_tcg(p["title"])
        if m and ids & {it["id"] for it in m["items"]} and (store_name, p["url"]) not in seen:
            seen.add((store_name, p["url"]))
            out.append({"store": short_store(store_name), "price": p["price"], "available": p["available"],
                        "url": p["url"]})
    out.sort(key=lambda x: (not x["available"], x["price"]))
    return out[:4]


def pct(x):
    return f"{abs(x) * 100:.0f}%"


def signed(x):
    return ("+" if x >= 0 else "−") + money(abs(x))


def signed_pct(x):
    return ("+" if x >= 0 else "−") + pct(x)


def flip_analysis(alert, cfg, catalog=()):
    flip = flip_settings(cfg)
    title, price = alert["title"], alert.get("price")
    if is_foreign(title):
        return {"status": "skip", "note": "Not the English version, and TCGplayer only tracks English prices. "
                                          "Use the eBay sold link to check."}
    if not price:
        return {"status": "skip", "note": "The shop didn't list a price."}
    try:
        match, why = match_tcg(title)
    except Exception as e:
        return {"status": "error", "note": f"Couldn't load TCGplayer prices right now ({e}). Use the eBay sold link."}
    if not match:
        return {"status": "nomatch", "note": f"No TCGplayer price: {why}. Use the eBay sold link to check."}

    fx, fx_source = usd_to_cad(flip)
    items = match["items"]
    basis = "market" if all(it["market"] is not None for it in items) else "low"
    usd = [it["market"] if it["market"] is not None else it["low"] for it in items]
    lows = [it["low"] for it in items if it["low"] is not None]
    market, market_hi = min(usd) * fx, max(usd) * fx
    cheapest = items[usd.index(min(usd))]

    tax = flip["tax_rate_pct"] / 100
    fee_pct, fee_fixed = flip["selling_fee_pct"] / 100, flip["selling_fee_fixed"]
    ship = flip["shipping_cost"]
    cost = price * (1 + tax)
    resale = market * (1 - flip["safety_margin_pct"] / 100)
    profit = resale - (resale * fee_pct + fee_fixed) - ship - cost
    roi = profit / cost
    local_profit = resale - cost
    breakeven = (cost + ship + fee_fixed) / (1 - fee_pct)
    vs_market = (price - market) / market
    ratio = price / market

    if ratio > 3 or ratio < 0.3:
        key = "check"
    elif profit >= flip["great_min_profit"] and roi * 100 >= flip["great_min_roi_pct"]:
        key = "great"
    elif profit >= flip["worth_min_profit"] and roi * 100 >= flip["worth_min_roi_pct"]:
        key = "worth"
    elif profit > 0 or local_profit >= flip["worth_min_profit"]:
        key = "thin"
    else:
        key = "skip"

    where = "under" if vs_market < 0 else "over"
    position = f"Priced {pct(vs_market)} {where} what it usually sells for" if abs(vs_market) >= 0.02 \
        else "Priced right at what it usually sells for"
    if key == "check" and ratio > 3:
        summary = (f"The shop price is {ratio:.1f}× the TCGplayer price for “{cheapest['name']}”, "
                   "so it's probably a case or multi-pack. Check it by hand.")
    elif key == "check":
        summary = (f"The shop price is way under “{cheapest['name']}” on TCGplayer: either it's a different "
                   "product, or it's a pricing mistake worth a quick look.")
    elif key in ("great", "worth"):
        summary = (f"{position}. You'd pay {money(cost)} with tax and could clear about {money(profit)} "
                   f"({pct(roi)} return) selling on eBay.")
    elif key == "thin" and profit >= 0:
        summary = (f"{position}. After tax and eBay fees there's only about {money(profit)} in it; "
                   f"selling locally for cash it's closer to {money(local_profit)}.")
    elif key == "thin":
        summary = (f"{position}. After tax and eBay fees you'd lose about {money(-profit)} on eBay, but selling "
                   f"locally for cash you could make about {money(local_profit)}.")
    else:
        summary = (f"{position}. You'd pay {money(cost)} with tax, but it resells for about {money(market)}, "
                   f"so you'd lose about {money(-profit)} on eBay. Only buy it if you want it for yourself.")

    notes = []
    if match["confidence"] == "range":
        notes.append("The shop didn't say which version, so this uses the cheapest one on TCGplayer.")
    elif match["confidence"] == "close":
        notes.append("Closest match on TCGplayer; make sure it's the same product.")
    if is_preorder(title):
        notes.append("Pre-order: prices can move a lot before release day.")
    lim = re.match(r"Limit (\d+)", alert.get("limit") or "")
    if lim and int(lim.group(1)) > 1 and key in ("great", "worth"):
        n = int(lim.group(1))
        notes.append(f"Limit {n}: about {money(profit * n)} if you buy the max.")
    if basis == "low":
        notes.append("Not enough recent sales yet, so this uses the cheapest listing instead of the average sale.")

    qty = max(1, int(flip.get("bulk_quantity") or 10))
    shop_limit = int(lim.group(1)) if lim else None
    bulk = {
        "qty": qty, "cash": cost * qty, "profit": profit * qty, "local_profit": local_profit * qty,
        "limit": shop_limit if shop_limit is not None and shop_limit < qty else None,
    }

    elsewhere = same_product_elsewhere(alert, match, catalog)
    in_stock_elsewhere = [e for e in elsewhere if e["available"]]
    if in_stock_elsewhere and in_stock_elsewhere[0]["price"] < price - 0.5:
        e = in_stock_elsewhere[0]
        notes.append(f"Cheaper right now at {e['store']} ({money(e['price'])}).")
    elif in_stock_elsewhere:
        notes.append("Cheapest of your shops that have it in stock.")

    return {
        "status": "ok", "verdict_key": key, "verdict": VERDICTS[key], "summary": summary, "notes": notes,
        "match_name": cheapest["name"] if len(items) == 1 else " / ".join(sorted(it["name"] for it in items)[:3]),
        "match_url": cheapest["url"], "confidence": match["confidence"], "basis": basis,
        "market_usd": min(usd), "market_usd_hi": max(usd), "market": market, "market_hi": market_hi,
        "low_listed": min(lows) * fx if lows else None, "cost": cost, "profit": profit, "roi": roi,
        "local_profit": local_profit, "breakeven": breakeven, "vs_market": vs_market,
        "fx": fx, "fx_source": fx_source, "elsewhere": elsewhere, "flip": flip, "bulk": bulk,
    }


def bulk_line(a):
    """Short 'if you sell 10' line for logs, Discord and ntfy."""
    an = a.get("analysis") or {}
    b = an.get("bulk")
    if an.get("status") != "ok" or not b or an["verdict_key"] == "check":
        return ""
    lo, hi = sorted([b["profit"], b["local_profit"]])
    line = (f"If you sell {b['qty']}: total profit {signed(lo)} to {signed(hi)} "
            f"(eBay {signed(b['profit'])}, locally {signed(b['local_profit'])}; you'd spend {money(b['cash'])})")
    if b["limit"]:
        line += f"; this shop's limit is {b['limit']}"
    return line


def add_price_analysis(alerts, cfg, catalog=()):
    """Attach a price check to each new/restock alert and put the best flips first."""
    if cfg.get("price_check", True) is False:
        return alerts
    _match_memo.clear()   # prices may have been refreshed since the last check
    for a in alerts:
        if a.get("kind") in ANALYZE_KINDS and "analysis" not in a:
            try:
                a["analysis"] = flip_analysis(a, cfg, catalog)
            except Exception as e:
                a["analysis"] = {"status": "error", "note": f"Price check failed ({e}). Use the eBay sold link."}
    alerts.sort(key=alert_rank)
    return alerts


def alert_rank(a):
    an = a.get("analysis") or {}
    if a.get("kind") not in ANALYZE_KINDS:
        return (9, 0)
    if an.get("status") != "ok":
        return (6, 0)
    return (VERDICT_ORDER.index(an["verdict_key"]), -an["profit"])


def verdict_line(a):
    """One line for logs, Discord and ntfy."""
    an = a.get("analysis") or {}
    if an.get("status") != "ok":
        return an.get("note", "")
    market = money(an["market"]) + (f"–{money(an['market_hi'])}" if an["market_hi"] - an["market"] > 0.5 else "")
    if an["verdict_key"] == "check":
        return f"{an['verdict']} (TCGplayer has it at ~{market} CAD)"
    return f"{an['verdict']}: {signed(an['profit'])} ({signed_pct(an['roi'])}) on eBay · sells for ~{market} CAD"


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
            an = a.get("analysis") or {}
            if an.get("status") == "ok":
                desc += f"\n**{verdict_line(a)}**\n{an['summary']}"
                if bulk_line(a):
                    desc += f"\n{bulk_line(a)}"
                if an["elsewhere"]:
                    desc += "\nOther shops: " + " · ".join(
                        f"{e['store']} {money(e['price'])}{'' if e['available'] else ' (sold out)'}"
                        for e in an["elsewhere"])
            elif an.get("note"):
                desc += f"\n_{an['note']}_"
            if a.get("resale"):
                desc += "\nResale check: " + " · ".join(f"[{k}]({v})" for k, v in a["resale"].items())
            embeds.append({"title": a["title"][:250], "url": a["url"], "description": desc[:4000],
                           "color": colours.get(a["kind"], 0x95A5A6)})
        payload = {"username": "Pokémon Stock Watcher", "content": heading if i == 0 else None, "embeds": embeds}
        _post_json(webhook, payload)


VERDICT_COLOURS = {   # text colour, background
    "great": ("#0a5c27", "#dcf3e3"), "worth": ("#0a5c27", "#e9f6ed"), "thin": ("#7a4e00", "#fff3d6"),
    "skip": ("#9b1c1c", "#fde8e8"), "check": ("#444444", "#eeeeee"),
}


def email_subject(alerts):
    first = alerts[0]
    an = first.get("analysis") or {}
    prefix = ""
    if an.get("status") == "ok":
        prefix = an["verdict"].split(" ")[0] + " "
        if an["verdict_key"] in ("great", "worth"):
            prefix += f"+${an['profit']:,.0f} · "
    subject = f"{prefix}{first['label']}: {first['title']} @ {short_store(first['store'])}"
    if len(alerts) > 1:
        subject += f" (+{len(alerts) - 1} more)"
    return subject


def analysis_html(a):
    an = a.get("analysis") or {}
    e = html.escape
    if not an:
        return ""
    if an.get("status") != "ok":
        return (f"<div style='margin-top:8px;padding:8px 12px;border-radius:8px;background:#f3f3f3;"
                f"color:#555;font-size:14px'>{e(an.get('note', ''))}</div>")
    fg, bg = VERDICT_COLOURS[an["verdict_key"]]
    flip = an["flip"]
    rng = an["market_hi"] - an["market"] > 0.5
    sold = money(an["market"]) + (f"–{money(an['market_hi'])}" if rng else "")
    sold_usd = money(an["market_usd"]) + (f"–{money(an['market_usd_hi'])}" if rng else "")
    sold_label = "Avg. recent sale" if an["basis"] == "market" else "Cheapest listing"
    vs_colour = "#0a5c27" if an["vs_market"] < -0.02 else ("#9b1c1c" if an["vs_market"] > 0.02 else "#333")
    vs_text = (f"{pct(an['vs_market'])} under" if an["vs_market"] < -0.02 else
               f"{pct(an['vs_market'])} over" if an["vs_market"] > 0.02 else "about the same")
    profit_colour = "#0a5c27" if an["profit"] >= 0 else "#9b1c1c"
    rows = [
        ("Shop price", f"{money(a['price'])} &rarr; <b>{money(an['cost'])}</b> with tax"),
        (sold_label, f"<b>{sold} CAD</b> <span style='color:#777'>({sold_usd} USD on TCGplayer)</span>"),
        ("Shop vs. market", f"<b style='color:{vs_colour}'>{vs_text}</b>"),
    ]
    if an["low_listed"] is not None and an["basis"] == "market":
        rows.append(("Cheapest listing now", f"{money(an['low_listed'])} CAD"))
    rows += [
        ("Profit on eBay (est.)", f"<b style='color:{profit_colour}'>{signed(an['profit'])}</b> "
                                  f"<span style='color:#777'>({signed_pct(an['roi'])} return)</span>"),
        ("Selling locally (cash)", f"{signed(an['local_profit'])} <span style='color:#777'>(no fees or shipping)</span>"),
        ("Break-even sale price", money(an["breakeven"])),
    ]
    if an["elsewhere"]:
        sold_out = " <span style='color:#999'>(sold out)</span>"
        rows.append(("Your other shops", " · ".join(
            f"<a href='{e(x['url'])}' style='color:#333'>{e(x['store'])}</a> {money(x['price'])}"
            + ("" if x["available"] else sold_out) for x in an["elsewhere"])))
    how_sure = {"exact": "exact match", "close": "closest match", "range": "any version"}[an["confidence"]]
    rows.append(("Matched to", f"<a href='{e(an['match_url'] or '')}' style='color:#333'>{e(an['match_name'])}</a>"
                               f" <span style='color:#777'>({how_sure})</span>"))
    table = "".join(f"<tr><td style='padding:3px 14px 3px 0;color:#555;white-space:nowrap;vertical-align:top'>{k}</td>"
                    f"<td style='padding:3px 0'>{v}</td></tr>" for k, v in rows)
    notes = "".join(f"<li>{e(n)}</li>" for n in an["notes"])
    notes = f"<ul style='margin:8px 0 0;padding-left:18px;color:#444;font-size:13px'>{notes}</ul>" if notes else ""
    if an["verdict_key"] == "check":
        headline = an["verdict"]
    else:
        amount = f"+{money(an['profit'])} profit" if an["profit"] >= 0 else f"{money(-an['profit'])} loss"
        headline = f"{an['verdict']} &nbsp;<span style='font-weight:normal'>{amount}</span>"
    return (f"<div style='margin-top:8px;padding:10px 12px;border-radius:10px;background:{bg}'>"
            f"<div style='font-size:17px;font-weight:bold;color:{fg}'>{headline}</div>"
            f"<div style='margin:4px 0 8px;color:#222'>{e(an['summary'])}</div>"
            f"<table style='font-size:14px;border-collapse:collapse;background:#fff;border-radius:8px;"
            f"padding:6px 10px;display:block'>{table}</table>{bulk_html(an)}{notes}</div>")


def bulk_html(an):
    b = an.get("bulk")
    if not b or an["verdict_key"] == "check":
        return ""
    def coloured(x):
        c = "#0a5c27" if x >= 0 else "#9b1c1c"
        return f"<b style='color:{c}'>{signed(x)}</b>"
    lo, hi = sorted([b["profit"], b["local_profit"]])
    rows = [
        ("Total profit range", f"<span style='font-size:16px'>{coloured(lo)} to {coloured(hi)}</span> "
                               "<span style='color:#777'>(all on eBay → all sold locally)</span>"),
        ("Cash needed", f"<b>{money(b['cash'])}</b> <span style='color:#777'>({b['qty']} × {money(an['cost'])} with tax)</span>"),
        ("Profit on eBay", f"{coloured(b['profit'])} <span style='color:#777'>(after fees and shipping on every sale)</span>"),
        ("Profit selling locally", coloured(b["local_profit"])),
    ]
    table = "".join(f"<tr><td style='padding:3px 14px 3px 0;color:#555;white-space:nowrap;vertical-align:top'>{k}</td>"
                    f"<td style='padding:3px 0'>{v}</td></tr>" for k, v in rows)
    extra = []
    if b["limit"]:
        extra.append(f"This shop only lets you buy {b['limit']}, so the rest would have to come from other shops.")
    extra.append(f"Selling {b['qty']} of the same thing can push the price down, so sell them over time "
                 "rather than all at once.")
    extra_html = "".join(f"<div style='color:#666;font-size:12px;margin-top:4px'>{html.escape(x)}</div>" for x in extra)
    return (f"<div style='margin-top:8px;padding:8px 10px;background:#fff;border-radius:8px;border:1px dashed #bbb'>"
            f"<div style='font-weight:bold;margin-bottom:4px'>If you buy and sell {b['qty']}</div>"
            f"<table style='font-size:14px;border-collapse:collapse'>{table}</table>{extra_html}</div>")


def how_its_worked_out(alerts):
    an = next((a["analysis"] for a in alerts if (a.get("analysis") or {}).get("status") == "ok"), None)
    if not an:
        return ""
    f = an["flip"]
    return ("<p style='color:#777;font-size:12px;line-height:1.5'><b>How the price check works:</b> "
            "“Avg. recent sale” is TCGplayer's market price, worked out from recent US sales and updated daily, "
            f"converted to Canadian dollars at {an['fx']:.4f} ({html.escape(an['fx_source'])}). "
            f"Profit assumes {f['tax_rate_pct']:g}% tax when you buy, eBay fees of {f['selling_fee_pct']:g}% + "
            f"{money(f['selling_fee_fixed'])}, {money(f['shipping_cost'])} for shipping and supplies, and selling "
            f"{f['safety_margin_pct']:g}% under the average to be safe. eBay doesn't share sold prices for free, so "
            "tap “eBay sold” to double-check before buying a lot. You can change these numbers in config.json "
            "under flip_math.</p>")


def send_email(api_key, to, alerts, heading):
    subject = email_subject(alerts)
    def row(a):
        links = ""
        if a.get("resale"):
            links = "<div style='font-size:13px;margin-top:6px'>Check it yourself: " + " · ".join(
                f"<a href='{html.escape(v)}'>{html.escape(k)}</a>" for k, v in a["resale"].items()) + "</div>"
        extra = f" · {html.escape(details_line(a))}" if details_line(a) else ""
        return (f"<li style='margin-bottom:22px'><b>{html.escape(a['label'])}</b> — "
                f"<a href='{html.escape(a['url'])}'>{html.escape(a['title'])}</a><br>"
                f"<span style='color:#555'>{html.escape(a['store'])}{extra}</span>"
                f"{analysis_html(a)}{links}</li>")
    rows = "".join(row(a) for a in alerts)
    sheet_html, attachments = buy_sheet_parts(alerts)
    body = (f"<div style='font-family:Arial,sans-serif;font-size:15px;max-width:640px'><p>{html.escape(heading)}</p>"
            f"<ul style='padding-left:18px'>{rows}</ul>{sheet_html}{how_its_worked_out(alerts)}"
            f"<p style='color:#888;font-size:12px'>Sent by your Pokémon Stock Watcher.</p></div>")
    payload = {
        "from": "Pokemon Stock Watcher <onboarding@resend.dev>",
        "to": [to],
        "subject": subject[:200],
        "html": body,
    }
    if attachments:
        payload["attachments"] = attachments
    _post_json("https://api.resend.com/emails", payload, headers={"Authorization": f"Bearer {api_key}"})


def buy_sheet_parts(alerts):
    """'What to buy right now' table + buy-sheet.csv from buy_sheet.py (skipped if that file isn't here)."""
    try:
        import buy_sheet
        for a in alerts:
            a.setdefault("category", "Pokémon")
        return buy_sheet.email_parts(alerts)
    except Exception as e:
        log(f"  (buy sheet skipped: {e})")
        return "", []


def send_ntfy(topic, alerts, heading):
    for a in alerts[:5]:
        msg = f"{a['label']} at {a['store']} {details_line(a)}".strip()
        if verdict_line(a):
            msg += f"\n{verdict_line(a)}"
        if bulk_line(a):
            msg += f"\n{bulk_line(a)}"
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
    alerts, startup, catalog, dry_in_stock = [], [], [], []

    with ThreadPoolExecutor(max_workers=min(6, len(stores))) as pool:
        results = list(pool.map(lambda s: (s, fetch_store(s, keywords)), stores))

    for store, (products, errors, ok) in results:
        key = store["url"].rstrip("/")
        st = state["stores"].setdefault(key, {"seen": {}, "fails": 0})
        first_run = not st.get("initialized")
        matched = [(p, kw) for p in products.values() if (kw := matches(p, cfg, store))]
        in_stock = [p for p, _ in matched if p["available"]]
        catalog += [(store["name"], p) for p, _ in matched]
        log(f"{store['name']}: {len(products)} products checked, {len(matched)} match, "
            f"{len(in_stock)} in stock" + (f", {len(errors)} errors" if errors else ""))
        for e in errors[:4]:
            log(f"   error: {e}")

        if dry_run:
            for p, kw in sorted(matched, key=lambda x: (not x[0]["available"], x[0]["title"])):
                flag = "IN STOCK " if p["available"] else "sold out "
                log(f"   {flag} {p['title']}  {money(p['price'])}  [{kw}]")
            dry_in_stock += [make_alert("PREVIEW", store, p) for p in in_stock]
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

    if dry_run:
        if dry_in_stock:
            log("Price check for everything in stock:")
            for a in add_price_analysis(dry_in_stock, cfg, catalog):
                log(f"   {a['title'][:70]} @ {short_store(a['store'])} {money(a['price'])}")
                log(f"      {verdict_line(a)}")
                if bulk_line(a):
                    log(f"      {bulk_line(a)}")
        return alerts
    if startup:
        log(f"First check for some shops — sending a summary of {len(startup)} items in stock now")
        notify(startup[:30], "✅ Watcher is live. Here's what's in stock right now (you'll only hear about changes from now on):")
    if alerts:
        log(f"{len(alerts)} alert(s)! Checking prices...")
        add_price_analysis(alerts, cfg, catalog)
        for a in alerts:
            log(f"   {a['label']}: {a['title']} @ {a['store']} {details_line(a)}")
            if verdict_line(a):
                log(f"      {verdict_line(a)}")
            if bulk_line(a):
                log(f"      {bulk_line(a)}")
        keep = worth_sending(alerts, cfg)
        if len(keep) < len(alerts):
            log(f"Not sending {len(alerts) - len(keep)} item(s): their verdict isn't in alert_only_for "
                "(config.json).")
        if keep:
            notify(keep, "🔔 Pokémon stock alert!")
        alerts = keep
    else:
        log("No changes.")
    return alerts


def alert_verdict(a):
    """great / worth / thin / check / skip, or 'no price' when the price check had nothing to go on."""
    an = a.get("analysis") or {}
    return an["verdict_key"] if an.get("status") == "ok" else "no price"


def worth_sending(alerts, cfg):
    """Keep only the alerts whose verdict you asked to hear about (alert_only_for in config.json).
    Warnings about a shop being unreachable always get through."""
    wanted = cfg.get("alert_only_for")
    if not wanted or "all" in wanted or cfg.get("price_check", True) is False:
        return alerts
    return [a for a in alerts if a.get("kind") not in ANALYZE_KINDS or alert_verdict(a) in wanted]


def run_preview(cfg, how_many=6):
    """Email a sample alert built from what's in stock right now, so you can see the price check."""
    stores = cfg["stores"]
    with ThreadPoolExecutor(max_workers=min(6, len(stores))) as pool:
        results = list(pool.map(lambda s: (s, fetch_store(s, cfg["keywords"])), stores))
    catalog, candidates = [], []
    for store, (products, errors, ok) in results:
        for p in products.values():
            if matches(p, cfg, store):
                catalog.append((store["name"], p))
                if p["available"]:
                    candidates.append(make_alert("PREVIEW", store, p))
    log(f"Checking prices for {len(candidates)} items in stock...")
    add_price_analysis(candidates, cfg, catalog)
    priced = [a for a in candidates if a["analysis"].get("status") == "ok"]
    # best few plus the worst couple, so you see both ends
    pick = priced[:how_many - 2] + [a for a in priced[-2:] if a not in priced[:how_many - 2]]
    if not pick:
        pick = candidates[:how_many]
    for a in pick:
        log(f"   {a['title'][:70]} @ {short_store(a['store'])} {money(a['price'])}")
        log(f"      {verdict_line(a)}")
        if bulk_line(a):
            log(f"      {bulk_line(a)}")
    if pick:
        notify(pick, "👀 Preview: this is what your alerts look like now. These are real items in stock right now; "
                     "nothing new came out.")
    return pick


def main():
    ap = argparse.ArgumentParser(description="Pokemon sealed-product stock watcher")
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="keep checking every N seconds (min 60)")
    ap.add_argument("--dry-run", action="store_true", help="show matches only; no alerts, nothing saved")
    ap.add_argument("--test", action="store_true", help="send a test alert to your channels")
    ap.add_argument("--preview", action="store_true",
                    help="send a sample alert with the price check, using what's in stock right now")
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

    if args.preview:
        sys.exit(0 if run_preview(cfg) else 1)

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
