# Pokémon Stock Watcher (Montreal)

Checks Montreal-area and Canadian card shops about every 5 minutes. It sends you an alert when a sealed Pokémon product you care about is **newly listed** or **back in stock**. It ignores single cards, graded cards, supplies and box-break spots. It also catches **Flowing Fists prerelease tickets** at Face to Face Games Montreal.

Shops watched (edit `config.json` to change):

| Shop | Where |
|---|---|
| Card Brawlers | Montreal (514-495-7758) |
| Face to Face Games | Montreal store + online |
| CardChasers | Laval, 1712 boul. des Laurentides |
| Rémi Card Trader | Saint-Hubert, 1400 boul. Édouard |
| 401 Games | Online, ships to Montreal |
| Poké Jeux | Online, Québec |

Products watched: 30th Celebration, Flowing Fists, Pokémon Day 2027, Wonderful Waters, Mega Greninja, Delta Reign, Ascended Heroes, Perfect Order, Prismatic Evolutions, 151, and any Ultra/Super Premium Collection.

Every alert shows the **price**, any **purchase limit** (e.g. "Limit 1 per customer"), whether it's a **pre-order**, and one-click **eBay sold** and **PriceCharting** links, so you can see what it actually resells for before you buy.

Big chains (Walmart, Costco, EB Games, Best Buy, Pokémon Center) block this kind of tool, so the free **Pokewatch Canada** Discord covers those (Step 1).

---

## Setup — about 20 minutes, all free

### Step 1 — Join Pokewatch Canada (covers the big chains)

1. Open Discord (desktop app or discord.com in a browser) and sign in.
2. Go to https://discord.com/servers/pokewatch-canada-1505665005272432660 and click **Join**.
3. In the server, right-click the alert channels you care about → **Notification Settings → All Messages**.

### Step 2 — Make a place for your alerts

**A. Discord (recommended — alerts show up next to Pokewatch)**

1. In Discord, click the **+** at the bottom of the server list → **Create My Own → For me and my friends**. Name it `Poke Alerts`.
2. Hover over the `#general` channel → click the ⚙️ gear → **Integrations → Webhooks → New Webhook**.
3. Click **Copy Webhook URL**. Keep it handy for Step 3. Treat it like a password.

**B. Email (optional, also free)**

1. Sign up at https://resend.com **using the Gmail address you want alerts sent to**. On the free plan, Resend only sends to the address you signed up with.
2. Go to **API Keys → Create API Key** and copy it (it starts with `re_`).

**C. Browser pop-ups (optional)**: open https://ntfy.sh/app, click **Subscribe to topic**, and make up a long random topic name, like `tyler-poke-8f3k2q9x`. Allow notifications.

### Step 3 — Put the watcher on GitHub (runs 24/7, your computer can be off)

1. Make a free account at https://github.com.
2. Click **+ → New repository**. Name it `pokemon-watcher`, choose **Public** (public repos get unlimited free run time; your secrets stay hidden), and click **Create repository**.
3. Click **uploading an existing file**. Drag in `watcher.py`, `config.json` and `README.md`, then click **Commit changes**.
4. Click **Add file → Create new file**. For the name, type exactly `.github/workflows/watch.yml` (the slashes create the folders). Open `watch.yml` from this folder in Notepad, copy everything, paste it in, and click **Commit changes**. This file is what makes it run every 5 minutes.
5. Go to **Settings → Secrets and variables → Actions → New repository secret** and add the ones you set up:

   | Name | Value |
   |---|---|
   | `DISCORD_WEBHOOK_URL` | the webhook URL from Step 2A |
   | `RESEND_API_KEY` | the `re_...` key from Step 2B |
   | `ALERT_EMAIL` | the Gmail you signed up to Resend with |
   | `NTFY_TOPIC` | your ntfy topic name from Step 2C |

