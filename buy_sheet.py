#!/usr/bin/env python3
"""
Buy sheet: the "What to buy right now" table added to every alert email, plus the same
list attached as a spreadsheet (buy-sheet.csv).

It's built from the latest opportunity scan (reports/scan.json, which the "Opportunity scan"
workflow refreshes every hour) and the alerts in the email itself. It has three parts:
  1. A plan to reach your profit goal (buy_sheet.json -> goal)
  2. Big-box targets: products worth grabbing at store price, with the most to pay
  3. The best buys in stock at your shops right now
Change the goal, the targets or the store prices in buy_sheet.json.

Try it: python buy_sheet.py   (writes reports/buy-sheet.html and reports/buy-sheet.csv)
"""
import base64
import csv
import html
import io
import json
import math
import os
import re
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SCAN_PATH = os.path.join(HERE, "reports", "scan.json")
CONFIG_PATH = os.path.join(HERE, "buy_sheet.json")
FLIP_PATH = os.path.join(HERE, "config.json")

DEFAULT_FLIP = {"tax_rate_pct": 14.975, "selling_fee_pct": 13.25, "selling_fee_fixed": 0.4, "shipping_cost": 5.0,
                "safety_margin_pct": 10, "worth_min_profit": 10, "worth_min_roi_pct": 20}
GOOD_VERDICTS = ("great", "worth", "thin")
VERDICT_RANK = {"great": 0, "worth": 1, "thin": 2}
VERDICT_WORD = {"great": "Great", "worth": "Worth it", "thin": "Small"}


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def flip_settings():
    f = dict(DEFAULT_FLIP)
    f.update({k: v for k, v in (_load(FLIP_PATH, {}).get("flip_math") or {}).items() if not k.startswith("_")})
    return f


def local_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Toronto"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=-5)))


def money(x):
    return "" if x is None else f"${x:,.2f}"


def whole(x):
    return f"${x:,.0f}"


def signed(x):
    return ("+" if x >= 0 else "−") + money(abs(x))


def signed_whole(x):
    return ("+" if x >= 0 else "−") + whole(abs(x))


# ---------- the math (same as the alerts) ----------

def resale_of(market, f):
    return market * (1 - f["safety_margin_pct"] / 100)


def profits_at(price, market, f):
    """(you pay with tax, profit selling locally, profit on eBay) at a given shelf price."""
    cost = price * (1 + f["tax_rate_pct"] / 100)
    resale = resale_of(market, f)
    local = resale - cost
    ebay = resale * (1 - f["selling_fee_pct"] / 100) - f["selling_fee_fixed"] - f["shipping_cost"] - cost
    return cost, local, ebay


def worth_up_to(market, f):
    """Highest shelf price where the alerts would still call it 'Worth it' on eBay."""
    net = resale_of(market, f) * (1 - f["selling_fee_pct"] / 100) - f["selling_fee_fixed"] - f["shipping_cost"]
    max_cost = min(net - f["worth_min_profit"], net / (1 + f["worth_min_roi_pct"] / 100))
    return max(0.0, max_cost / (1 + f["tax_rate_pct"] / 100))


def market_of(row, f):
    if row.get("market_cad"):
        return row["market_cad"]
    if row.get("profit_local") is not None and row.get("price"):
        cost = row["price"] * (1 + f["tax_rate_pct"] / 100)
        return (row["profit_local"] + cost) / (1 - f["safety_margin_pct"] / 100)
    return None


# ---------- gathering rows ----------

def row_from_alert(a):
    """Turn an alert from this run into a scan-style row, so the sheet agrees with the email."""
    an = a.get("analysis") or {}
    if an.get("status") != "ok" or an.get("local_profit") is None:
        return None
    return {"category": a.get("category") or "", "title": a.get("title", ""), "store": a.get("store", ""),
            "url": a.get("url", ""), "price": a.get("price"), "limit": a.get("limit"),
            "preorder": bool(re.search(r"pre-?order|pr[eé]-?commande", a.get("title", ""), re.I)),
            "status": "ok", "verdict": an.get("verdict_key"), "profit_ebay": an.get("profit"),
            "profit_local": an.get("local_profit"), "market_cad": an.get("market"),
            "match": an.get("match_name"), "buy_grade": (a.get("buy") or {}).get("grade")}


