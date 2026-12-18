# Swiggy Instamart Price Tracker

Automated hourly multi-product price tracker for Swiggy Instamart powered by **Python 3.11+**, **Playwright (Chromium)**, **GitHub Actions**, and **ntfy.sh** push notifications.

## Features

- **Multi-product tracking in one run**: Monitor as many Swiggy Instamart URLs as you want (via `products.json` or a single `PRODUCTS_JSON` secret), reusing one headless browser session with per-product alert deduplication.
- **Layered price extraction**: Intercepts Swiggy Instamart JSON API responses first, with a DOM selector and `₹` regex fallback.
- **Location-aware**: Grants browser geolocation (`LATITUDE`/`LONGITUDE`) with `en-IN` locale and `Asia/Kolkata` timezone so store-specific pricing and availability match your delivery address.
- **Anti-spam deduplication**: Persists per-product prices in `state/last_price.json` across hourly GitHub Actions runs using `actions/cache/restore@v4` and `actions/cache/save@v4` (no noisy git commits).
- **Failure diagnostics**: Saves screenshots in `debug/` (`failure.png` / `failure_<n>.png`) on blocks, CAPTCHAs, timeouts, or selector changes and uploads them as a 7-day workflow artifact.
- **Out-of-stock safe**: Logs unavailable items clearly and continues checking the rest of your list without spamming failure alerts.

---

## Setup Guide

### 1. Keep Your Repository Private

Create/keep this repository as **Private** on GitHub:
- **Privacy**: Protects your `products.json`, workflow logs, and debug screenshots.
- **Uninterrupted cron schedule**: GitHub automatically disables scheduled workflows on **public** repositories after 60 days without repository commits; **private** repositories are exempt from this auto-disable rule. *(Note: GitHub Free accounts include 2,000 Actions minutes/month for private repositories—running every 30 minutes from 7:00 AM to 11:00 PM IST is 33 runs/day, or ~990 runs/month.)*

---

### 2. Install ntfy and Pick a Secret Topic

1. Install the **ntfy** app on [Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy) or [iOS](https://apps.apple.com/app/ntfy/id1625396347) (or use the web client at `https://ntfy.sh`).
2. Tap **+** to subscribe to a new topic on `https://ntfy.sh`.
3. Choose a **hard-to-guess secret topic name** (anyone who knows the topic name can read/post to it), for example:
   ```text
   instamart-watch-7k9p2m-x4q8
   ```
4. Use **only the topic name** (not the full URL) for `NTFY_TOPIC`.

---

### 3. Find Your Exact `LATITUDE` and `LONGITUDE` from Google Maps

Swiggy Instamart pricing and stock depend on your exact dark store / delivery coordinates:

1. Open [Google Maps](https://maps.google.com) and drop a pin at your delivery building.
2. **Right-click** the pin (or tap and hold on mobile).
3. Click the coordinates shown at the top of the menu (e.g., `12.971598, 77.594566`) to copy them.
4. The first number is `LATITUDE`, and the second number is `LONGITUDE`.

---

### 4. Configure GitHub Secrets & Tracked Products

#### Step 4a: Add your base GitHub Actions Secrets

In your private GitHub repository, go to **Settings -> Secrets and variables -> Actions -> New repository secret** and add:

| Secret Name | Required | Example Value | Description |
| --- | --- | --- | --- |
| `NTFY_TOPIC` | Yes | `instamart-watch-7k9p2m-x4q8` | Secret ntfy.sh topic name |
| `LATITUDE` | Yes | `12.9716` | Delivery latitude from Google Maps |
| `LONGITUDE` | Yes | `77.5946` | Delivery longitude from Google Maps |
| `NOTIFY_ON_ERROR` | No | `false` | Set to `true` to receive an ntfy alert after consecutive failed runs |

#### Step 4b: Enable workflow write permissions (needed for the Add Product Action)

Go to **Settings -> Actions -> General -> Workflow permissions**, select **Read and write permissions**, and click **Save**. This lets the **Manage Tracked Products** workflow commit `products.json` updates and trigger an immediate price check.

#### Step 4c: Add products & target prices (easiest: GitHub Actions UI form!)

- **Option A — Use the "Manage Tracked Products" GitHub Action (Recommended)**
  1. Open the **Actions** tab -> **Manage Tracked Products** -> **Run workflow**.
  2. Fill in:
     - **Action**: `add-or-update` (or `remove`)
     - **Product URL**: full Swiggy Instamart link
     - **Target price**: amount in INR (`₹`), e.g. `150`
     - **Product label** *(optional)*: e.g. `Amul Gold Milk 1L`
     - **Trigger an immediate price check**: checked (`true`)
  3. Click **Run workflow**. It creates/updates `products.json`, commits it, and triggers `Swiggy Instamart Price Tracker` right away—and the hourly cron checks all entries in `products.json`.

- **Option B — Edit `products.json` directly**
  Copy [products.example.json](products.example.json) to `products.json` in your private repo and edit the JSON list anytime.

- **Option C — Store everything in a `PRODUCTS_JSON` secret (or `PRODUCT_URL` + `TARGET_PRICE`)**
  If you prefer keeping URLs out of `products.json`, add a `PRODUCTS_JSON` secret (e.g. `[{"name":"Milk","url":"https://...","target_price":65}]`). (`PRODUCTS_JSON` overrides `products.json` if set.)

---

### 5. Run Locally Before Pushing

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

cp .env.example .env
# Edit .env (or create products.json from products.example.json)

python check_price.py
```

If `check_price.py` fails to find a price, inspect `debug/failure.png` and update `PRICE_SELECTORS` at the top of `check_price.py`.

---

### 6. Trigger Your First Manual Run & Inspect Artifacts

1. Push changes to GitHub (`.env`, `debug/`, and `state/` are ignored via `.gitignore`).
2. Open the **Actions** tab -> **Swiggy Instamart Price Tracker**.
3. Click **Run workflow** (`workflow_dispatch`) -> **Run workflow**.
4. Inspect the run logs:
   - On success, `state/last_price.json` is cached for future scheduled runs (every 30 minutes at `:07` and `:37` IST from 7:07 AM to 11:07 PM IST; off-peak minutes reduce GitHub Actions cron delays).
   - On failure, download the **`debug-failure-screenshots`** artifact from the workflow summary to inspect `debug/`.
