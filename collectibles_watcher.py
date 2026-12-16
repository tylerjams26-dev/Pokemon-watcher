#!/usr/bin/env python3
"""
Collectibles Watcher: One Piece TCG, Pop Mart and retiring LEGO
================================================================
A companion to watcher.py (the Pokémon watcher). Same idea and same alert channels: it checks
Montreal-area and Canadian shops (Shopify stores) and tells you when something NEW is listed or
comes BACK IN STOCK, with a quick "is it worth flipping?" check.

  One Piece TCG   Sealed product only (booster boxes, cases, packs, starter decks, double packs).
                  Price check from TCGplayer's market price (same math as the Pokémon alerts).
                  It also searches the newest sets automatically, so new releases need no setup.
  Pop Mart        Labubu / The Monsters, Skullpanda, Crybaby, Hirono and the other hot lines.
                  Nobody publishes free resale prices for Pop Mart, so alerts link to eBay sold
                  and StockX for a hand check. These are hype items: prices can crash fast.
  Retiring LEGO   The sets listed in collectibles_config.json that LEGO is retiring. Alerts when
                  one is in stock at a discount, drops in price, or costs less than it already
                  sells for, with "sell now" and "hold 2 years" profit estimates.

How to run it
-------------
  python collectibles_watcher.py              check once (this is what GitHub Actions runs)
  python collectibles_watcher.py --loop 120 --open
                                              keep checking on your own computer and open new or
                                              restocked items in your browser with a sound
  python collectibles_watcher.py --dry-run    show what matches right now; sends and saves nothing
  python collectibles_watcher.py --test       send a test alert to every channel you set up
  python collectibles_watcher.py --preview    send a sample alert using what's in stock now
  add --only one_piece (or pop_mart, lego_retiring) to any of these to run just one watch

Alerts go to the same places as the Pokémon watcher (environment variables / GitHub secrets):
  DISCORD_WEBHOOK_URL, RESEND_API_KEY + ALERT_EMAIL, NTFY_TOPIC

Edit collectibles_config.json to change shops, search words, LEGO sets and the profit math.
No extra packages needed.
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
CONFIG_PATH = os.path.join(HERE, "collectibles_config.json")
STATE_PATH = os.path.join(HERE, "collectibles_state.json")

APP_NAME = "Collectibles Watcher"
USER_AGENT = "Mozilla/5.0 (compatible; CollectiblesWatcher/1.0; personal restock alerts)"
REQUEST_DELAY = 0.6      # seconds between product-list requests to the same shop (be polite)
SEARCH_DELAY = 2.5       # seconds between searches; shops rate-limit their search faster
PAGE_SIZE = 250          # Shopify's maximum per page
MAX_PAGES = 4            # pages per collection
FAIL_WARN_AFTER = 24     # failed checks in a row before warning you
STARTUP_SUMMARY_MAX = 15
PRICE_DROP_PCT = 3       # LEGO: alert again when the price falls at least this much below the lowest seen

TCGCSV = "https://tcgcsv.com/tcgplayer"
FX_URL = "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json?recent=1"
CACHE_SECONDS = 6 * 3600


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
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:   # e.g. a Windows window that can't show emoji
        print(line.encode("ascii", "replace").decode(), flush=True)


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


def money(p):
    return f"${p:,.2f}" if p is not None else ""


def pct(x):
    return f"{abs(x) * 100:.0f}%"


def signed(x):
    return ("+" if x >= 0 else "−") + money(abs(x))


def signed_pct(x):
    return ("+" if x >= 0 else "−") + pct(x)


def short_store(name):
    return name.split(" (")[0]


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
                try:
                    wait = min(30, max(5, int(e.headers.get("Retry-After", "15"))))
                except (TypeError, ValueError):
                    wait = 15
                if attempt == 0:
                    time.sleep(wait)
                    continue
                raise RateLimited("shop is rate-limiting searches (HTTP 429)")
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
        x = float(value)
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


def _tags(p):
    tags = p.get("tags") or []
    return tags if isinstance(tags, list) else str(tags).split(",")


def from_products_json(p, base):
    variants = p.get("variants") or []
    pool = [v for v in variants if v.get("available")] or variants
    price, compare = None, None
    for v in pool:
        pr = _price(v.get("price"))
        if pr is not None and (price is None or pr < price):
            price, compare = pr, _price(v.get("compare_at_price"))
    return {
        "id": str(p.get("id")), "title": p.get("title") or "", "handle": p.get("handle") or "",
        "vendor": p.get("vendor") or "", "type": p.get("product_type") or "", "tags": _tags(p),
        "available": any(bool(v.get("available")) for v in variants), "price": price,
        "compare_at": compare if compare and price and compare > price + 0.01 else None,
        "url": f"{base}/products/{p.get('handle')}",
    }


def _money_value(v):
    """Variant prices come as strings ("11.95") from products.json and as cents (1195) from product .js."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return v / 100 if v > 0 else None
    return _price(v)


def fetch_variants(base, handle):
    data = http_get_json(f"{base}/products/{urllib.parse.quote(handle)}.js")
    return [{"id": v.get("id"), "title": v.get("title") or v.get("public_title") or "",
             "price": _money_value(v.get("price")), "compare_at_price": _money_value(v.get("compare_at_price")),
             "available": bool(v.get("available"))} for v in data.get("variants") or []]


def split_by_kind(item, variants):
    """If a listing's options are different products (pack / box / case), make one item per option."""
    kinds = [tcg_kind(norm(v.get("title"))) for v in variants]
    if len(variants) < 2 or len({k for k in kinds if k}) < 2:
        return [item]
    out = []
    for v, k in zip(variants, kinds):
        price = v["price"] if isinstance(v.get("price"), float) else _money_value(v.get("price"))
        if not k or price is None:
            continue
        compare = _money_value(v.get("compare_at_price")) if not isinstance(v.get("compare_at_price"), float) else v["compare_at_price"]
        out.append(dict(item, id=f"{item['id']}-{v.get('id')}", parent_id=item["id"], kind_hint=k,
                        title=f"{item['title']} ({v.get('title')})", price=price, available=bool(v.get("available")),
                        compare_at=compare if compare and compare > price + 0.01 else None,
                        url=f"{item['url']}?variant={v.get('id')}"))
    return out or [item]


def from_suggest_json(p, base):
    price, compare = _price(p.get("price")), _price(p.get("compare_at_price_max"))
    return {
        "id": str(p.get("id")), "title": p.get("title") or "", "handle": p.get("handle") or "",
        "vendor": p.get("vendor") or "", "type": p.get("type") or "", "tags": _tags(p),
        "available": bool(p.get("available")), "price": price,
        "compare_at": compare if compare and price and compare > price + 0.01 else None,
        "url": f"{base}/products/{p.get('handle')}", "price_max": _price(p.get("price_max")),
    }