def _product_key(r):
    t = r.get("match") or r.get("title", "")
    t = re.sub(r"\(.*?\)|\[.*?\]", " ", t.lower())
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def shop_buys(items, f):
    """Best price for each product that makes money, best first."""
    best = {}
    for r in items:
        if r.get("status") != "ok" or r.get("verdict") not in GOOD_VERDICTS:
            continue
        if (r.get("profit_local") or 0) <= 0 or r.get("buy_grade") == "pass" or not r.get("price"):
            continue
        k = _product_key(r)
        if k not in best or r["profit_local"] > best[k]["profit_local"]:
            best[k] = r
    rows = list(best.values())
    for r in rows:
        r["cost"] = r.get("cost") or r["price"] * (1 + f["tax_rate_pct"] / 100)
        r["roi_local"] = r["profit_local"] / r["cost"] if r["cost"] else 0
    rows.sort(key=lambda r: (VERDICT_RANK.get(r["verdict"], 3), -r["roi_local"]))
    return rows


def retail_targets(items, cfg, f):
    out = []
    for t in cfg.get("retail_targets", []):
        try:
            rx, ex = re.compile(t["match"], re.I), re.compile(t["exclude"], re.I) if t.get("exclude") else None
        except (re.error, KeyError):
            continue
        markets = [market_of(r, f) for r in items
                   if r.get("status") == "ok" and r.get("verdict") != "check" and rx.search(r.get("title", ""))
                   and not (ex and ex.search(r.get("title", "")))]
        markets = [m for m in markets if m]
        if not markets:
            continue
        market = min(markets)   # if versions differ (Day/Night), plan on the cheaper one
        row = {"name": t["name"], "market": market, "resale": resale_of(market, f), "up_to": worth_up_to(market, f),
               "store_price": t.get("store_price"), "where": t.get("where") or cfg.get("retail_where", "")}
        if row["store_price"]:
            row["cost"], row["profit_local"], row["profit_ebay"] = profits_at(row["store_price"], market, f)
        out.append(row)
    out.sort(key=lambda r: (0 if r.get("store_price") else 1, -(r.get("profit_local") or 0), -r["up_to"]))
    return out


def qty_cap(r):
    m = re.search(r"Limit (\d+)", r.get("limit") or "")
    cap = 5 if r["price"] <= 20 else 4 if r["price"] <= 100 else 2
    return min(cap, int(m.group(1))) if m else cap


def make_plan(shops, targets, cfg, f, today):
    goal = cfg.get("goal") or {}
    amount = goal.get("amount") or 0
    try:
        by = date.fromisoformat(goal.get("by", ""))
    except ValueError:
        by = None
    if not amount or not by or by < today:
        return None
    steps, total = [], 0.0
    for r in shops:
        if total >= amount:
            break
        if r.get("preorder") or r["cost"] > cfg.get("plan_max_cost", 400) or r["profit_local"] < 1:
            continue
        n = min(qty_cap(r), math.ceil((amount - total) / r["profit_local"]))
        steps.append({"what": r["title"], "where": r["store"].split(" (")[0], "url": r.get("url"), "qty": n,
                      "each_cost": r["cost"], "each_profit": r["profit_local"], "each_ebay": r.get("profit_ebay") or 0,
                      "kind": "shop"})
        total += n * r["profit_local"]
    fillers = [t for t in targets if t.get("store_price") and (t.get("profit_local") or 0) >= f["worth_min_profit"]]
    if total < amount and fillers:
        t = fillers[0]
        n = math.ceil((amount - total) / t["profit_local"])
        steps.insert(0, {"what": t["name"], "where": f"at store price ({money(t['store_price'])})", "url": None,
                         "qty": n, "each_cost": t["cost"], "each_profit": t["profit_local"],
                         "each_ebay": t["profit_ebay"], "kind": "retail"})
        total += n * t["profit_local"]
    for s in steps:
        s["profit"], s["cash"] = s["qty"] * s["each_profit"], s["qty"] * s["each_cost"]
    return {"amount": amount, "by": by, "days_left": (by - today).days, "steps": steps,
            "profit": sum(s["profit"] for s in steps), "ebay": sum(s["qty"] * s["each_ebay"] for s in steps),
            "cash": sum(s["cash"] for s in steps)}


