#!/usr/bin/env python3
"""
Opportunity scan: price EVERYTHING in stock right now at your shops and rank the flips.

Uses the same price checks as your alerts:
  Pokémon     -> watcher.py (config.json shops and keywords)
  One Piece, retiring LEGO, Pop Mart -> collectibles_watcher.py (collectibles_config.json)

Writes reports/scan.json (all the numbers) and reports/scan.md (easy to read on GitHub).
Run it from the Actions tab ("Opportunity scan"), or: python scan.py
Sends nothing and doesn't change what the alerts have seen.
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import collectibles_watcher as cw
import watcher as pw

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "reports")


def scan_pokemon():
    cfg = pw.load_json(pw.CONFIG_PATH, {})
    stores = cfg.get("stores", [])
    with ThreadPoolExecutor(max_workers=min(6, len(stores) or 1)) as pool:
        results = list(pool.map(lambda s: (s, pw.fetch_store(s, cfg["keywords"])), stores))
    catalog, candidates, shops = [], [], []
    for store, (products, errors, ok) in results:
        matched = [p for p in products.values() if pw.matches(p, cfg, store)]
        shops.append({"name": store["name"], "checked": len(products), "matched": len(matched),
                      "in_stock": sum(1 for p in matched if p["available"]), "errors": errors[:3], "ok": ok})
        for p in matched:
            catalog.append((store["name"], p))
            if p["available"]:
                candidates.append(pw.make_alert("PREVIEW", store, p))
    pw.add_price_analysis(candidates, cfg, catalog)
    rows = []
    for a in candidates:
        an = a.get("analysis") or {}
        row = {"category": "Pokémon", "title": a["title"], "store": a["store"], "url": a["url"], "price": a["price"],
               "limit": a.get("limit"), "preorder": pw.is_preorder(a["title"]), "status": an.get("status"),
               "note": an.get("note")}
        if an.get("status") == "ok":
            row.update(verdict=an["verdict_key"], market_cad=round(an["market"], 2), cost=round(an["cost"], 2),
                       profit_ebay=round(an["profit"], 2), profit_local=round(an["local_profit"], 2),
                       roi=round(an["roi"], 3), match=an.get("match_name"), confidence=an.get("confidence"),
                       low_listed_cad=round(an["low_listed"], 2) if an.get("low_listed") else None)
        rows.append(row)
    return rows, shops


def scan_collectibles():
    cfg = cw.load_json(cw.CONFIG_PATH, {})
    state = cw.load_json(cw.STATE_PATH, {"watches": {}})
    cw.MARKET = state.get("market", {})
    rows, shops = [], []
    for key, watch in cw.active_watches(cfg):
        matcher = cw.WATCH_TYPES[watch["type"]]["matches"]
        catalog, candidates = [], []
        hist_by_store = {u: s.get("hist", {}) for u, s in (state["watches"].get(key, {}).get("stores") or {}).items()}
        for store, (products, errors, ok) in cw.fetch_watch(watch):
            matched = [p for p in products.values() if matcher(watch, p, store)]
            shops.append({"name": f"{watch.get('label', key)} @ {store['name']}", "checked": len(products),
                          "matched": len(matched), "in_stock": sum(1 for p in matched if p["available"]),
                          "errors": errors[:3], "ok": ok})
            hist = hist_by_store.get(store["url"].rstrip("/"), {})
            for p in matched:
                p["demand"] = cw.demand_info(hist.get(p["id"]))
                catalog.append((store["name"], p))
                if p["available"]:
                    candidates.append(cw.make_alert("PREVIEW", watch, store, p))
        cw.add_analysis(watch, candidates, cfg, catalog)
        for a in candidates:
            an, b = a.get("analysis") or {}, a.get("buy") or {}
            row = {"category": watch.get("label", key), "title": a["title"], "store": a["store"], "url": a["url"],
                   "price": a["price"], "limit": a.get("limit"), "preorder": cw.is_preorder(a["title"]),
                   "status": an.get("status"), "note": an.get("note"),
                   "buy_grade": b.get("grade"), "buy_score": b.get("score"),
                   "buy_reasons": [f"{i} {t}" for i, t in b.get("checks", [])]}
            if an.get("status") == "ok":
                row.update(verdict=an["verdict_key"], profit_ebay=round(an.get("profit", 0), 2),
                           profit_local=round(an["local_profit"], 2) if an.get("local_profit") is not None else None,
                           roi=round(an.get("roi", 0) or 0, 3), market_usd=an.get("market_usd"),
                           published=an.get("published"), plain=an.get("plain"))
            rows.append(row)
    return rows, shops


def money(x):
    return "" if x is None else f"${x:,.2f}"


def write_report(rows, shops):
    os.makedirs(OUT_DIR, exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    rank = {"great": 0, "worth": 1, "hold": 2, "thin": 3, "check": 5, "skip": 6}
    rows.sort(key=lambda r: (rank.get(r.get("verdict"), 4), -(r.get("profit_ebay") or -9999)))
    with open(os.path.join(OUT_DIR, "scan.json"), "w", encoding="utf-8") as f:
        json.dump({"scanned_at": now, "shops": shops, "items": rows}, f, indent=1, ensure_ascii=False)
    lines = [f"# Opportunity scan ({now})", "",
             "Everything in stock at your shops, priced the same way as your alerts. Profit is after Québec tax, "
             "eBay fees and shipping; 'local' is selling for cash with no fees.", "",
             "| Verdict | Item | Shop | Price | Profit eBay | Profit local | Return |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        if r.get("status") != "ok":
            continue
        lines.append(f"| {r.get('verdict')} | [{r['category']}: {r['title'][:70]}]({r['url']}) | {r['store'].split(' (')[0]} | "
                     f"{money(r['price'])} | {money(r.get('profit_ebay'))} | {money(r.get('profit_local'))} | "
                     f"{round((r.get('roi') or 0) * 100)}% |")
    lines += ["", f"{sum(1 for r in rows if r.get('status') != 'ok')} more items in stock have no price data.", "",
              "## Shops", ""] + [f"- {s['name']}: {s['in_stock']} matching items in stock"
                                  + (f" (errors: {'; '.join(s['errors'])})" if s["errors"] else "") for s in shops]
    with open(os.path.join(OUT_DIR, "scan.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"{len(rows)} items scanned; report in reports/scan.md")


def main():
    rows, shops = [], []
    for name, fn in (("Pokémon", scan_pokemon), ("collectibles", scan_collectibles)):
        try:
            r, s = fn()
            rows += r
            shops += s
        except Exception as e:
            print(f"!! {name} scan failed: {e}")
            shops.append({"name": f"{name} (scan failed)", "checked": 0, "matched": 0, "in_stock": 0,
                          "errors": [str(e)], "ok": 0})
    write_report(rows, shops)


if __name__ == "__main__":
    main()
