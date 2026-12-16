# Collectibles Watcher: One Piece, Pop Mart, retiring LEGO

An add-on to the Pokémon watcher in this repo. Same alert channels (email, Discord, ntfy), same
profit math, its own files, so it never touches `watcher.py`, `config.json` or `state.json`.

| Notifier | Shops it watches | Price check |
|---|---|---|
| 🏴‍☠️ **One Piece** (sealed only) | Card Brawlers, Face to Face, CardChasers, 401 Games, Rémi Card Trader | TCGplayer market price → profit after tax, eBay fees and shipping, like the Pokémon alerts. Finds the newest sets and pre-orders by itself. Emails only 🔥 Great flip / ✅ Worth it. |
| 🧸 **Pop Mart** (Labubu / The Monsters, Skullpanda, Crybaby, Hirono, Twinkle Twinkle) | Tiny Boxes (Canada) | None free exists: every hot drop is emailed with eBay sold and StockX links. |
| 🧱 **Retiring LEGO** (119 sets retiring at the end of 2026) | Card Brawlers, Mastermind Toys | 10 sets have BrickEconomy values ("sell now" and "hold 2 years" profit). The rest alert when 20%+ off the shop's regular price. Checked hourly. |

Each notifier's `alert_only_for` in `collectibles_config.json` decides which verdicts get emailed; set it to
`["all"]` to get everything. The first run sends one "watcher is live" email per notifier.

## The optimal-buy check

Every alert starts with a verdict: 🟢 **Optimal buy** (with how many to buy), 🟡 **Good buy**, 🟠 **Risky buy**,
🔴 **Pass** or ⚪ **Can't verify**, plus a score out of 100 and the reasons:

- **Profit** after Québec tax, eBay fees and shipping (TCGplayer for One Piece, BrickEconomy or eBay for LEGO, eBay for Pop Mart).
- **Cheapest place:** whether another of your shops has it cheaper right now.
- **Price trend:** the watcher saves TCGplayer prices every day, so after a week alerts show if the market is rising or falling.
- **Undercutting:** whether TCGplayer's lowest listing is well under the average sale.
- **Release timing:** pre-orders and sets in their first month usually keep dropping; old sets dry up.
- **Demand:** how fast the item sold out the last time it was in stock at that shop, and how often it restocks.
- **Category risk:** hype items (Pop Mart) crash fastest; LEGO the slowest.

🔴 Pass items are never emailed. Each item also shows its photo and a plan for when to sell.

## "What to buy right now" sheet (in every email)

Every alert email, Pokémon and collectibles alike, ends with a buy sheet, and the same list comes attached as
`buy-sheet.csv` (opens in Numbers, Excel or Google Sheets). It has three parts:

- **Plan**: what to buy, how many, the cash it takes and the profit, to reach your goal ($1,200 by Jan 15).
- **Grab these at store price**: 30th Celebration products and the most to pay for each at Walmart, Costco,
  EB Games, Best Buy and others, worked out from the live resale price.
- **Best buys at your shops**: everything in stock that makes money after tax, cheapest shop first.

The "Opportunity scan" workflow re-prices every shop each hour (`reports/scan.md`, `reports/buy-sheet.html`).
Change the goal, the targets or the usual store prices in `buy_sheet.json`.

## Optional: eBay prices (free, about 10 minutes)

Without this, Pop Mart alerts say ⚪ Can't verify. With it, Pop Mart, LEGO sets with no saved value, and Japanese
One Piece boxes get priced from current eBay.ca listings.

1. Go to developer.ebay.com, sign in with your eBay account and join the Developers Program (free).
2. Under **Application Keys**, create a **Production** keyset. If eBay asks about marketplace account deletion
   notifications, choose that you're exempt because the app doesn't store eBay user data.
3. Copy the **App ID (Client ID)** and **Cert ID (Client Secret)**.
4. In this repo: **Settings → Secrets and variables → Actions → New repository secret**. Add `EBAY_CLIENT_ID` and
   `EBAY_CLIENT_SECRET`.

## Sample emails

Push any commit with `[preview]` in its message, or run the workflow by hand with mode `preview`, to get sample
emails built from what's in stock right now.

## Put it on GitHub (about 2 minutes, on a computer)

1. Open your repo `tylerjams26-dev/Pokemon-watcher` on github.com.
2. **Add file → Upload files**, drop in `collectibles_watcher.py`, `collectibles_config.json`,
   `COLLECTIBLES.md` and `start-collectibles-watcher.bat`, then **Commit changes**.
3. **Add file → Create new file**. Name it `.github/workflows/collectibles.yml` (typing the `/` makes the
   folders), paste in the contents of `collectibles.yml`, then **Commit changes**.
4. Go to **Actions → Collectibles watcher → Run workflow**, pick `test-alert`, run it. You should get a
   test email. Then run it once with `check`: you'll get one "watcher is live" email per notifier.

Nothing else to set up: it uses the same secrets as the Pokémon watcher, and it runs automatically right
after every Pokémon watcher run (plus a backup timer twice an hour).

## On your own computer (auto-open tabs)

Copy `collectibles_watcher.py`, `collectibles_config.json` and `start-collectibles-watcher.bat` into your
`poke-watcher` folder. Double-click the `.bat` to start it. To start it with Windows, press Win+R, type
`shell:startup`, and put a shortcut to the `.bat` in that folder.

## Changing what it watches

Everything is in `collectibles_config.json`:
- Turn a notifier off: `"enabled": false`.
- One Piece: add a shop under `stores`. New sets are found automatically (`auto_search_newest_sets`).
- Pop Mart: `hot_words` decides what alerts you; set `only_hot` to `false` for every Pop Mart item.
- LEGO: add a set to `sets` as `{"number": "12345", "name": "Name"}` to watch it for discounts, or add
  `value_usd` / `two_year_usd` from BrickEconomy to get profit estimates. `min_discount_pct` sets the bar (20%).

Run one notifier by hand: Actions → Run workflow → `only`: `one_piece` (or `pop_mart`, `lego_retiring`).