def build(alerts=()):
    cfg, f = _load(CONFIG_PATH, {}), flip_settings()
    scan = _load(SCAN_PATH, {})
    items = list(scan.get("items") or [])
    fresh = [r for r in (row_from_alert(a) for a in alerts) if r]
    if fresh:
        urls = {r["url"] for r in fresh}
        items = [r for r in items if r.get("url") not in urls] + fresh
    now = local_now()
    scanned = None
    if scan.get("scanned_at"):
        try:
            scanned = datetime.strptime(scan["scanned_at"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    shops = shop_buys(items, f)
    targets = retail_targets(items, cfg, f)
    plan = make_plan(shops, targets, cfg, f, now.date())
    preorders = [r for r in shops if r.get("preorder")]
    return {"now": now, "scanned": scanned, "shops": shops, "targets": targets, "plan": plan, "flip": f,
            "cfg": cfg, "preorders": preorders, "priced": sum(1 for r in items if r.get("status") == "ok")}


# ---------- email HTML ----------

TD = "padding:6px 6px;border-bottom:1px solid #eee;vertical-align:top"
TH = "padding:6px 6px;border-bottom:2px solid #333;text-align:left;font-size:12px;color:#555"
SMALL = "color:#777;font-size:12px"


def _when(sheet):
    s = sheet["scanned"]
    if not s:
        return "the latest prices"
    hours = (sheet["now"] - s).total_seconds() / 3600
    local = s.astimezone(sheet["now"].tzinfo)
    t = local.strftime("%-I:%M %p").lower()
    when = f"today at {t}" if local.date() == sheet["now"].date() else f"{local.strftime('%b %-d')} at {t}"
    return when + (f" ({hours:.0f} hours ago)" if hours >= 6 else "")


def _profit_cell(local, ebay):
    colour = "#1a7f37" if local > 0 else "#b42318"
    return (f"<b style='color:{colour}'>{signed_whole(local)}</b>"
            f"<div style='{SMALL}'>eBay {signed_whole(ebay)}</div>")


def html_block(sheet):
    f = sheet["flip"]
    parts = [f"<div style='margin-top:22px;padding-top:14px;border-top:3px solid #222'>"
             f"<div style='font-size:18px;font-weight:bold'>What to buy right now</div>"
             f"<div style='{SMALL};margin:2px 0 10px'>From a check of every item in stock at your shops, "
             f"{html.escape(_when(sheet))}. Profit is per item after {f['tax_rate_pct']:g}% tax. Big number = "
             "selling locally for cash; eBay = after fees and shipping.</div>"]

    plan = sheet["plan"]
    if plan and plan["steps"]:
        rows = "".join(
            f"<tr><td style='{TD}'>{s['qty']} × {_link(s['what'], s.get('url'))}"
            f"<div style='{SMALL}'>{html.escape(s['where'])}</div></td>"
            f"<td style='{TD};text-align:right'>{whole(s['cash'])}</td>"
            f"<td style='{TD};text-align:right'><b style='color:#1a7f37'>{signed_whole(s['profit'])}</b></td></tr>"
            for s in plan["steps"])
        days = f"{plan['days_left']} day{'s' if plan['days_left'] != 1 else ''} left"
        parts.append(
            f"<div style='font-weight:bold;margin-top:6px'>Plan: {whole(plan['amount'])} profit by "
            f"{plan['by'].strftime('%b %-d')} <span style='font-weight:normal;color:#777'>({days})</span></div>"
            f"<table style='width:100%;border-collapse:collapse;font-size:14px;margin-top:4px'>"
            f"<tr><th style='{TH}'>Buy</th><th style='{TH};text-align:right'>Cash</th>"
            f"<th style='{TH};text-align:right'>Profit</th></tr>{rows}"
            f"<tr><td style='{TD};font-weight:bold'>Total (selling locally)</td>"
            f"<td style='{TD};text-align:right;font-weight:bold'>{whole(plan['cash'])}</td>"
            f"<td style='{TD};text-align:right;font-weight:bold;color:#1a7f37'>{signed_whole(plan['profit'])}</td></tr>"
            f"</table><div style='{SMALL};margin-top:4px'>On eBay instead, the same buys make about "
            f"{signed_whole(plan['ebay'])}. You can reuse the cash as sales come in. Store-price items only count "
            "if you find them at that price; restocks sell out fast and are often 1 per customer.</div>")

    targets = sheet["targets"]
    if targets:
        rows = []
        for t in targets[:8]:
            extra = (f"Usually {money(t['store_price'])} in stores → {signed_whole(t['profit_local'])} locally, "
                     f"{signed_whole(t['profit_ebay'])} eBay") if t.get("store_price") else ""
            rows.append(f"<tr><td style='{TD}'>{html.escape(t['name'])}"
                        f"{f'<div style={chr(39)}{SMALL}{chr(39)}>{html.escape(extra)}</div>' if extra else ''}</td>"
                        f"<td style='{TD};text-align:right;white-space:nowrap'><b>{whole(t['up_to'])}</b></td>"
                        f"<td style='{TD};text-align:right;white-space:nowrap'>{whole(t['resale'])}</td></tr>")
        where = sheet["cfg"].get("retail_where", "big-box stores")
        parts.append(
            f"<div style='font-weight:bold;margin-top:16px'>Grab these at store price</div>"
            f"<div style='{SMALL}'>{html.escape(where)}. Buy if the shelf price is at or under the first number.</div>"
            f"<table style='width:100%;border-collapse:collapse;font-size:14px;margin-top:4px'>"
            f"<tr><th style='{TH}'>Item</th><th style='{TH};text-align:right'>Buy if ≤</th>"
            f"<th style='{TH};text-align:right'>Resells</th></tr>{''.join(rows)}</table>")

    shops = sheet["shops"]
    limit = sheet["cfg"].get("max_shop_rows", 8)
    parts.append("<div style='font-weight:bold;margin-top:16px'>Best buys at your shops</div>")
    if shops:
        rows = "".join(
            f"<tr><td style='{TD}'>{_link(r['title'], r.get('url'))}"
            f"<div style='{SMALL}'>{html.escape(r['store'].split(' (')[0])} · {money(r['price'])}"
            f"{' · pre-order' if r.get('preorder') else ''}"
            f"{' · ' + html.escape(VERDICT_WORD.get(r['verdict'], '')) + ' flip' if r['verdict'] != 'thin' else ' · small margin'}"
            f"</div></td>"
            f"<td style='{TD};text-align:right;white-space:nowrap'>{whole(r['cost'])}</td>"
            f"<td style='{TD};text-align:right;white-space:nowrap'>{_profit_cell(r['profit_local'], r.get('profit_ebay') or 0)}</td></tr>"
            for r in shops[:limit])
        more = (f"<div style='{SMALL};margin-top:4px'>{len(shops) - limit} more in the attached sheet.</div>"
                if len(shops) > limit else "")
        parts.append(f"<table style='width:100%;border-collapse:collapse;font-size:14px;margin-top:4px'>"
                     f"<tr><th style='{TH}'>Item</th><th style='{TH};text-align:right'>You pay</th>"
                     f"<th style='{TH};text-align:right'>Profit</th></tr>{rows}</table>{more}")
    else:
        parts.append(f"<div style='font-size:14px;margin-top:4px'>Nothing in stock at your shops makes money "
                     f"right now ({sheet['priced']} items priced). Hold your cash for store-price finds.</div>")
    if sheet["preorders"] and plan:
        parts.append(f"<div style='{SMALL};margin-top:6px'>Pre-orders aren't in the plan: they ship on release "
                     "day, which may be after your goal date.</div>")
    parts.append(f"<div style='{SMALL};margin-top:8px'>The full list is attached as buy-sheet.csv. "
                 "Change the goal or store prices in buy_sheet.json on GitHub.</div></div>")
    return "".join(parts)


def _link(text, url):
    t = html.escape(text)
    return f"<a href='{html.escape(url)}' style='color:#0b57d0;text-decoration:none'>{t}</a>" if url else t


# ---------- the attached spreadsheet ----------

def csv_bytes(sheet):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Section", "Item", "Where", "Shelf price", "You pay (tax in)", "Resells for", "Profit selling locally",
                "Profit on eBay", "Worth it up to", "Qty", "Total profit (local)", "Link"])
    plan = sheet["plan"]
    if plan:
        for s in plan["steps"]:
            w.writerow([f"Plan: {whole(plan['amount'])} by {plan['by'].isoformat()}", s["what"], s["where"], "",
                        round(s["each_cost"], 2), "", round(s["each_profit"], 2), round(s["each_ebay"], 2), "",
                        s["qty"], round(s["profit"], 2), s.get("url") or ""])
        w.writerow(["Plan total", "", "", "", round(plan["cash"], 2), "", "", round(plan["ebay"], 2), "", "",
                    round(plan["profit"], 2), ""])
    for t in sheet["targets"]:
        w.writerow(["Store price targets", t["name"], t["where"], t.get("store_price") or "",
                    round(t["cost"], 2) if t.get("cost") else "", round(t["resale"], 2),
                    round(t["profit_local"], 2) if t.get("store_price") else "",
                    round(t["profit_ebay"], 2) if t.get("store_price") else "", round(t["up_to"], 2), "", "", ""])
    for r in sheet["shops"]:
        w.writerow(["Your shops" + (" (pre-order)" if r.get("preorder") else ""), r["title"],
                    r["store"].split(" (")[0], r["price"], round(r["cost"], 2), "",
                    round(r["profit_local"], 2), round(r.get("profit_ebay") or 0, 2), "", "", "", r.get("url") or ""])
    return ("﻿" + out.getvalue()).encode("utf-8")   # the marker makes Excel read accents correctly


def email_parts(alerts=()):
    """(html to add to an email, Resend attachments). Never raises: a broken sheet must not stop an alert."""
    try:
        sheet = build(alerts)
        return html_block(sheet), [{"filename": "buy-sheet.csv",
                                    "content": base64.b64encode(csv_bytes(sheet)).decode()}]
    except Exception as e:
        print(f"  (buy sheet skipped: {e})")
        return "", []


if __name__ == "__main__":
    s = build()
    os.makedirs(os.path.join(HERE, "reports"), exist_ok=True)
    with open(os.path.join(HERE, "reports", "buy-sheet.html"), "w", encoding="utf-8") as fh:
        fh.write(f"<div style='font-family:Arial,sans-serif;font-size:15px;max-width:640px'>{html_block(s)}</div>")
    with open(os.path.join(HERE, "reports", "buy-sheet.csv"), "wb") as fh:
        fh.write(csv_bytes(s))
    if s["plan"]:
        print(f"Plan: {len(s['plan']['steps'])} buys, {whole(s['plan']['profit'])} profit, {whole(s['plan']['cash'])} cash")
    print(f"{len(s['targets'])} store-price targets, {len(s['shops'])} shop buys that make money")