def fetch_store(store, terms, split=False):
    """Return (products_by_id, errors, successful_requests) for one shop.
    split=True: a listing whose options are different products (pack / box / case) becomes one item per option."""
    base = store["url"].rstrip("/")
    products, errors, ok = {}, [], 0

    def add(item):
        if not item["id"] or item["id"] == "None":
            return
        old = products.get(item["id"])
        if old:
            old["available"] = old["available"] or item["available"]
            if old.get("compare_at") is None:
                old["compare_at"] = item.get("compare_at")
        else:
            products[item["id"]] = item

    def shop_is_down():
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
                item = from_products_json(p, base)
                if split:
                    vs = [{"id": v.get("id"), "title": v.get("title"), "price": _price(v.get("price")),
                           "compare_at_price": _price(v.get("compare_at_price")), "available": bool(v.get("available"))}
                          for v in p.get("variants") or []]
                    for it in split_by_kind(item, vs):
                        add(it)
                else:
                    add(item)
            time.sleep(REQUEST_DELAY)
            if len(items) < PAGE_SIZE:
                break

    if store.get("search", True) and terms:
        start = int(time.time() // 60) % len(terms)
        for term in terms[start:] + terms[:start]:
            if shop_is_down():
                errors.append("shop looks offline; skipped the rest of this check")
                break
            query = urllib.parse.urlencode({
                "q": term, "resources[type]": "product", "resources[limit]": "10",
                "resources[options][unavailable_products]": "show",
            })
            try:
                data = http_get_json(f"{base}/search/suggest.json?{query}")
                ok += 1
            except RateLimited as e:
                errors.append(f"search '{term}': {e}; skipped remaining searches until next check")
                break
            except Exception as e:
                errors.append(f"search '{term}': {e}")
                continue
            for p in (((data.get("resources") or {}).get("results") or {}).get("products")) or []:
                item = from_suggest_json(p, base)
                if split and item["price"] and (item.get("price_max") or 0) > 2.5 * item["price"] \
                        and item["id"] not in products and not any(x.get("parent_id") == item["id"] for x in products.values()):
                    try:   # search results don't list the options, so read them from the product page
                        vs = fetch_variants(base, item["handle"])
                        ok += 1
                        time.sleep(REQUEST_DELAY)
                        for it in split_by_kind(item, vs):
                            add(it)
                        continue
                    except Exception as e:
                        errors.append(f"options for '{item['title'][:40]}': {e}")
                add(item)
            time.sleep(SEARCH_DELAY)
    return products, errors, ok


# ---------------------------------------------------------------- shared price data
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


FLIP_DEFAULTS = {
    "tax_rate_pct": 14.975, "selling_fee_pct": 13.25, "selling_fee_fixed": 0.40, "shipping_cost": 5.0,
    "safety_margin_pct": 10, "great_min_profit": 25, "great_min_roi_pct": 40,
    "worth_min_profit": 10, "worth_min_roi_pct": 20, "usd_to_cad_backup": 1.40, "bulk_quantity": 10,
}


def flip_settings(cfg, watch=None):
    s = dict(FLIP_DEFAULTS)
    s.update({k: v for k, v in (cfg.get("flip_math") or {}).items() if not k.startswith("_")})
    s.update({k: v for k, v in ((watch or {}).get("flip_math") or {}).items() if not k.startswith("_")})
    return s


def usd_to_cad(flip):
    try:
        obs = cached("fx", lambda: http_get_json(FX_URL))["observations"][-1]
        return float(obs["FXUSDCAD"]["v"]), f"Bank of Canada rate for {obs['d']}"
    except Exception as e:
        log(f"   (couldn't get today's exchange rate: {e}; using the backup rate)")
        return float(flip["usd_to_cad_backup"]), "backup rate from the config"


def flip_numbers(price, market, flip):
    """Profit if you buy at `price` (before tax) and sell at `market` (CAD), all in CAD."""
    tax = flip["tax_rate_pct"] / 100
    fee_pct, fee_fixed, ship = flip["selling_fee_pct"] / 100, flip["selling_fee_fixed"], flip["shipping_cost"]
    cost = price * (1 + tax)
    resale = market * (1 - flip["safety_margin_pct"] / 100)
    profit = resale - (resale * fee_pct + fee_fixed) - ship - cost
    return {"cost": cost, "resale": resale, "profit": profit, "roi": profit / cost if cost else 0,
            "local_profit": resale - cost, "breakeven": (cost + ship + fee_fixed) / (1 - fee_pct)}


def grade(n, flip):
    if n["profit"] >= flip["great_min_profit"] and n["roi"] * 100 >= flip["great_min_roi_pct"]:
        return "great"
    if n["profit"] >= flip["worth_min_profit"] and n["roi"] * 100 >= flip["worth_min_roi_pct"]:
        return "worth"
    if n["profit"] > 0 or n["local_profit"] >= flip["worth_min_profit"]:
        return "thin"
    return "skip"


VERDICTS = {
    "great": "🔥 Great flip",
    "worth": "✅ Worth it",
    "hold": "📦 Buy & hold",
    "thin": "🤔 Thin margin",
    "skip": "❌ Not worth flipping",
    "check": "❓ Check the match",
}
VERDICT_ORDER = ["great", "worth", "hold", "thin", "check", "skip"]
VERDICT_COLOURS = {
    "great": ("#0a5c27", "#dcf3e3"), "worth": ("#0a5c27", "#e9f6ed"), "hold": ("#1d4f91", "#e6eefb"),
    "thin": ("#7a4e00", "#fff3d6"), "skip": ("#9b1c1c", "#fde8e8"), "check": ("#444444", "#eeeeee"),
}
FOREIGN = re.compile(r"\b(french|fran[cç]ais|francaise|japanese|japonais|jp|jpn|chinese|chinois|"
                     r"simplified|traditional|korean|cor[eé]en|thai|indonesian|spanish|espa[nñ]ol|german|"
                     r"deutsch|italian|italiano|portuguese)\b|\bvf\b", re.I)
_LIMIT = re.compile(r"\b(?:max(?:imum)?|limit(?:e)?)\.?\s*(?:of\s*)?(\d{1,2})\b(?:\s*(?:per|par|/)\s*(\w+))?", re.I)


def buy_limit(title):
    m = _LIMIT.search(title)
    if not m:
        return None
    return f"Limit {m.group(1)} per {m.group(2).lower() if m.group(2) else 'customer'}"


def is_preorder(title):
    return bool(re.search(r"pre-?order|pr[eé]-?commande|precommande", title, re.I))


# ---------------------------------------------------------------- One Piece (and other TCGs on TCGplayer)
TCG_SEALED = ["booster", "boosters", "box", "boxes", "case", "pack", "packs", "deck", "decks", "display",
              "double pack", "premium", "collection", "tin", "gift", "illustration box", "special set",
              "anniversary set", "coffret", "boite", "paquet"]
TCG_EXCLUDE = [re.compile(p) for p in [
    r" singles? ", r" (graded|psa|bgs|cgc|slab) ", r" lego ", r" (sleeves|playmat|toploaders?|portfolio|binder) ",
    r" (deck box|card case|storage case|deck case|carrying case) ", r" (break|breaks|slot|slots|spot|spots) ",
    r" (empty|opened|proxy|custom) ", r" cartes? (a l unite|individuelles?) ", r" (don|leader) card ",
]]
TCG_CARD_NUMBER = re.compile(r"\b(?:OP|EB|ST|PRB|P)-?\d{1,3}-\d{3}\b", re.I)
CODE_IN_TITLE = re.compile(r" (op|eb|prb|st|sd) ?0*(\d{1,2}) ")
TCG_STOP = set("""one piece card game tcg the of and a an with en eng english anglais version new sealed factory
    preorder pre order orders precommande precommandes limit limite max maximum per par customer customers client
    edition op eb prb st sd dp extra""".split())
TCG_KIND_WORDS = set("""booster boosters box boxes pack packs case cases sleeved display double set starter deck decks
    premium collection gift tin illustration special anniversary""".split())


def tcg_kind(t):
    """t is norm()'d text. 'booster box', 'booster box case', 'starter deck display', etc., or None."""
    t = t.replace(" extra booster ", " ").replace(" premium booster ", " ")
    if re.search(r" (booster box case|booster case|case of 12|12 (booster )?boxes|sealed case|caisse|caisse de 12 boites) ", t) or \
            (re.search(r" (booster box|booster display|display box) ", t) and re.search(r" cases? ", t)):
        return "booster box case"
    if " sleeved " in t:
        return "sleeved booster"
    if " double pack " in t:
        return "double pack display" if " display " in t else "double pack"
    if re.search(r" (tin pack set|tin pack|tins?) ", t):
        return "tin display" if " display " in t else "tin"
    if re.search(r" (starter deck|deck de demarrage|ultra deck|ultimate deck|deck set) ", t):
        return "starter deck display" if " display " in t else "starter deck"
    if re.search(r" (booster box|booster boxes|booster display|display box|boite de boosters?|24 packs?|boite de 24( paquets)?|24 paquets) ", t):
        return "booster box"
    if re.search(r" (booster pack|booster packs|single pack|paquet|booster) ", t):
        return "booster pack"
    if re.search(r" (premium card collection|gift collection|illustration box|anniversary set|special set|"
                 r"premium collection|collection) ", t):
        return "collection"
    return None


def norm_code(s):
    t = norm(s).replace(" ", "")
    m = re.match(r"^(op|eb|prb|st|sd)0*(\d+)$", t)
    return f"{m.group(1)}{int(m.group(2)):02d}" if m else t


def title_code(t):
    m = CODE_IN_TITLE.search(t)
    if m:
        return f"{m.group(1)}{int(m.group(2)):02d}"
    m = re.search(r" (extra|premium) booster 0*(\d{1,2}) ", t)
    if m:
        return f"{'eb' if m.group(1) == 'extra' else 'prb'}{int(m.group(2)):02d}"
    return None


def tcg_groups(cat):
    def load():
        out = []
        for g in http_get_json(f"{TCGCSV}/{cat}/groups").get("results") or []:
            name = g.get("name") or ""
            m = re.match(r"^[A-Za-z]{1,4}-?\d{1,3}\s*:\s*(.+)$", name)
            full = norm(m.group(1) if m else name).strip()
            short = re.sub(r"^(extra booster|premium booster|starter deck \d+|starter deck)\s+", "", full)
            short = re.sub(r"^one piece\s+", "", short).strip()
            names = [n for n in dict.fromkeys([full, short]) if len(n) >= 5]
            out.append({"id": g.get("groupId"), "name": name, "abbr": norm_code(g.get("abbreviation") or ""),
                        "names": names, "published": (g.get("publishedOn") or "")[:10],
                        "event": bool(re.search(r" (release event|event cards|promotion|promo) ", norm(name)))
                        or norm_code(g.get("abbreviation") or "").endswith("re")})
        return out
    return cached(f"groups:{cat}", load)


def tcg_items(cat, group):
    def load():
        products = http_get_json(f"{TCGCSV}/{cat}/{group['id']}/products").get("results") or []
        prices = http_get_json(f"{TCGCSV}/{cat}/{group['id']}/prices").get("results") or []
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
            kind = tcg_kind(norm(name))
            pr = price_by_id.get(p.get("productId"))
            if not kind or not pr:
                continue
            items.append({"id": p.get("productId"), "name": name, "url": p.get("url"), "kind": kind,
                          "tokens": tcg_tokens(name, group["names"]), "all_tokens": tcg_tokens(name),
                          "market": pr.get("marketPrice"), "low": pr.get("lowPrice"), "group": group["name"]})
        return items
    return cached(f"items:{cat}:{group['id']}", load)


def tcg_tokens(text, drop_names=()):
    t = norm(_LIMIT.sub(" ", str(text))).replace(" volume ", " vol ")
    for phrase in drop_names:
        if phrase:
            t = t.replace(f" {phrase} ", " ")
    return {w for w in t.split() if w not in TCG_STOP and w not in TCG_KIND_WORDS
            and not re.fullmatch(r"(op|eb|prb|st|sd|dp)\d+", w)}


def recent_tcg_groups(cat, back_days=150, ahead_days=120):
    now = datetime.now(timezone.utc)
    lo, hi = (now - timedelta(days=back_days)).strftime("%Y-%m-%d"), (now + timedelta(days=ahead_days)).strftime("%Y-%m-%d")
    return sorted((g for g in tcg_groups(cat) if not g["event"] and lo <= g["published"] <= hi),
                  key=lambda g: g["published"], reverse=True)


def match_tcg(cat, title, kind=None):
    key = (cat, title, kind)
    if key not in _match_memo:
        _match_memo[key] = _match_tcg(cat, title, kind)
    return _match_memo[key]


def _match_tcg(cat, title, kind=None):
    t = norm(title).replace(" volume ", " vol ")
    kind = kind or tcg_kind(t)
    if not kind:
        return None, "couldn't tell what kind of product this is (box, pack, case, deck...)"
    groups = [g for g in tcg_groups(cat) if not g["event"]]
    code = title_code(t)
    search_groups = [g for g in groups if code and g["abbr"] == code]
    if not search_groups:
        hits = [(max(len(n) for n in g["names"] if f" {n} " in t), g) for g in groups
                if any(f" {n} " in t for n in g["names"])]
        if hits:
            best = max(h[0] for h in hits)
            search_groups = [g for n, g in hits if n == best]
    mode = "set" if search_groups else "search"
    if not search_groups:   # e.g. "Double Pack Set Vol. 13": look through recent sets
        search_groups = recent_tcg_groups(cat, back_days=400, ahead_days=120)[:14]

    drop = [n for g in search_groups for n in g["names"]] if mode == "set" else []
    title_tokens = tcg_tokens(title, drop)
    scored = []
    for g in search_groups:
        for it in tcg_items(cat, g):
            if it["kind"] != kind:
                continue
            words = it["tokens"] if mode == "set" else it["all_tokens"]
            score = len(words & title_tokens) / len(words) if words else (1.0 if mode == "set" else 0.0)
            scored.append((score, it))
    if not scored:
        return None, "this product isn't on TCGplayer yet" if mode == "set" else "couldn't tell which set this is"
    best = max(s for s, _ in scored)
    if best < (0.5 if mode == "set" else 0.99):
        return None, "couldn't tell which version this is on TCGplayer"
    top = [it for s, it in scored if s == best]
    vals = [it["market"] or it["low"] for it in top]
    if len(top) > 1 and max(vals) > 2.5 * min(vals):
        return None, "several versions on TCGplayer with very different prices"
    confidence = "exact" if len(top) == 1 and best == 1 else ("close" if len(top) == 1 else "range")
    return {"items": top, "confidence": confidence}, None


def tcg_matches(watch, p, store):
    title = p["title"]
    t_title = norm(title)
    t_main = norm(f"{title} {p['type']}")
    t_all = norm(" ".join([title, p["type"], p["vendor"], " ".join(p["tags"]), p["handle"]]))
    if not any(has_phrase(t_all, w) for w in watch.get("must_mention", [])):
        return False
    if TCG_CARD_NUMBER.search(title):
        return False
    if any(rx.search(t_main) for rx in TCG_EXCLUDE):
        return False
    if any(has_phrase(t_main, w) for w in watch.get("exclude_words", [])):
        return False
    if not any(has_phrase(t_title, w) for w in TCG_SEALED):
        return False
    return True


def tcg_analysis(watch, alert, cfg, catalog):
    flip = flip_settings(cfg, watch)
    title, price = alert["title"], alert.get("price")
    if FOREIGN.search(title):
        return {"status": "noprice", "note": "Not the English version, and TCGplayer only tracks English prices. "
                                             "Japanese boxes often flip well too: use the eBay sold link to check."}
    if not price:
        return {"status": "noprice", "note": "The shop didn't list a price."}
    try:
        match, why = match_tcg(watch["tcgcsv_category"], title, alert.get("kind_hint"))
    except Exception as e:
        return {"status": "noprice", "note": f"Couldn't load TCGplayer prices right now ({e}). Use the eBay sold link."}
    if not match:
        return {"status": "noprice", "note": f"No TCGplayer price: {why}. Use the eBay sold link to check."}

    fx, fx_source = usd_to_cad(flip)
    items = match["items"]
    basis = "market" if all(it["market"] is not None for it in items) else "low"
    usd = [it["market"] if it["market"] is not None else it["low"] for it in items]
    market, market_hi = min(usd) * fx, max(usd) * fx
    cheapest = items[usd.index(min(usd))]
    n = flip_numbers(price, market, flip)
    ratio = price / market
    key = "check" if ratio > 3 or ratio < 0.3 else grade(n, flip)
    vs = (price - market) / market
    position = (f"Priced {pct(vs)} {'under' if vs < 0 else 'over'} what it usually sells for" if abs(vs) >= 0.02
                else "Priced right at what it usually sells for")
    if key == "check":
        summary = (f"The shop price is {ratio:.2g}× the TCGplayer price for “{cheapest['name']}”. It's probably a "
                   "different product (a case, a bundle or a mistake). Check it by hand.")
    elif key in ("great", "worth"):
        summary = (f"{position}. You'd pay {money(n['cost'])} with tax and could clear about {money(n['profit'])} "
                   f"({pct(n['roi'])} return) selling on eBay.")
    elif key == "thin":
        summary = (f"{position}. After tax and eBay fees there's about {signed(n['profit'])} in it on eBay; "
                   f"selling locally for cash it's closer to {signed(n['local_profit'])}.")
    else:
        summary = (f"{position}. You'd pay {money(n['cost'])} with tax but it resells for about {money(market)}, "
                   f"so you'd lose about {money(-n['profit'])} on eBay.")
    notes = []
    if match["confidence"] == "range":
        notes.append("The shop didn't say which version, so this uses the cheapest one on TCGplayer.")
    elif match["confidence"] == "close":
        notes.append("Closest match on TCGplayer; make sure it's the same product.")
    if is_preorder(title):
        notes.append("Pre-order: prices often drop after release day once boxes are opened and reprinted.")
    lim = re.match(r"Limit (\d+)", alert.get("limit") or "")
    if lim and int(lim.group(1)) > 1 and key in ("great", "worth"):
        notes.append(f"Limit {lim.group(1)}: about {money(n['profit'] * int(lim.group(1)))} if you buy the max.")
    if basis == "low":
        notes.append("Not enough recent sales yet, so this uses the cheapest listing instead of the average sale.")
    elsewhere = tcg_elsewhere(watch, alert, match, catalog)
    if elsewhere and elsewhere[0]["available"] and elsewhere[0]["price"] < price - 0.5:
        notes.append(f"Cheaper right now at {elsewhere[0]['store']} ({money(elsewhere[0]['price'])}).")
    rng = market_hi - market > 0.5
    sold = money(market) + (f"–{money(market_hi)}" if rng else "")
    rows = [
        ("Shop price", f"{money(price)} → <b>{money(n['cost'])}</b> with tax"),
        ("Avg. recent sale" if basis == "market" else "Cheapest listing",
         f"<b>{sold} CAD</b> <span style='color:#777'>({money(min(usd))} USD on TCGplayer)</span>"),
        ("Profit on eBay (est.)", f"<b>{signed(n['profit'])}</b> <span style='color:#777'>({signed_pct(n['roi'])} return)</span>"),
        ("Selling locally (cash)", f"{signed(n['local_profit'])} <span style='color:#777'>(no fees or shipping)</span>"),
        ("Break-even sale price", money(n["breakeven"])),
    ]
    if elsewhere:
        rows.append(("Your other shops", " · ".join(
            f"<a href='{html.escape(x['url'])}' style='color:#333'>{html.escape(x['store'])}</a> {money(x['price'])}"
            + ("" if x["available"] else " <span style='color:#999'>(sold out)</span>") for x in elsewhere)))
    how_sure = {"exact": "exact match", "close": "closest match", "range": "any version"}[match["confidence"]]
    rows.append(("Matched to", f"<a href='{html.escape(cheapest['url'] or '')}' style='color:#333'>"
                               f"{html.escape(cheapest['name'])}</a> <span style='color:#777'>({how_sure})</span>"))
    qty = max(1, int(flip.get("bulk_quantity") or 10))
    bulk = None
    if key != "check":
        bulk = (f"If you buy and sell {qty}: you'd spend {money(n['cost'] * qty)}; profit {signed(n['profit'] * qty)} "
                f"on eBay or {signed(n['local_profit'] * qty)} selling locally. Sell them over time, not all at once.")
    plain = (f"{VERDICTS[key]} (TCGplayer has it at ~{sold} CAD)" if key == "check" else
             f"{VERDICTS[key]}: {signed(n['profit'])} ({signed_pct(n['roi'])}) on eBay · sells for ~{sold} CAD")
    return {"status": "ok", "verdict_key": key, "verdict": VERDICTS[key], "summary": summary, "rows": rows,
            "notes": notes, "bulk": bulk, "plain": plain, "profit": n["profit"],
            "how": (f"“Avg. recent sale” is TCGplayer's market price from recent US sales, converted at {fx:.4f} "
                    f"({fx_source}).")}


def tcg_elsewhere(watch, alert, match, catalog):
    ids = {it["id"] for it in match["items"]}
    out, seen = [], set()
    for store_name, p in catalog:
        if p["url"] == alert["url"] or p.get("price") is None or FOREIGN.search(p["title"]):
            continue
        m, _ = match_tcg(watch["tcgcsv_category"], p["title"], p.get("kind_hint"))
        if m and ids & {it["id"] for it in m["items"]} and (store_name, p["url"]) not in seen:
            seen.add((store_name, p["url"]))
            out.append({"store": short_store(store_name), "price": p["price"], "available": p["available"],
                        "url": p["url"]})
    out.sort(key=lambda x: (not x["available"], x["price"]))
    return out[:4]


def tcg_search_terms(watch):
    terms = list(watch.get("search_terms", []))
    n = int(watch.get("auto_search_newest_sets", 0) or 0)
    if n:
        prefix = watch.get("search_prefix", "")
        try:
            for g in recent_tcg_groups(watch["tcgcsv_category"])[:n]:
                code = (re.match(r"^([A-Za-z]{1,4}-?\d{1,3})\s*:", g["name"]) or [None, None])[1]
                if code:
                    terms.append(f"{prefix} {code}".strip())
                if g["names"]:
                    terms.append(f"{prefix} {g['names'][-1]}".strip())
        except Exception as e:
            log(f"   (couldn't load the newest sets from TCGplayer: {e}; using the fixed search words only)")
    return list(dict.fromkeys(terms))


# ---------------------------------------------------------------- Pop Mart (hype items, no free price data)
HYPE_EXCLUDE = [re.compile(p) for p in [
    r" (used|opened|unboxed|pre owned|second hand|display only|damaged box) ",
    r" (acrylic|display case|protector|protective case|cover|sticker|keychain cover|dust bag) ",
    r" (fake|replica|lafufu|inspired) ",
    r" (outfit|outfits|clothes|clothing|costume|costumes|doll outfit) ",
]]


def hype_matches(watch, p, store):
    t_main = norm(f"{p['title']} {p['type']}")
    t_all = norm(" ".join([p["title"], p["type"], p["vendor"], " ".join(p["tags"]), p["handle"]]))
    if not any(has_phrase(t_all, w) for w in watch.get("must_mention_any", [])):
        return False
    if any(rx.search(t_main) for rx in HYPE_EXCLUDE):
        return False
    if any(has_phrase(t_main, w) for w in watch.get("exclude_words", [])):
        return False
    if watch.get("only_hot", True) and not hot_word(watch, p):
        return False
    return True


def hot_word(watch, p):
    t_all = norm(" ".join([p["title"], p["vendor"], " ".join(p["tags"]), p["handle"]]))
    return next((w for w in watch.get("hot_words", []) if has_phrase(t_all, w)), None)


def hype_analysis(watch, alert, cfg, catalog):
    note = watch.get("price_note") or (
        "No free resale price data exists for Pop Mart. Tap “eBay sold” before buying more than one: "
        "common blind boxes often resell at or below retail now, while secret/chase figures and new "
        "Labubu drops still go for more.")
    return {"status": "noprice", "note": note}


# ---------------------------------------------------------------- retiring LEGO
LEGO_EXCLUDE = [re.compile(p) for p in [
    r" (used|pre owned|open box|opened|incomplete|no box|damaged box|bulk|parts|pieces only|instructions only) ",
    r" (minifigs? only|minifigures? only|light kit|lighting kit|display case|acrylic) ",
]]


def lego_set_for(watch, p):
    t_all = norm(" ".join([p["title"], p["vendor"], " ".join(p["tags"]), p["handle"]]))
    if " lego " not in t_all:
        return None
    numbers = set(re.findall(r"(?<!\d)(\d{4,6})(?!\d)", p["title"] + " " + p["handle"]))
    return next((s for s in watch.get("sets", []) if str(s["number"]) in numbers), None)


def lego_matches(watch, p, store):
    if not lego_set_for(watch, p):
        return False
    t_main = norm(f"{p['title']} {p['type']}")
    return not any(rx.search(t_main) for rx in LEGO_EXCLUDE)


def lego_analysis(watch, alert, cfg, catalog):
    flip = flip_settings(cfg, watch)
    s = alert.get("lego_set") or {}
    price = alert.get("price")
    if not price:
        return {"status": "noprice", "note": "The shop didn't list a price."}
    regular = alert.get("compare_at") or s.get("rrp_cad") or alert.get("high_seen")
    discount = (1 - price / regular) if regular and regular > price else 0.0
    min_disc = float(watch.get("min_discount_pct", 20)) / 100
    if not s.get("value_usd"):
        if discount >= min_disc:
            return {"status": "noprice", "note": f"{pct(discount)} off the regular {money(regular)}. No market value "
                                                 "saved for this set, so check BrickEconomy and eBay sold before buying."}
        return {"status": "ok", "verdict_key": "skip", "verdict": VERDICTS["skip"], "profit": 0.0,
                "summary": "Not discounted enough to be a deal, and no market value is saved for this set.",
                "rows": [("Shop price", money(price))], "notes": [], "bulk": None,
                "plain": f"{VERDICTS['skip']}: not on sale", "how": ""}
    fx, fx_source = usd_to_cad(flip)
    value = s["value_usd"] * fx
    now = flip_numbers(price, value, flip)
    hold = flip_numbers(price, s["two_year_usd"] * fx, flip) if s.get("two_year_usd") else None
    key_now, key_hold = grade(now, flip), grade(hold, flip) if hold else None
    if key_now in ("great", "worth"):
        key = key_now
        summary = (f"It already sells for about {money(value)} CAD, so you could clear about {money(now['profit'])} "
                   f"({pct(now['roi'])} return) selling now.")
    elif hold and key_hold in ("great", "worth") and (discount >= min_disc or now["profit"] > -0.1 * now["cost"]):
        key = "hold"
        summary = (f"Not much profit selling now ({signed(now['profit'])}), but if it rises like BrickEconomy expects "
                   f"after retiring, holding it about 2 years could make roughly {signed(hold['profit'])}.")
    elif discount >= min_disc:
        key = "thin"
        summary = (f"{pct(discount)} off, but after tax, fees and shipping there's little in it "
                   f"({signed(now['profit'])} now, {signed(hold['profit']) if hold else 'n/a'} if held 2 years).")
    else:
        key = "skip"
        summary = (f"At this price you'd lose about {money(-now['profit'])} selling now"
                   + (f" and make {signed(hold['profit'])} even after 2 years." if hold else "."))
    rows = [("Shop price", f"{money(price)} → <b>{money(now['cost'])}</b> with tax")]
    if regular:
        rows.append(("Regular price", f"{money(regular)}" + (f" &nbsp;<b>({pct(discount)} off)</b>" if discount else "")))
    rows += [
        ("Sells for now", f"<b>{money(value)} CAD</b> <span style='color:#777'>({money(s['value_usd'])} USD on "
                          f"BrickEconomy{', ' + html.escape(s['value_date']) if s.get('value_date') else ''})</span>"),
        ("Profit selling now", f"<b>{signed(now['profit'])}</b> <span style='color:#777'>on eBay · "
                               f"{signed(now['local_profit'])} selling locally</span>"),
    ]
    if hold:
        rows.append(("If held ~2 years (est.)", f"{signed(hold['profit'])} <span style='color:#777'>(BrickEconomy "
                                                f"projection {money(s['two_year_usd'])} USD)</span>"))
    rows.append(("Break-even sale price", money(now["breakeven"])))
    notes = ["BrickEconomy values are US prices; Canadian buyers often pay a bit less. Shipping a big LEGO box "
             f"is estimated at {money(flip['shipping_cost'])}; selling locally avoids it.",
             "Recently retired sets have climbed slowly: holding is a bet, not a sure thing."]
    plain = f"{VERDICTS[key]}: {signed(now['profit'])} now" + (f", {signed(hold['profit'])} if held ~2y" if hold else "") \
        + (f" · {pct(discount)} off" if discount else "")
    return {"status": "ok", "verdict_key": key, "verdict": VERDICTS[key], "summary": summary, "rows": rows,
            "notes": notes, "bulk": None, "plain": plain, "profit": now["profit"], "profit_label": " selling now",
            "how": f"“Sells for now” is BrickEconomy's current value, converted at {fx:.4f} ({fx_source})."}


# ---------------------------------------------------------------- watch types
WATCH_TYPES = {
    "tcg": {"matches": tcg_matches, "analysis": tcg_analysis},
    "hype": {"matches": hype_matches, "analysis": hype_analysis},
    "lego": {"matches": lego_matches, "analysis": lego_analysis},
}


def search_terms(watch):
    if watch["type"] == "tcg":
        return tcg_search_terms(watch)
    if watch["type"] == "lego":
        return list(dict.fromkeys(list(watch.get("search_terms", [])) + [str(s["number"]) for s in watch.get("sets", [])]))
    return list(watch.get("search_terms", []))


def resale_links(watch, p, lego_set=None):
    if watch["type"] == "lego" and lego_set:
        q = urllib.parse.quote_plus(f"LEGO {lego_set['number']} new sealed")
        return {"eBay sold": f"https://www.ebay.ca/sch/i.html?_nkw={q}&LH_Sold=1&LH_Complete=1&_sop=13",
                "BrickEconomy": f"https://www.brickeconomy.com/search?query={lego_set['number']}"}
    clean = re.sub(r"\(.*?\)|\[.*?\]|\bpre-?orders?\b|\bprecommandes?\b|[:|–—-]", " ", p["title"], flags=re.I)
    clean = re.sub(r"\s+", " ", clean).strip()
    prefix = watch.get("resale_prefix", "")
    q = urllib.parse.quote_plus(f"{prefix} {clean}".strip() if prefix.lower() not in clean.lower() else clean)
    links = {"eBay sold": f"https://www.ebay.ca/sch/i.html?_nkw={q}&LH_Sold=1&LH_Complete=1&_sop=13"}
    if watch["type"] == "hype":
        links["StockX"] = f"https://stockx.com/search?s={q}"
    else:
        links["PriceCharting"] = f"https://www.pricecharting.com/search-products?q={q}&type=prices"
    return links


def make_alert(kind, watch, store, p):
    label = {"NEW": "New listing", "RESTOCK": "Back in stock", "PREVIEW": "In stock now",
             "PRICEDROP": "Price drop", "INFO": "In stock now"}.get(kind, kind)
    if kind == "NEW" and is_preorder(p["title"]):
        label = "Pre-order open"
    lego_set = lego_set_for(watch, p) if watch["type"] == "lego" else None
    a = {"kind": kind, "label": label, "store": store["name"], "title": p["title"], "url": p["url"],
         "price": p["price"], "compare_at": p.get("compare_at"), "limit": buy_limit(p["title"]),
         "kind_hint": p.get("kind_hint"),
         "resale": resale_links(watch, p, lego_set), "lego_set": lego_set}
    if watch["type"] == "hype":
        a["hot"] = hot_word(watch, p)
    return a


ANALYZE_KINDS = ("NEW", "RESTOCK", "PREVIEW", "PRICEDROP", "INFO")


def add_analysis(watch, alerts, cfg, catalog=()):
    if cfg.get("price_check", True) is False:
        return alerts
    _match_memo.clear()
    fn = WATCH_TYPES[watch["type"]]["analysis"]
    for a in alerts:
        if a.get("kind") in ANALYZE_KINDS and "analysis" not in a:
            try:
                a["analysis"] = fn(watch, a, cfg, catalog)
            except Exception as e:
                a["analysis"] = {"status": "noprice", "note": f"Price check failed ({e}). Use the eBay sold link."}
    alerts.sort(key=alert_rank)
    return alerts


def alert_rank(a):
    an = a.get("analysis") or {}
    if a.get("kind") not in ANALYZE_KINDS:
        return (9, 0)
    if an.get("status") != "ok":
        return (6, 0 if a.get("hot") else 1)
    return (VERDICT_ORDER.index(an["verdict_key"]), -an["profit"])


def alert_bucket(a):
    an = a.get("analysis") or {}
    return an["verdict_key"] if an.get("status") == "ok" else "no price"


def worth_sending(alerts, cfg, watch):
    allowed = watch.get("alert_only_for") or cfg.get("alert_only_for") or ["all"]
    if "all" in allowed or cfg.get("price_check", True) is False:
        return alerts
    return [a for a in alerts if a.get("kind") not in ANALYZE_KINDS or a["kind"] == "INFO"
            or alert_bucket(a) in allowed]


# ---------------------------------------------------------------- sending alerts
def details_line(a):
    bits = [money(a.get("price"))] if a.get("price") else []
    if a.get("compare_at") and a.get("price"):
        bits.append(f"was {money(a['compare_at'])}")
    if a.get("limit"):
        bits.append(a["limit"])
    return " · ".join(bits)


def plain_line(a):
    an = a.get("analysis") or {}
    if an.get("status") == "ok":
        return an["plain"]
    return an.get("note", "")


def send_discord(webhook, alerts, heading):
    colours = {"NEW": 0x2ECC71, "RESTOCK": 0xF1C40F, "PRICEDROP": 0x9B59B6, "INFO": 0x3498DB}
    for i in range(0, len(alerts), 10):
        embeds = []
        for a in alerts[i:i + 10]:
            desc = f"**{a['label']}** at {a['store']}"
            if details_line(a):
                desc += f"\n{details_line(a)}"
            an = a.get("analysis") or {}
            if an.get("status") == "ok":
                desc += f"\n**{an['plain']}**\n{an['summary']}"
                if an.get("bulk"):
                    desc += f"\n{an['bulk']}"
            elif an.get("note"):
                desc += f"\n_{an['note']}_"
            if a.get("resale"):
                desc += "\nResale check: " + " · ".join(f"[{k}]({v})" for k, v in a["resale"].items())
            embeds.append({"title": a["title"][:250], "url": a["url"], "description": desc[:4000],
                           "color": colours.get(a["kind"], 0x95A5A6)})
        _post_json(webhook, {"username": APP_NAME, "content": heading if i == 0 else None, "embeds": embeds})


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
    table = "".join(f"<tr><td style='padding:3px 14px 3px 0;color:#555;white-space:nowrap;vertical-align:top'>{k}</td>"
                    f"<td style='padding:3px 0'>{v}</td></tr>" for k, v in an["rows"])
    notes = "".join(f"<li>{e(n)}</li>" for n in an["notes"])
    notes = f"<ul style='margin:8px 0 0;padding-left:18px;color:#444;font-size:13px'>{notes}</ul>" if notes else ""
    bulk = (f"<div style='margin-top:8px;padding:8px 10px;background:#fff;border-radius:8px;border:1px dashed #bbb;"
            f"font-size:13px'>{e(an['bulk'])}</div>") if an.get("bulk") else ""
    headline = an["verdict"]
    if an["verdict_key"] not in ("check",):
        amount = f"+{money(an['profit'])} profit" if an["profit"] >= 0 else f"{money(-an['profit'])} loss"
        headline += f" &nbsp;<span style='font-weight:normal'>{amount}{an.get('profit_label', '')}</span>"
    return (f"<div style='margin-top:8px;padding:10px 12px;border-radius:10px;background:{bg}'>"
            f"<div style='font-size:17px;font-weight:bold;color:{fg}'>{headline}</div>"
            f"<div style='margin:4px 0 8px;color:#222'>{e(an['summary'])}</div>"
            f"<table style='font-size:14px;border-collapse:collapse;background:#fff;border-radius:8px;"
            f"padding:6px 10px;display:block'>{table}</table>{bulk}{notes}</div>")


def footer_html(alerts, cfg, watch):
    an = next((a["analysis"] for a in alerts if (a.get("analysis") or {}).get("status") == "ok"), None)
    if not an:
        return ""
    f = flip_settings(cfg, watch)
    return ("<p style='color:#777;font-size:12px;line-height:1.5'><b>How the price check works:</b> "
            f"{html.escape(an['how'])} Profit assumes {f['tax_rate_pct']:g}% tax when you buy, eBay fees of "
            f"{f['selling_fee_pct']:g}% + {money(f['selling_fee_fixed'])}, {money(f['shipping_cost'])} for shipping and "
            f"supplies, and selling {f['safety_margin_pct']:g}% under the average to be safe. Tap “eBay sold” to "
            "double-check before buying a lot. Change these numbers in collectibles_config.json.</p>")


def send_email(api_key, to, alerts, heading, footer=""):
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
    body = (f"<div style='font-family:Arial,sans-serif;font-size:15px;max-width:640px'><p>{html.escape(heading)}</p>"
            f"<ul style='padding-left:18px'>{''.join(row(a) for a in alerts)}</ul>{footer}"
            f"<p style='color:#888;font-size:12px'>Sent by your {APP_NAME}.</p></div>")
    _post_json("https://api.resend.com/emails", {
        "from": f"{APP_NAME} <onboarding@resend.dev>", "to": [to],
        "subject": email_subject(alerts)[:200], "html": body,
    }, headers={"Authorization": f"Bearer {api_key}"})


def send_ntfy(topic, alerts, heading):
    for a in alerts[:5]:
        msg = f"{a['label']} at {a['store']} {details_line(a)}".strip()
        if plain_line(a):
            msg += f"\n{plain_line(a)}"
        headers = {"Title": a["title"][:200].encode("ascii", "ignore").decode() or "Collectibles alert",
                   "Click": a["url"], "Tags": "rotating_light", "User-Agent": USER_AGENT}
        if a.get("resale"):
            headers["Actions"] = "; ".join(f"view, {k}, {v}" for k, v in a["resale"].items())
        req = urllib.request.Request(f"https://ntfy.sh/{urllib.parse.quote(topic)}", data=msg.encode("utf-8"),
                                     method="POST", headers=headers)
        urllib.request.urlopen(req, timeout=20).close()
    if len(alerts) > 5:
        req = urllib.request.Request(f"https://ntfy.sh/{urllib.parse.quote(topic)}", method="POST",
                                     data=f"{len(alerts) - 5} more alerts - check Discord or email".encode(),
                                     headers={"Title": "More collectibles alerts", "User-Agent": USER_AGENT})
        urllib.request.urlopen(req, timeout=20).close()


def _post_json(url, payload, headers=None):
    h = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    h.update(headers or {})
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


QUIET_NO_CHANNELS = False


def notify(alerts, heading, footer=""):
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
        ("email", bool(resend_key and email), lambda: send_email(resend_key, email, alerts, heading, footer)),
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
            log(f"  !! {name} failed: HTTP {e.code} {e.read().decode('utf-8', 'replace')[:300]}")
        except Exception as e:
            log(f"  !! {name} failed: {e}")
    if channels == 0 and not QUIET_NO_CHANNELS:
        log("  (no alert channels set up — set DISCORD_WEBHOOK_URL, RESEND_API_KEY + ALERT_EMAIL, or NTFY_TOPIC)")
    return sent


def open_alerts(alerts, max_tabs, with_resale=False):
    to_open = [a for a in alerts if a["kind"] in ("NEW", "RESTOCK", "PRICEDROP")]
    if not to_open:
        return 0
    opened = 0
    for a in to_open[:max_tabs]:
        urls = [a["url"]] + ([a["resale"]["eBay sold"]] if with_resale and a.get("resale") else [])
        for url in urls:
            try:
                if webbrowser.open_new_tab(url):
                    opened += 1
                    time.sleep(0.4)
            except Exception as e:
                log(f"  !! couldn't open {url}: {e}")
    log(f"  opened {opened} tab(s) in your browser")
    try:
        import winsound
        for _ in range(3):
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            time.sleep(0.35)
    except Exception:
        print("\a", end="", flush=True)
    return opened


# ---------------------------------------------------------------- main check
def heading_for(watch, startup=False):
    label = watch.get("label", "Collectibles")
    if startup:
        return (f"✅ {label} watcher is live. Here's what's worth a look right now "
                "(from now on you'll only hear about changes):")
    return f"{watch.get('emoji', '🔔')} {label} alert!"


def active_watches(cfg, only=None):
    for key, watch in (cfg.get("watches") or {}).items():
        if key.startswith("_") or not isinstance(watch, dict):
            continue
        if only and key not in only:
            continue
        if not only and not watch.get("enabled", True):
            continue
        if watch.get("type") not in WATCH_TYPES:
            log(f"!! {key}: unknown type {watch.get('type')!r}, skipped")
            continue
        yield key, watch


def fetch_watch(watch):
    terms = search_terms(watch)
    stores = watch.get("stores", [])
    if not stores:
        return []
    with ThreadPoolExecutor(max_workers=min(6, len(stores))) as pool:
        split = watch["type"] == "tcg"
        return list(pool.map(lambda s: (s, fetch_store(s, s.get("search_terms", terms), split=split)), stores))


def run_watch(key, watch, cfg, state, dry_run=False):
    wst = state.setdefault("watches", {}).setdefault(key, {})
    every = float(watch.get("every_minutes", 0) or 0)
    if every > 10 and not dry_run:
        last = wst.get("last_run", 0)
        if time.time() - last < every * 60 - 60:
            log(f"{watch.get('label', key)}: checked {int((time.time() - last) / 60)} min ago, "
                f"next check in ~{int(every - (time.time() - last) / 60)} min")
            return []
        wst["last_run"] = int(time.time())
    matcher = WATCH_TYPES[watch["type"]]["matches"]
    sts = wst.setdefault("stores", {})
    alerts, startup, catalog, dry = [], [], [], []
    for store, (products, errors, ok) in fetch_watch(watch):
        skey = store["url"].rstrip("/")
        st = sts.setdefault(skey, {"seen": {}, "fails": 0})
        first_run = not st.get("initialized")
        matched = [p for p in products.values() if matcher(watch, p, store)]
        in_stock = [p for p in matched if p["available"]]
        catalog += [(store["name"], p) for p in matched]
        log(f"[{watch.get('label', key)}] {store['name']}: {len(products)} products checked, {len(matched)} match, "
            f"{len(in_stock)} in stock" + (f", {len(errors)} errors" if errors else ""))
        for e in errors[:4]:
            log(f"   error: {e}")
        if dry_run:
            for p in sorted(matched, key=lambda x: (not x["available"], x["title"])):
                log(f"   {'IN STOCK' if p['available'] else 'sold out'}  {p['title']}  {money(p['price'])}"
                    + (f" (was {money(p['compare_at'])})" if p.get("compare_at") else ""))
            dry += [make_alert("PREVIEW", watch, store, p) for p in in_stock]
            continue
        if ok == 0:
            st["fails"] = st.get("fails", 0) + 1
            if st["fails"] == FAIL_WARN_AFTER:
                alerts.append({"kind": "WARN", "label": "Can't reach shop", "store": store["name"],
                               "title": f"{store['name']} has failed {FAIL_WARN_AFTER} checks in a row",
                               "url": skey, "price": None})
            continue
        st["fails"] = 0
        seen, low = st["seen"], st.setdefault("low", {})
        for p in matched:
            prev = seen.get(p["id"])
            now = 1 if p["available"] else 0
            if prev is None and p.get("parent_id") in seen:
                prev = now
            if not first_run and now == 1 and prev != 1:
                alerts.append(make_alert("NEW" if prev is None else "RESTOCK", watch, store, p))
            elif (not first_run and now == 1 and watch["type"] == "lego" and p["price"] and low.get(p["id"])
                  and p["price"] <= low[p["id"]] * (1 - PRICE_DROP_PCT / 100)):
                alerts.append(make_alert("PRICEDROP", watch, store, p))
                alerts[-1]["label"] = f"Price drop (was {money(low[p['id']])})"
            seen[p["id"]] = now
            if watch["type"] == "lego" and p["price"]:
                high = st.setdefault("high", {})
                high[p["id"]] = round(max(high.get(p["id"], p["price"]), p["price"]), 2)
                if now == 1:
                    low[p["id"]] = round(min(low.get(p["id"], p["price"]), p["price"]), 2)
        for parent in {p.get("parent_id") for p in matched if p.get("parent_id")}:
            seen.pop(parent, None)
        if not low:
            st.pop("low", None)
        if watch["type"] == "lego":
            for a in alerts:
                if a.get("store") == store["name"] and a.get("price"):
                    pid = next((p["id"] for p in matched if p["url"] == a["url"]), None)
                    hi = st.get("high", {}).get(pid)
                    if hi and hi > a["price"] + 0.01:
                        a["high_seen"] = hi
        if first_run:
            st["initialized"] = True
            startup += [make_alert("INFO", watch, store, p) for p in in_stock]

    if dry_run:
        if dry:
            log(f"[{watch.get('label', key)}] price check for everything in stock:")
            for a in add_analysis(watch, dry, cfg, catalog):
                log(f"   {a['title'][:70]} @ {short_store(a['store'])} {money(a['price'])}")
                log(f"      {plain_line(a)}")
        return []
    footer = ""
    if startup:
        add_analysis(watch, startup, cfg, catalog)
        allowed = watch.get("alert_only_for") or cfg.get("alert_only_for") or ["all"]
        show = [a for a in startup if "all" in allowed or alert_bucket(a) in allowed][:STARTUP_SUMMARY_MAX]
        log(f"[{watch.get('label', key)}] first check for some shops — {len(startup)} matching items in stock, "
            f"{len(show)} worth a look")
        if not show:
            show = [{"kind": "WARN", "label": "Watching", "store": f"{len(watch.get('stores', []))} shops",
                     "title": f"{len(startup)} matching items in stock right now, none worth buying at today's prices. "
                              "You'll get an email when that changes.",
                     "url": watch["stores"][0]["url"], "price": None}]
        notify(show, heading_for(watch, startup=True), footer_html(show, cfg, watch))
    if alerts:
        add_analysis(watch, alerts, cfg, catalog)
        for a in alerts:
            log(f"   {a['label']}: {a['title']} @ {a['store']} {details_line(a)}")
            if plain_line(a):
                log(f"      {plain_line(a)}")
        to_send = worth_sending(alerts, cfg, watch)
        skipped = len(alerts) - len(to_send)
        if skipped:
            log(f"   ({skipped} not worth flipping, not sent; change alert_only_for in the config to get them)")
        if to_send:
            notify(to_send, heading_for(watch), footer_html(to_send, cfg, watch))
    else:
        log(f"[{watch.get('label', key)}] no changes.")
    return alerts


def run_check(cfg, state, only=None, dry_run=False):
    alerts = []
    for key, watch in active_watches(cfg, only):
        try:
            alerts += run_watch(key, watch, cfg, state, dry_run)
        except Exception as e:
            log(f"!! {watch.get('label', key)} failed this round: {e}")
    return alerts


def run_preview(cfg, only=None, per_watch=4):
    any_sent = False
    for key, watch in active_watches(cfg, only):
        matcher = WATCH_TYPES[watch["type"]]["matches"]
        catalog, candidates = [], []
        for store, (products, errors, ok) in fetch_watch(watch):
            for p in products.values():
                if matcher(watch, p, store):
                    catalog.append((store["name"], p))
                    if p["available"]:
                        candidates.append(make_alert("PREVIEW", watch, store, p))
        log(f"[{watch.get('label', key)}] checking {len(candidates)} items in stock...")
        pick = add_analysis(watch, candidates, cfg, catalog)[:per_watch]
        for a in pick:
            log(f"   {a['title'][:70]} @ {short_store(a['store'])} {money(a['price'])}")
            log(f"      {plain_line(a)}")
        if pick and notify(pick, f"👀 Preview of your {watch.get('label', key)} alerts (real items in stock now; "
                                 "nothing new came out).", footer_html(pick, cfg, watch)):
            any_sent = True
    return any_sent


def main():
    ap = argparse.ArgumentParser(description="One Piece / Pop Mart / retiring LEGO stock watcher")
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="keep checking every N seconds (min 60)")
    ap.add_argument("--dry-run", action="store_true", help="show matches only; no alerts, nothing saved")
    ap.add_argument("--test", action="store_true", help="send a test alert to your channels")
    ap.add_argument("--preview", action="store_true", help="send a sample alert using what's in stock right now")
    ap.add_argument("--open", action="store_true", help="open new/restocked products in your browser with a sound")
    ap.add_argument("--only", nargs="+", metavar="WATCH", help="only these watches, e.g. one_piece pop_mart")
    args = ap.parse_args()

    cfg = load_json(CONFIG_PATH, None)
    if not cfg:
        sys.exit(f"Can't find {CONFIG_PATH}")
    global QUIET_NO_CHANNELS
    QUIET_NO_CHANNELS = args.open
    max_tabs = int(cfg.get("max_tabs", 20))

    if args.test:
        ok = notify([{"kind": "INFO", "label": "Test alert", "store": APP_NAME, "url": "https://github.com",
                      "title": "If you can read this, One Piece / Pop Mart / LEGO alerts are working!", "price": None}],
                    f"🧪 Test from your {APP_NAME}")
        sys.exit(0 if ok else 1)
    if args.preview:
        sys.exit(0 if run_preview(cfg, args.only) else 1)
    if args.loop:
        log(f"Watching {', '.join(w.get('label', k) for k, w in active_watches(cfg, args.only))} every "
            f"{max(60, args.loop)} seconds." + (" New or restocked items will open in your browser." if args.open else ""))
        log("Leave this window open (you can minimize it). Close it to stop.")
    try:
        while True:
            try:
                state = load_json(STATE_PATH, {"watches": {}})
                before = json.dumps(state, sort_keys=True)
                alerts = run_check(cfg, state, only=args.only, dry_run=args.dry_run)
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
