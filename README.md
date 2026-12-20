# 📈 Stock Order Bot

A free, open-source bot that watches **NSE company filings** and sends you a **Telegram alert when a small company reports a big order**, for example a ₹400 cr company winning a ₹300 cr order.

- 🔴 **Live alert**: the order was filed during market hours (Mon–Fri, 9:15–3:30 IST).
- 🟡 **After-hours alert**: the order was filed after the close, at night or on a weekend.
- 📋 **Evening summary (~9 PM IST)**: every order filing seen that day, biggest first, so you also see the near-misses.

It runs on **GitHub Actions (free for public repos)**. No paid APIs.

> For personal use only. This is information, not investment advice. Always open the filing yourself before acting.

---

## ⚙️ How it works

1. Every 5 minutes in market hours (15 min in the evening, 30 min at night and on weekends) it reads NSE's list of company announcements (main board + SME).
2. It keeps only filings about **orders/contracts** (NSE's "Bagging/Receiving of orders/contracts" category, plus order wins filed as general updates). Tax, GST and court "orders" are skipped.
3. It reads the **order value** from NSE's own short summary of the filing.
4. It looks up the company's **market cap** from NSE's daily market-cap file.
5. If **market cap ≤ ₹5,000 cr** and **order ≥ 25% of market cap**, you get an alert.
6. Every order filing is saved in `data/orders.csv`. After a few weeks this log shows whether the idea actually works.

## 🔧 Change the rules

Edit `config.yaml` in the repo (pencil icon → Commit). For example:

| Setting | Default | Meaning |
|---|---|---|
| `small_cap_max_cr` | 5000 | Largest market cap (₹ cr) that counts as "small" |
| `min_order_pct_of_mcap` | 25 | Order must be at least this % of market cap |
| `nse_boards` | equities, sme | Main board and/or NSE SME |
| `digest_hour_ist` | 21 | Hour of the evening summary |
| `usd_inr` | 88 | **Assumed** fixed rate for orders in dollars |

## 🔑 Setup (one time)

These two secrets must exist under Repo → **Settings** → **Secrets and variables** → **Actions** (in this repo they are already set from the old Startup Idea Bot):

| Name | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | your bot token from @BotFather |
| `TELEGRAM_CHAT_ID` | your Telegram chat ID |

Then: **Actions** tab → **Stock order alerts** → **Run workflow**. You should get "✅ Stock Order Bot is live" on Telegram.

## ⚠️ Known limits

- **NSE only for now.** BSE blocks requests from cloud servers, so BSE-only companies are not covered yet.
- GitHub can start scheduled runs **a few minutes late** (sometimes more) at busy times.
- The order value comes from NSE's short summary. If the bot can't read it, the evening summary shows "?". Open the filing to check.
- Market caps are from the **previous trading day's close**.
- NSE holidays are not tracked. A weekday filing during a holiday shows as "live".