6. Go to the **Actions** tab. If asked, click **I understand my workflows, go ahead and enable them**.
7. Click **Pokemon stock watcher → Run workflow**, choose **test-alert**, and click **Run workflow**. You should get a test message within a minute.
8. Run it once more with **check**. You'll get a "Watcher is live" message listing what's in stock right now. After that, you only hear about changes. It now runs by itself every ~5 minutes.

---

## Changing what it watches

On GitHub, open `config.json` → click the ✏️ pencil → edit → **Commit changes**.

- **keywords**: product names to watch. Case and accents don't matter. Add French names too if you want French product (e.g. a set's French name).
- **exclude_words**: anything you never want alerts for, e.g. `"Japanese"` or `"French"`.
- **max_tabs**: the most products it opens at once on your computer.
- **open_ebay_sold_tab**: `true` also opens the eBay sold listings next to each product.
- **stores**: add any other shop built on Shopify. To check whether a shop works, add `/products.json` to the end of its web address. If you see a page of data, it works.

## Auto-open product pages on your computer

When the watcher runs on your computer, it can open the product page in your browser (and beep) the moment something is new or back in stock. You're then one click from checkout.

1. **Install Python** from https://www.python.org/downloads/. During the install, tick **Add python.exe to PATH**.
2. **Try it:** double-click `start-watching.bat`. A window opens and checks every 2 minutes. The first check only learns what's in stock now. After that, anything new or restocked opens in a tab.
3. **Start it automatically when you turn on your computer:** double-click `turn-on-autostart.bat` once. From then on, about 45 seconds after you sign in, it starts minimized on your taskbar. Right away it opens a tab for everything that came in or restocked since it last ran, then keeps watching.
4. To stop it starting by itself, double-click `turn-off-autostart.bat`. To stop it right now, close the "Pokemon Stock Watcher" window.

Notes:
- Next to each product it also opens the **eBay sold listings** for it, so you can see the resale price right away. To turn that off, set `open_ebay_sold_tab` to `false` in `config.json`.
- It opens up to 20 products at once. Change `max_tabs` in `config.json` if you want more or fewer.
- It can only open things that are still in stock when your computer is on. If something came in and sold out while your computer was off, the cloud watcher (Step 3) still alerts you on Discord or email.
- The computer copy and the GitHub copy each keep their own memory, so they don't interfere with each other.

**Just want a quick look?** Double-click `check-shops-now.bat` to list everything that matches and whether it's in stock. It opens nothing and sends no alerts.

## Flipping for profit — read this

- **Check sold prices, not asking prices.** The eBay link shows *sold* listings, newest first. Asking prices on unsold listings are often much higher than what things actually sell for.
- **Count all your costs:** QC sales tax (14.975%) on what you buy, eBay fees (roughly 13% of the sale), shipping and supplies. Your profit tracker sheet adds all of this up for you.
- **Respect purchase limits.** Shops cancel orders over the limit, and some (Rémi Card Trader's pre-order policy, for example) say they may cancel orders they think are for resale. Getting banned from a local shop costs you more than one box is worth.
- **Prices drop after release.** Many products sell above retail for the first few weeks, then fall when reprints arrive. Flipping quickly is usually safer than holding.
- **Taxes:** buying and reselling for profit regularly counts as business income in Canada, so keep your tracker up to date for tax time.

## Good to know

- **Timing:** GitHub runs it about every 5 minutes, sometimes later at busy times. For big online drops, the Pokewatch Discord will be faster.
- **Alert types:** 🟢 *New listing* (includes pre-orders opening) · 🟡 *Back in stock* · 🔵 a shop has been unreachable for ~2 hours.
- **In-store stock:** when a local shop's website suddenly lists stock, it usually means a shipment just arrived. Call or go early. Ask shops which day their deliveries come in.
- **If GitHub emails you that the schedule was turned off** (it does this for repos with no activity in 60 days), open the Actions tab and click **Enable workflow**.
- `state.json` is created automatically; it's the watcher's memory of what it has already seen. Don't edit it.
