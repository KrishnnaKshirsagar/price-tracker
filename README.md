# Swiggy Instamart Price Tracker

Automated hourly price tracker for Swiggy Instamart products powered by **Python 3.11+**, **Playwright (Chromium)**, **GitHub Actions**, and **ntfy.sh** push notifications.

## Features

- **Layered price extraction**: Intercepts Swiggy Instamart JSON API responses first, with a DOM selector and `₹` regex fallback.
- **Location-aware**: Grants browser geolocation (`LATITUDE`/`LONGITUDE`) with `en-IN` locale and `Asia/Kolkata` timezone so store-specific pricing and availability match your delivery address.
- **Anti-spam deduplication**: Persists `state/last_price.json` across hourly GitHub Actions runs using `actions/cache/restore@v4` and `actions/cache/save@v4` (no noisy git commits).
- **Failure diagnostics**: Saves `debug/failure.png` on blocks, CAPTCHAs, timeouts, or selector changes and uploads it as a 7-day workflow artifact.
- **Out-of-stock safe**: Logs unavailable items clearly and exits cleanly (`0`) without spamming failure alerts.

---

## Setup Guide

### 1. Keep Your Repository Private

Create this repository as **Private** on GitHub:
- **Privacy**: Keeps workflow logs, debug screenshots, and any accidentally committed test data private.
- **Uninterrupted cron schedule**: GitHub automatically disables scheduled workflows on **public** repositories after 60 days without repository commits; **private** repositories are exempt from this auto-disable rule. *(Note: GitHub Free accounts include 2,000 Actions minutes/month for private repositories—an hourly ~1-minute run uses ~730 minutes/month.)*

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

### 4. Add GitHub Actions Secrets

In your private GitHub repository, go to **Settings -> Secrets and variables -> Actions -> New repository secret** and add:

| Secret Name | Required | Example Value | Description |
| --- | --- | --- | --- |
| `PRODUCT_URL` | Yes | `https://www.swiggy.com/instamart/item/...` | Full Swiggy Instamart product page URL |
| `TARGET_PRICE` | Yes | `150` | Threshold in INR (`₹`); alerts when `price <= TARGET_PRICE` |
| `NTFY_TOPIC` | Yes | `instamart-watch-7k9p2m-x4q8` | Secret ntfy.sh topic name |
| `LATITUDE` | Yes | `12.9716` | Delivery latitude from Google Maps |
| `LONGITUDE` | Yes | `77.5946` | Delivery longitude from Google Maps |
| `NOTIFY_ON_ERROR` | No | `false` | Set to `true` to receive an ntfy alert after consecutive scraping failures |

---

### 5. Run Locally Before Pushing

Test your configuration and selectors on your machine first:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

cp .env.example .env
# Edit .env with your PRODUCT_URL, TARGET_PRICE, NTFY_TOPIC, LATITUDE, and LONGITUDE

python check_price.py
```

If `check_price.py` fails to find the price, inspect `debug/failure.png` and update `PRICE_SELECTORS` at the top of `check_price.py`.

---

### 6. Trigger Your First Manual Run & Inspect Artifacts

1. Push the repository to GitHub (make sure `.env`, `debug/`, and `state/` are untracked via `.gitignore`).
2. Open the **Actions** tab -> **Swiggy Instamart Price Tracker**.
3. Click **Run workflow** (`workflow_dispatch`) -> **Run workflow**.
4. Watch the run logs:
   - On success, `state/last_price.json` is cached for future hourly runs (`0 * * * *`).
   - On failure (e.g., Cloudflare/CAPTCHA block or selector change), download the **`debug-failure-screenshot`** artifact from the workflow summary to inspect `debug/failure.png`.
