# 🚀 LootBazaar — Complete Setup Guide

From zero to a working Telegram shop, step by step. By the end you will have:

```
Customer's Telegram ──► Your bot (on your VPS) ──► PostgreSQL + Redis databases
                              │
                              ├─ CryptoPay / wallet payments (automatic, 10-min invoices)
                              ├─ Product catalog seeded (61 products, −30% prices)
                              ├─ Every sale → DM to you + PDF invoice to the buyer
                              └─ Web admin panel (private, via SSH tunnel)
```

**You need:** a Linux VPS (Ubuntu 22.04/24.04, 1 GB RAM is enough, 2 GB recommended),
a Telegram account, and about 15 minutes. A domain is **optional** (only needed if you
want the web admin panel public over HTTPS — the bot itself works without one).

---

## Step 1 — Create your Telegram bot (2 minutes)

1. Open Telegram, message **[@BotFather](https://t.me/BotFather)** → `/newbot`.
2. Give it a name (e.g. `LootBazaar Shop`) and a username ending in `bot`
   (e.g. `LootBazaarShopBot`).
3. BotFather replies with a **TOKEN** that looks like `123456789:AAxYz...`.
   📋 Copy it — this is your bot's key. **Never share it with anyone.**
   (If it ever leaks: BotFather → `/revoke` → pick the bot → you get a new token.)
4. Get **your own** numeric Telegram ID: message **[@userinfobot](https://t.me/userinfobot)**
   — it replies with your `Id: 987654321`. 📋 Copy that number too.
5. *(Optional)* BotFather → `/setdescription`, `/setuserpic` to make the bot look nice.

## Step 2 — Connect to your VPS and download the shop

```bash
ssh your_user@your-vps-ip
sudo apt update && sudo apt install -y git curl
git clone https://github.com/soni0511sinha-prog/Telegram-shop.git
cd Telegram-shop
```

## Step 3 — One-command install

```bash
./install.sh
```

This script does everything for you:

- installs Docker if it's missing,
- creates `.env` with **strong random passwords** (it prints the admin-panel
  password once — **write it down!**),
- asks you for the **TOKEN** and **OWNER_ID** from Step 1,
- builds and starts 3 services: the **bot**, **PostgreSQL** (database) and **Redis** (cache),
- runs database migrations automatically,
- seeds the starter catalog (Robux, Free Fire diamonds, BGMI UC, Telegram Premium,
  Discord Nitro, Netflix all plans, JioHotstar, SonyLIV, ZEE5, Play Store/Apple/PS Store
  codes, Microsoft 365, Canva Pro, NordVPN, Jio recharges… all at −30%),
- waits until the bot is healthy and prints a summary.

> Prefer non-interactive? `TOKEN=123456:abc OWNER_ID=987654321 ./install.sh`

## Step 4 — Check the bot is alive

```bash
docker compose ps        # bot, db, redis should show "healthy"
docker compose logs -f bot   # live logs (Ctrl+C exits the log view, bot keeps running)
```

Now open Telegram, find your bot, send `/start`. ✅ You should see the LootBazaar
main menu: Shop · Replenish balance · Profile · Redeem promo · Rules ·
Contact admins · My Invoices.

## Step 5 — ⚠️ Replace placeholder stock with REAL codes (must-do before selling!)

The seeded catalog contains placeholder codes like `LB-XXXX-REPLACE-01` so the shop
looks full. **Buyers would receive these fake codes if you sell before replacing them.**

1. Open a tunnel from **your own computer** (the panel is private by design):

   ```bash
   ssh -L 9090:127.0.0.1:9090 your_user@your-vps-ip
   ```

2. In your browser open <http://127.0.0.1:9090> and log in
   (`admin` + the password `install.sh` printed; it's also in `.env` as `ADMIN_PASSWORD`).
3. Go to **Goods** — note each product's **id**. Then go to **Item Values**:
   - delete the rows whose value contains `REPLACE`,
   - click **Add** for each real code you own: set `item_id` to the product's id,
     paste the code in `value`, leave `is_infinity` off.
4. For **manual-delivery items** (Free Fire Diamonds, BGMI UC, Robux top-ups and
   **Jio number recharges**) the buyer DMs you their game UID / Character ID /
   mobile number after buying, and you deliver by hand. For those, add one row with
   `is_infinity = ON` and any text (e.g. `MANUAL-DELIVERY`) so the product is
   always in stock and never runs out.

> You can also manage stock from inside Telegram: bot menu → **Admin menu** →
> catalog management → pick a product → update values.

## Step 6 — Turn on payments (pick one or both)

### Option A — CryptoBot payments ⭐ easiest, fully automatic

1. In Telegram open **[@send](https://t.me/send)** (CryptoBot) → **Crypto Pay** → **Create app**.
2. Copy the API token it shows you.
3. On the VPS edit `.env`: set `CRYPTO_PAY_TOKEN=paste-your-token`.
4. Restart: `docker compose up -d`

Buyers get a payment invoice that **expires in 10 minutes**; when they pay, the bot
credits the balance automatically. No manual work for you, ever.

### Option B — Direct wallet payments to YOUR address (auto-detected)

The buyer sends crypto to **your** wallet; the bot quotes an exact amount (with a
unique suffix), watches the blockchain, and credits automatically within the
10-minute window (`WALLET_PAYMENT_TIME=600`).

1. Create a Tron (TRC20) wallet (e.g. TronLink) and copy your **USDT-TRC20** address.
2. In `.env` set **both**:
   - `USDT_TRC20_ADDRESS=TY...your address...`
   - `USDT_RATE=83` (≈ how many ₹ 1 USDT is worth — update it when the rate moves a lot)
3. *(Optional)* Get a free API key at tronweb.network → `TRONGRID_API_KEY=...`
   (raises detection limits; works without it too).
4. Restart: `docker compose up -d`

⚠️ A coin appears for buyers **only when both its address and rate are set**.
⚠️ Pay attention to the network: TRC20 address ≠ ERC20/BEP20. Sending on the wrong
network means the bot can't see it and the money is stuck.

### Limits & currency (in `.env`)

`PAY_CURRENCY=INR` · `MIN_AMOUNT=10` (min top-up ₹) · `MAX_AMOUNT=10000` ·
`PAYMENT_TIME=600` (CryptoBot invoice lifetime, seconds).

## Step 7 — Test the whole flow like a customer ✅

1. In the bot: **Redeem promo** → enter `LAUNCH30` → +₹30 free balance (great for testing).
2. **Shop** → pick a cheap product you stocked with a real code in Step 5 → **Buy**.
3. Verify all four things happen:
   - ✔ the code is delivered in the chat,
   - ✔ a **🧾 invoice PDF** arrives as a document (proof of payment, with the code inside),
   - ✔ **you get a Telegram DM** about the sale (buyer, item, total),
   - ✔ the receipt shows your name/@username under "Contact admins".
4. Menu → **My Invoices** → tap the invoice → the same PDF is sent again. 🎉

## Step 8 — Make it yours (optional polish, edit `.env` then `docker compose up -d`)

| Setting | What it does |
|---|---|
| `SHOP_NAME=LootBazaar` | Shop brand shown everywhere (menus, invoices) |
| `CHANNEL_URL=@yourchannel` | Adds a "Channel" button to the main menu |
| `CHANNEL_ID=-100...` | Forces buyers to subscribe to your channel before using the bot |
| `HELPER_ID=123456789` | Support account: gets sale DMs too and a "Support" button |
| `BOT_LOCALE=en` | `ru` or `en` interface language |
| `RULES=...` | Your shop rules text on the Rules screen |
| `REFERRAL_PERCENT=5` | Referral commission % on top-ups (0 = off) |

For a public **HTTPS** web panel (optional): copy `deploy/nginx.conf.example` to your
nginx server config, point a domain at the VPS, get a certificate with
`sudo certbot --nginx`, and proxy to `127.0.0.1:9090`. The bot refuses to run with
default admin passwords when the panel is exposed — `install.sh` already generated
strong ones into `.env`.

## Step 9 — Everyday operations

```bash
docker compose logs -f bot        # watch logs
docker compose restart bot        # restart only the bot
docker compose down               # stop everything (data is kept)
docker compose up -d              # start everything again

# Update to the newest code (migrations run automatically on start):
git pull && docker compose up -d --build

# Refresh prices if official prices change (MRP = official price, sale = −30%):
docker compose exec bot python -m bot.seed --update-prices

# Backup the database (save the file somewhere safe, repeat regularly):
docker compose exec db pg_dump -U shop_user telegram_shop > backup-$(date +%F).sql
```

Useful shortcuts exist in the `Makefile`: `make logs`, `make ps`, `make seed`, `make down`.

**Firewall:** if you enabled `ufw`, allow SSH (`sudo ufw allow OpenSSH`). The admin
panel binds to `127.0.0.1` only — it's never public unless you set up nginx in Step 8.

---

## 📖 How selling works day-to-day

- **Instant items** (gift cards, Netflix/OTT codes, Robux codes…): buyer pays from
  balance → code delivered in chat → **invoice PDF sent automatically** → you get a DM.
- **Manual items** (Free Fire diamonds, BGMI UC, Robux top-up by ID, **Jio recharge by
  number**): buyer buys → taps **Contact admins** on the receipt → DMs you their
  UID / Character ID / Jio number → you top up/recharge manually. Your sale DM says
  "manual delivery" so you know to ask for it.
- **Invoices:** every purchase creates an invoice (stored in the database). Buyers
  re-download any past invoice as PDF from **Menu → My Invoices**. The PDF shows the
  shop name, invoice number (`LB-000123`), date, buyer, items, delivered codes,
  total paid and payment status.
- **Broadcasts:** Admin menu → Broadcast → write your message → **Preview** → Send.
  Only confirmed sends go out.

## 🛠️ Troubleshooting

| Symptom | Fix |
|---|---|
| Bot doesn't answer `/start` | `docker compose logs -f bot` — look for the error. Usually wrong `TOKEN` or missing `OWNER_ID` in `.env`. Fix, then `docker compose up -d`. |
| Log says `401 Unauthorized` | Token is wrong/revoked. Copy a fresh one from BotFather (or `/revoke` and use the new). |
| Log says `409 Conflict: terminated by other getUpdates` | Another copy of the bot with the same token is running somewhere (old VPS/local run). Stop it — only one instance may poll a token. |
| Database/Redis connection errors | In Docker, `.env` must keep `POSTGRES_HOST=localhost` (compose overrides it to `db` for the bot) and `REDIS_PASSWORD` must match (leave the generated one). Check `docker compose ps` — db/redis must be healthy. |
| Payment buttons don't appear for buyers | Crypto: `CRYPTO_PAY_TOKEN` empty. Wallet: address **and** rate must both be set. Edit `.env` → `docker compose up -d`. |
| Buyer paid wallet but no credit | Payment must be the **exact** quoted amount, on the right network, within **10 minutes**. Check bot logs around that time; wrong-network deposits can't be auto-detected. |
| Web panel won't load | It's loopback-only by design. Use the SSH tunnel from Step 5. Login: `admin` + `ADMIN_PASSWORD` from `.env`. |
| Catalog is empty in the bot | First boot must have `SEED_CATALOG=1`. Or run `docker compose exec bot python -m bot.seed`, then restart the bot. |
| I ran `git pull` but nothing changed | Rebuild: `docker compose up -d --build` (a plain restart keeps the old image). |
| Bot token leaked / posted somewhere | BotFather → `/revoke`. Never commit `.env` to GitHub; keep it `chmod 600`. |

## 🔒 Security checklist

- [ ] `.env` permissions `600`, never shared/committed (`install.sh` does this).
- [ ] Strong `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `ADMIN_PASSWORD`, `SECRET_KEY`
      (generated by `install.sh`; the bot refuses known defaults when exposed).
- [ ] Regular database backups copied **off** the server (Step 9 command).
- [ ] Only stock real codes (Step 5) before opening the shop.
- [ ] Keep the shop updated: `git pull && docker compose up -d --build`.
- [ ] Only `OWNER_ID` (and admins you create) should have admin powers — check the
      **Admins/Roles** screens; sale DMs go to all admins + `HELPER_ID`.

## 🖥️ Alternative: manual install without Docker (advanced)

```bash
sudo apt install -y python3.11 python3.11-venv postgresql redis-server git
sudo -u postgres psql -c "CREATE USER shop_user WITH PASSWORD 'strong-password';" \
                      -c "CREATE DATABASE telegram_shop OWNER shop_user;"
git clone https://github.com/soni0511sinha-prog/Telegram-shop.git && cd Telegram-shop
cp .env.example .env   # fill TOKEN, OWNER_ID, POSTGRES_PASSWORD; keep POSTGRES_HOST=localhost
python3.11 -m venv venv && venv/bin/pip install -r requirements.txt
venv/bin/alembic upgrade head
venv/bin/python -m bot.seed
venv/bin/python run.py
```

To run it as a background service, adapt `deploy/lootbazaar.service`:
`ExecStart=/path/to/Telegram-shop/venv/bin/python run.py` with
`WorkingDirectory=/path/to/Telegram-shop`, then
`sudo systemctl daemon-reload && sudo systemctl enable --now lootbazaar`.

---

That's it — `/start` your bot, stock real codes, enable payments, and you're selling. 🛍️
Questions about features (broadcasts, promos, referrals, roles)? See [README.md](README.md).
