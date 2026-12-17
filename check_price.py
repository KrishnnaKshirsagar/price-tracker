"""Swiggy Instamart hourly multi-product price tracker using Playwright and ntfy.sh.

Supports tracking one or many products configured via:
  1. PRODUCTS_JSON environment variable / GitHub Secret (JSON array)
  2. products.json file (or path in PRODUCTS_FILE env var)
  3. Single-product PRODUCT_URL + TARGET_PRICE environment variables

Launches headless Chromium once per run with Indian locale, timezone, and
delivery geolocation, extracts prices via a layered strategy (network JSON
interception -> DOM selector/regex fallback), deduplicates alerts per product
in state/last_price.json, and sends ntfy.sh notifications on price drops.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import sys
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
logger = logging.getLogger("instamart_price_tracker")

# ---------------------------------------------------------------------------
# Tunable constants (update CSS selectors here if Swiggy updates its UI)
# ---------------------------------------------------------------------------

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
VIEWPORT = {"width": 1366, "height": 768}

# Ordered list of CSS selectors for Swiggy Instamart's selling/offer price.
# How to update if Swiggy changes its UI:
#   1. Open the product URL in Chrome DevTools -> Inspect the selling price
#      (NOT the crossed-out MRP).
#   2. Copy a stable `data-testid`, `aria-label`, or parent container selector
#      and add it to the top of PRICE_SELECTORS.
PRICE_SELECTORS: tuple[str, ...] = (
    '[data-testid="item-offer-price"]',
    '[data-testid="item-price"]',
    '[data-testid*="offer-price"]',
    '[data-testid*="selling-price"]',
    '[data-testid*="item-price"]',
    '[data-testid="pdp-price"]',
    'main [class*="OfferPrice"]',
    'main [class*="SellingPrice"]',
    'main [class*="offerPrice"]',
)

# Phrases indicating an item is out of stock or unavailable at the coordinates.
OOS_PHRASES: tuple[str, ...] = (
    "currently unavailable",
    "out of stock",
    "sold out",
    "currently out of stock",
    "item not available",
    "not deliverable",
    "unavailable at your location",
)

# Phrases/markers indicating anti-bot block, CAPTCHA, or interstitial challenge.
BLOCK_PHRASES: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "verify you are human",
    "access denied",
    "enable javascript and cookies",
    "cf-browser-verification",
    "unusual traffic",
    "pardon our interruption",
)

# Regex matching INR prices like "₹199", "₹ 1,299.50", "Rs. 99", "INR 450".
INR_PRICE_REGEX = re.compile(
    r"(?:₹|Rs\.?|INR)\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)"
)

# Standalone numeric price (used only inside explicit CSS price selectors where
# the currency symbol may be rendered via SVG/CSS instead of text).
PLAIN_NUMBER_REGEX = re.compile(
    r"^\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)\s*$"
)

# Priority order of JSON keys representing the actual selling price.
JSON_PRICE_KEYS: tuple[str, ...] = (
    "sale_price",
    "salePrice",
    "maxSaverPrice",
    "flashSalePriceDetails",
    "offer_price_in_paise",
    "offerPriceInPaise",
    "offer_price",
    "offerPrice",
    "final_price",
    "finalPrice",
    "selling_price",
    "sellingPrice",
    "discount_price",
    "discountPrice",
    "store_price",
    "storePrice",
    "price_in_paise",
    "price",
    "mrp",
)

JSON_ID_KEYS: tuple[str, ...] = (
    "product_id",
    "productId",
    "item_id",
    "itemId",
    "variation_id",
    "variationId",
    "spin_id",
    "spinId",
    "sku_id",
    "skuId",
    "id",
)

JSON_NAME_KEYS: tuple[str, ...] = (
    "display_name",
    "displayName",
    "product_name",
    "productName",
    "item_name",
    "itemName",
    "name",
    "title",
)


class ConfigError(ValueError):
    """Raised when required environment variables or product lists are invalid."""


class ScrapeError(RuntimeError):
    """Raised when scraping fails due to blocks, timeouts, or missing price."""


@dataclass(frozen=True)
class ProductTarget:
    """Single product URL and target INR price threshold to monitor."""

    url: str
    target_price: float
    name: str | None = None


@dataclass(frozen=True)
class Config:
    """Validated runtime configuration loaded from environment/files."""

    products: tuple[ProductTarget, ...]
    ntfy_topic: str
    latitude: float
    longitude: float
    notify_on_error: bool = False
    error_notify_threshold: int = 2
    proxy_url: str | None = None
    state_file: Path = Path("state/last_price.json")
    debug_dir: Path = Path("debug")


@dataclass
class PriceResult:
    """Structured result from scraping a Swiggy Instamart product page."""

    price: float | None
    in_stock: bool = True
    source: str = ""
    product_name: str | None = None


def format_inr(amount: float) -> str:
    """Format a float INR amount cleanly (e.g., 120 instead of 120.00 when whole)."""
    return f"{amount:.0f}" if amount.is_integer() else f"{amount:.2f}"


def load_dotenv_if_present(dotenv_path: Path = Path(".env")) -> None:
    """Load key=value pairs from a local .env file without overriding os.environ."""
    if not dotenv_path.is_file():
        return

    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or raw.strip() == "":
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"Invalid boolean value '{raw}'. Use 'true' or 'false'.")


def _parse_float(
    name: str,
    raw: Any,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if raw is None or (isinstance(raw, str) and raw.strip() == "") or isinstance(raw, bool):
        raise ValueError(f"{name} is required.")
    try:
        val = float(raw.strip() if isinstance(raw, str) else raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a valid number, got '{raw}'.") from exc
    if not math.isfinite(val):
        raise ValueError(f"{name} must be a finite number.")
    if strictly_positive and val <= 0:
        raise ValueError(f"{name} must be greater than 0, got {val}.")
    if min_val is not None and val < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {val}.")
    if max_val is not None and val > max_val:
        raise ValueError(f"{name} must be <= {max_val}, got {val}.")
    return val


def _validate_http_url(name: str, raw_url: Any) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError(f"{name} is required.")
    url = raw_url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{name} must be a valid http(s) URL, got '{url}'.")
    return url


def _parse_products_payload(raw_data: Any, source_label: str) -> list[ProductTarget]:
    if not isinstance(raw_data, list) or not raw_data:
        raise ValueError(f"{source_label} must be a non-empty JSON array of products.")

    targets: list[ProductTarget] = []
    seen_urls: set[str] = set()
    item_errors: list[str] = []

    for idx, entry in enumerate(raw_data):
        prefix = f"{source_label}[{idx}]"
        if not isinstance(entry, dict):
            item_errors.append(f"{prefix} must be a JSON object.")
            continue

        raw_url = entry.get("url") if "url" in entry else entry.get("product_url")
        raw_target = (
            entry.get("target_price")
            if "target_price" in entry
            else entry.get("target")
        )
        raw_name = entry.get("name")

        try:
            url = _validate_http_url(f"{prefix}.url", raw_url)
        except ValueError as exc:
            item_errors.append(str(exc))
            continue

        if url in seen_urls:
            item_errors.append(f"{prefix}.url duplicates an earlier product URL: {url}")
            continue

        try:
            target_price = _parse_float(
                f"{prefix}.target_price", raw_target, strictly_positive=True
            )
        except ValueError as exc:
            item_errors.append(str(exc))
            continue

        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        seen_urls.add(url)
        targets.append(ProductTarget(url=url, target_price=target_price, name=name))

    if item_errors:
        raise ValueError("; ".join(item_errors))
    return targets


def _load_products_from_sources(errors: list[str]) -> list[ProductTarget]:
    """Resolve products from PRODUCTS_JSON -> products.json -> PRODUCT_URL/TARGET_PRICE."""
    raw_products_json = os.environ.get("PRODUCTS_JSON", "").strip()
    if raw_products_json:
        try:
            parsed_json = json.loads(raw_products_json)
            return _parse_products_payload(parsed_json, "PRODUCTS_JSON")
        except (json.JSONDecodeError, ValueError) as exc:
            errors.append(f"PRODUCTS_JSON is invalid: {exc}")
            return []

    products_file = Path(os.environ.get("PRODUCTS_FILE", "products.json").strip() or "products.json")
    if products_file.is_file():
        try:
            parsed_file = json.loads(products_file.read_text(encoding="utf-8"))
            return _parse_products_payload(parsed_file, str(products_file))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errors.append(f"{products_file} is invalid: {exc}")
            return []

    raw_url = os.environ.get("PRODUCT_URL", "").strip()
    raw_target = os.environ.get("TARGET_PRICE", "").strip()
    if not raw_url and not raw_target:
        errors.append(
            "Configure products via PRODUCTS_JSON, a products.json file, "
            "or single-product PRODUCT_URL + TARGET_PRICE."
        )
        return []

    single_errors: list[str] = []
    url = ""
    target_price = 0.0
    try:
        url = _validate_http_url("PRODUCT_URL", raw_url)
    except ValueError as exc:
        single_errors.append(str(exc))

    try:
        target_price = _parse_float("TARGET_PRICE", raw_target, strictly_positive=True)
    except ValueError as exc:
        single_errors.append(str(exc))

    if single_errors:
        errors.extend(single_errors)
        return []

    return [ProductTarget(url=url, target_price=target_price)]


def load_config() -> Config:
    """Validate and return runtime configuration from environment variables or products.json."""
    errors: list[str] = []

    products = _load_products_from_sources(errors)

    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip().strip("/")
    if not ntfy_topic:
        errors.append("NTFY_TOPIC is required.")
    elif "://" in ntfy_topic or any(ch.isspace() for ch in ntfy_topic):
        errors.append(
            "NTFY_TOPIC must be only the secret topic name (not a full URL or whitespace)."
        )

    latitude = 0.0
    try:
        latitude = _parse_float(
            "LATITUDE", os.environ.get("LATITUDE"), min_val=-90.0, max_val=90.0
        )
    except ValueError as exc:
        errors.append(str(exc))

    longitude = 0.0
    try:
        longitude = _parse_float(
            "LONGITUDE", os.environ.get("LONGITUDE"), min_val=-180.0, max_val=180.0
        )
    except ValueError as exc:
        errors.append(str(exc))

    notify_on_error = False
    try:
        notify_on_error = _parse_bool(os.environ.get("NOTIFY_ON_ERROR"), default=False)
    except ValueError as exc:
        errors.append(f"NOTIFY_ON_ERROR: {exc}")

    error_notify_threshold = 2
    raw_threshold = os.environ.get("ERROR_NOTIFY_THRESHOLD", "").strip()
    if raw_threshold:
        try:
            error_notify_threshold = int(raw_threshold)
            if error_notify_threshold < 1:
                raise ValueError("must be >= 1")
        except ValueError as exc:
            errors.append(f"ERROR_NOTIFY_THRESHOLD must be an integer >= 1 ({exc}).")

    if not errors and not (6.0 <= latitude <= 38.0 and 68.0 <= longitude <= 98.0):
        logger.warning(
            "LATITUDE/LONGITUDE appear to be outside India (or swapped: in India LATITUDE is ~6-38 and LONGITUDE is ~68-98)."
        )

    proxy_url = os.environ.get("PROXY_URL", "").strip() or None

    if errors:
        raise ConfigError("Invalid configuration:\n  - " + "\n  - ".join(errors))

    return Config(
        products=tuple(products),
        ntfy_topic=ntfy_topic,
        latitude=latitude,
        longitude=longitude,
        notify_on_error=notify_on_error,
        error_notify_threshold=error_notify_threshold,
        proxy_url=proxy_url,
    )


# ---------------------------------------------------------------------------
# Price parsing & JSON extraction helpers
# ---------------------------------------------------------------------------


def parse_inr_price(text: str) -> float | None:
    """Extract the first valid INR price (> 0) from text using INR_PRICE_REGEX."""
    if not text:
        return None
    match = INR_PRICE_REGEX.search(text)
    if not match:
        return None
    cleaned = match.group(1).replace(",", "")
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def parse_selector_price(text: str) -> float | None:
    """Extract price from an explicit price selector (supports plain numbers like '107')."""
    inr_val = parse_inr_price(text)
    if inr_val is not None:
        return inr_val
    if not text:
        return None
    match = PLAIN_NUMBER_REGEX.match(text)
    if not match:
        return None
    try:
        value = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def candidate_urls_for_product(product_url: str) -> list[str]:
    """Return ordered URLs to try: exact user URL first, then Instamart /p/ & /item/ fallbacks."""
    candidates: list[str] = [product_url]
    parsed = urlparse(product_url)
    host = parsed.netloc.lower()
    item_id = extract_product_id_from_url(product_url)
    if item_id and (
        host in {"instamart.in", "www.instamart.in"}
        or ("swiggy.com" in host and "/instamart" in parsed.path.lower())
    ):
        for fallback in (
            f"https://instamart.in/p/item-{item_id}",
            f"https://instamart.in/item/{item_id}",
        ):
            if fallback not in candidates:
                candidates.append(fallback)
    return candidates


def extract_product_id_from_url(product_url: str) -> str | None:
    """Extract Swiggy Instamart item/product ID from URL path or query parameters."""
    parsed = urlparse(product_url)
    query = parse_qs(parsed.query)
    for param in ("itemId", "item_id", "productId", "product_id", "id"):
        if param in query and query[param]:
            return query[param][0].strip()

    segments = [seg for seg in parsed.path.split("/") if seg]
    if not segments:
        return None
    last_segment = segments[-1]
    if len(segments) >= 2 and segments[-2] == "item":
        return last_segment
    if "-" in last_segment:
        candidate = last_segment.rsplit("-", 1)[-1]
        if len(candidate) >= 6 and candidate.isalnum():
            return candidate
    return last_segment if last_segment.isalnum() else None


def parse_money_value(value: Any, *, key_name: str = "") -> float | None:
    """Normalize numeric, string, or Money-dict price representations to INR float."""
    if value is None or isinstance(value, bool):
        return None

    parsed: float | None = None
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        stripped = value.strip()
        parsed = parse_inr_price(stripped)
        if parsed is None:
            try:
                parsed = float(stripped.replace(",", ""))
            except ValueError:
                return None
    elif isinstance(value, dict):
        if "units" in value:
            try:
                units = float(value.get("units") or 0)
                nanos = float(value.get("nanos") or 0) / 1_000_000_000
                parsed = units + nanos
            except (TypeError, ValueError):
                return None
        else:
            for nested_key in ("offer_price", "offerPrice", "value", "amount", "store_price", "mrp"):
                if nested_key in value:
                    return parse_money_value(value[nested_key], key_name=nested_key)

    if parsed is None or not math.isfinite(parsed) or parsed <= 0:
        return None

    if "paise" in key_name.lower():
        parsed = parsed / 100.0
    return round(parsed, 2)


def _node_matches_product_id(node: dict[str, Any], target_product_id: str) -> bool:
    target_lower = target_product_id.lower()
    for key in JSON_ID_KEYS:
        val = node.get(key)
        if isinstance(val, (str, int)) and str(val).strip().lower() == target_lower:
            return True
    return False


def _extract_stock_status(node: dict[str, Any]) -> bool | None:
    for key in ("in_stock", "inStock", "is_avail", "isAvail", "available", "is_in_stock"):
        if isinstance(node.get(key), bool):
            return bool(node[key])
    for key in ("out_of_stock", "outOfStock", "is_out_of_stock"):
        if isinstance(node.get(key), bool):
            return not bool(node[key])
    inventory = node.get("inventory")
    if isinstance(inventory, dict):
        return _extract_stock_status(inventory)
    return None


def _extract_node_name(node: dict[str, Any]) -> str | None:
    for key in JSON_NAME_KEYS:
        val = node.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_node_price(node: dict[str, Any]) -> float | None:
    for key in JSON_PRICE_KEYS:
        if key not in node:
            continue
        val = node[key]
        if isinstance(val, dict):
            for sub_key in JSON_PRICE_KEYS:
                if sub_key in val:
                    sub_price = parse_money_value(val[sub_key], key_name=sub_key)
                    if sub_price is not None:
                        return sub_price
        price = parse_money_value(val, key_name=key)
        if price is not None:
            return price
    return None


def extract_price_from_json(
    payload: Any, target_product_id: str | None = None
) -> PriceResult | None:
    """Recursively inspect a Swiggy JSON payload for the target item's price & stock."""
    matched_results: list[tuple[int, PriceResult]] = []

    def _walk(
        obj: Any,
        inside_matched: bool = False,
        inherited_name: str | None = None,
        inherited_in_stock: bool | None = None,
        depth: int = 0,
    ) -> None:
        if depth > 14:
            return
        if isinstance(obj, list):
            for item in obj:
                _walk(
                    item,
                    inside_matched=inside_matched,
                    inherited_name=inherited_name,
                    inherited_in_stock=inherited_in_stock,
                    depth=depth + 1,
                )
            return
        if not isinstance(obj, dict):
            return

        node_direct_match = (
            target_product_id is not None
            and _node_matches_product_id(obj, target_product_id)
        )
        node_matched = inside_matched or node_direct_match

        price = _extract_node_price(obj)
        raw_stock = _extract_stock_status(obj)
        effective_stock = raw_stock if raw_stock is not None else inherited_in_stock
        name = _extract_node_name(obj) or inherited_name

        if price is not None or effective_stock is False:
            if node_direct_match:
                score = 3
            elif node_matched:
                score = 2
            elif target_product_id is None and depth <= 4:
                score = 1
            else:
                score = 0

            if score > 0:
                matched_results.append(
                    (
                        score,
                        PriceResult(
                            price=price,
                            in_stock=True if effective_stock is None else effective_stock,
                            source="network_json",
                            product_name=name,
                        ),
                    )
                )

        for value in obj.values():
            if isinstance(value, (dict, list)):
                _walk(
                    value,
                    inside_matched=node_matched,
                    inherited_name=name,
                    inherited_in_stock=effective_stock,
                    depth=depth + 1,
                )

    _walk(payload)
    if not matched_results:
        return None

    matched_results.sort(
        key=lambda item: (item[0], item[1].price is not None, item[1].in_stock),
        reverse=True,
    )
    best = matched_results[0][1]
    if best.price is None and best.in_stock:
        return None
    return best


def extract_price_from_html_state(
    html_content: str, target_product_id: str | None = None
) -> PriceResult | None:
    """Extract product price from SSR window.___INITIAL_STATE___ or JSON-LD scripts."""
    marker = "window.___INITIAL_STATE___"
    idx = html_content.find(marker)
    if idx != -1:
        brace_idx = html_content.find("{", idx)
        if brace_idx != -1:
            try:
                state_data, _ = json.JSONDecoder().raw_decode(html_content[brace_idx:])
                if isinstance(state_data, dict):
                    store_id = (state_data.get("storeDetailsV2") or {}).get("storeId")
                    user_loc = state_data.get("userLocation") or {}
                    loc_addr = user_loc.get("address")
                    loc_src = user_loc.get("originalLocationSource")
                    ssr_err = (state_data.get("instamart") or {}).get("ssrErrorState")
                    if store_id is not None or loc_addr or ssr_err:
                        logger.info(
                            "Instamart store context: storeId=%s, area=%s, source=%s, ssrErrorState=%s",
                            store_id,
                            loc_addr,
                            loc_src,
                            ssr_err,
                        )
                    target_slice = state_data.get("productV2") or state_data
                    extracted = extract_price_from_json(target_slice, target_product_id)
                    if extracted is not None:
                        extracted.source = "ssr_initial_state"
                        return extracted
            except json.JSONDecodeError:
                pass

    for match in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_content,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        try:
            ld_data = json.loads(match.group(1).strip())
        except json.JSONDecodeError:
            continue
        offers = ld_data.get("offers") if isinstance(ld_data, dict) else None
        if isinstance(offers, dict):
            price = parse_money_value(offers.get("price"))
            if price is not None:
                avail = str(offers.get("availability") or "").lower()
                in_stock = "outofstock" not in avail
                name = (
                    ld_data.get("name").strip()
                    if isinstance(ld_data.get("name"), str)
                    else None
                )
                return PriceResult(
                    price=price,
                    in_stock=in_stock,
                    source="json_ld",
                    product_name=name,
                )

    return None


# ---------------------------------------------------------------------------
# Block / OOS detection & DOM fallback
# ---------------------------------------------------------------------------


def detect_block_reason(
    status_code: int | None,
    title: str,
    body_text: str,
    html_content: str,
    headers: dict[str, str] | None = None,
) -> str | None:
    """Return a descriptive block reason if WAF, CAPTCHA, Cloudflare, or 403 is detected."""
    if headers:
        waf_action = headers.get("x-amzn-waf-action", "").strip()
        if waf_action:
            return f"AWS WAF action detected: '{waf_action}'"

    if status_code in {403, 429, 503}:
        return f"HTTP {status_code} response received"

    if status_code == 202 and len(body_text.strip()) < 50:
        return "HTTP 202 challenge/empty response received"

    combined = f"{title}\n{body_text[:4000]}".lower()
    for phrase in BLOCK_PHRASES:
        if phrase in combined:
            return f"Anti-bot / challenge phrase detected: '{phrase}'"

    html_lower = html_content[:20000].lower()
    for marker in (
        "challenges.cloudflare.com",
        "cf-turnstile",
        "g-recaptcha",
        "hcaptcha.com",
    ):
        if marker in html_lower:
            return f"CAPTCHA / challenge widget detected: '{marker}'"

    return None


def detect_out_of_stock(
    body_text: str, action_texts: list[str] | None = None
) -> bool:
    """Detect whether the primary product area shows out-of-stock/unavailable markers."""
    snippets = [body_text[:1500]]
    if action_texts:
        snippets.extend(action_texts[:10])
    combined = "\n".join(snippets).lower()
    return any(phrase in combined for phrase in OOS_PHRASES)


def _apply_context_stealth(context: Any) -> bool:
    """Apply playwright-stealth v2 at context level. Returns True if applied."""
    try:
        from playwright_stealth import Stealth

        stealth = Stealth(navigator_languages_override=("en-IN", "en"))
        stealth.apply_stealth_sync(context)
        return True
    except ImportError:
        return False


def _apply_page_stealth_fallback(page: Any) -> None:
    """Apply legacy playwright-stealth v1 at page level if v2 was unavailable."""
    try:
        from playwright_stealth import stealth_sync

        stealth_sync(page)
    except ImportError:
        logger.warning(
            "playwright-stealth is not installed; continuing with built-in fingerprint settings."
        )


def _save_failure_screenshot(page: Any, screenshot_paths: list[Path]) -> None:
    if not screenshot_paths:
        return
    primary = screenshot_paths[0]
    try:
        primary.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(primary), full_page=True)
        raw_bytes = primary.read_bytes()
        for extra_path in screenshot_paths[1:]:
            extra_path.parent.mkdir(parents=True, exist_ok=True)
            extra_path.write_bytes(raw_bytes)
        logger.info("Saved debug screenshot to %s", primary)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to capture debug screenshot: %s", exc)


def _extract_dom_product_name(page: Any) -> str | None:
    for selector in ('h1', '[data-testid="item-name"]', '[data-testid*="product-name"]'):
        try:
            loc = page.locator(selector).first
            if loc.count() > 0 and loc.is_visible():
                text = loc.inner_text(timeout=1500).strip()
                if text:
                    return text
        except Exception:  # noqa: BLE001
            continue
    return None


def _extract_price_from_dom(page: Any) -> PriceResult | None:
    """Fallback extraction from settled DOM using CSS selectors then INR regex."""
    for selector in PRICE_SELECTORS:
        try:
            locator = page.locator(selector)
            count = min(locator.count(), 5)
            for idx in range(count):
                el = locator.nth(idx)
                if not el.is_visible():
                    continue
                is_strikethrough = el.evaluate(
                    """node => {
                        const style = window.getComputedStyle(node);
                        return style.textDecorationLine.includes('line-through')
                            || Boolean(node.closest('s, del, strike'));
                    }"""
                )
                if is_strikethrough:
                    continue
                raw_text = el.inner_text(timeout=2000)
                price = parse_selector_price(raw_text)
                if price is None:
                    aria_val = el.get_attribute("aria-label") or ""
                    price = parse_selector_price(aria_val)
                if price is not None:
                    return PriceResult(
                        price=price,
                        in_stock=True,
                        source=f"dom_selector:{selector}",
                        product_name=_extract_dom_product_name(page),
                    )
        except Exception:  # noqa: BLE001
            continue

    try:
        non_strike_text: str = page.evaluate(
            """() => {
                const root = document.querySelector('main') || document.body;
                if (!root) return '';
                const clone = root.cloneNode(true);
                clone.querySelectorAll('s, del, strike, script, style').forEach(n => n.remove());
                return clone.innerText || '';
            }"""
        )
        for line in non_strike_text.splitlines()[:60]:
            price = parse_inr_price(line)
            if price is not None:
                return PriceResult(
                    price=price,
                    in_stock=True,
                    source="dom_regex",
                    product_name=_extract_dom_product_name(page),
                )
    except Exception as exc:  # noqa: BLE001
        logger.debug("DOM regex fallback error: %s", exc)

    return None


def _scrape_single_page(
    context: Any,
    product: ProductTarget,
    *,
    use_page_stealth: bool,
    screenshot_paths: list[Path],
) -> PriceResult:
    """Open a fresh page in the shared context and try candidate URLs until price resolves."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    candidates = candidate_urls_for_product(product.url)
    last_error = "Unable to extract product price from network JSON or DOM."

    page = context.new_page()
    if use_page_stealth:
        _apply_page_stealth_fallback(page)

    network_candidates: list[PriceResult] = []
    active_target_id: str | None = extract_product_id_from_url(product.url)

    def handle_response(response: Any) -> None:
        try:
            url_lower = response.url.lower()
            if "swiggy" not in url_lower and "instamart" not in url_lower:
                return
            if response.status != 200:
                if (response.status >= 400 or response.status == 202) and not any(
                    url_lower.endswith(ext)
                    for ext in (".js", ".css", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".woff2")
                ):
                    waf = response.headers.get("x-amzn-waf-action", "")
                    logger.warning(
                        "Instamart non-200 response: status=%s waf=%s url=%s",
                        response.status,
                        waf or "-",
                        response.url.split("?")[0],
                    )
                return
            content_type = response.headers.get("content-type", "").lower()
            if "application/json" not in content_type:
                return
            payload = response.json()
            extracted = extract_price_from_json(payload, active_target_id)
            if extracted is not None:
                network_candidates.append(extracted)
        except Exception:  # noqa: BLE001
            return

    page.on("response", handle_response)

    try:
        for attempt_idx, attempt_url in enumerate(candidates, start=1):
            network_candidates.clear()
            active_target_id = extract_product_id_from_url(attempt_url)
            main_status: int | None = None
            main_headers: dict[str, str] = {}

            if attempt_idx == 1:
                logger.info("Checking %s", product.name or attempt_url)
            else:
                logger.info(
                    "Retrying %s with fallback URL (%d/%d): %s",
                    product.name or product.url,
                    attempt_idx,
                    len(candidates),
                    attempt_url,
                )

            try:
                response = page.goto(attempt_url, wait_until="domcontentloaded", timeout=45000)
                if response is not None:
                    main_status = response.status
                    main_headers = {k.lower(): v for k, v in response.headers.items()}

                try:
                    page.wait_for_load_state("networkidle", timeout=15000)
                except PlaywrightTimeoutError:
                    logger.debug("Network did not go fully idle within 15s; continuing.")
                page.wait_for_timeout(1500)

                title = page.title()
                body_text = page.inner_text("body") if page.locator("body").count() > 0 else ""
                html_content = page.content()

                block_reason = detect_block_reason(
                    main_status, title, body_text, html_content, main_headers
                )
                if block_reason:
                    last_error = f"Blocked while loading {attempt_url}: {block_reason}"
                    if attempt_idx < len(candidates):
                        logger.warning("%s — trying next fallback URL.", last_error)
                        continue
                    _save_failure_screenshot(page, screenshot_paths)
                    raise ScrapeError(last_error)

                button_texts: list[str] = []
                try:
                    button_texts = page.locator("main button").all_inner_texts()
                except Exception:  # noqa: BLE001
                    pass

                main_top_text = body_text
                try:
                    if page.locator("main").count() > 0:
                        main_top_text = page.locator("main").first.inner_text(timeout=2000)
                except Exception:  # noqa: BLE001
                    pass

                dom_oos = detect_out_of_stock(main_top_text, button_texts)
                button_oos = detect_out_of_stock("", button_texts)

                if network_candidates:
                    network_candidates.sort(
                        key=lambda r: (r.price is not None, r.in_stock),
                        reverse=True,
                    )
                    best_network = network_candidates[0]
                    if button_oos:
                        best_network.in_stock = False
                    logger.info(
                        "Extracted from network JSON (price=%s, in_stock=%s, name=%s)",
                        best_network.price,
                        best_network.in_stock,
                        best_network.product_name,
                    )
                    return best_network

                ssr_result = extract_price_from_html_state(html_content, active_target_id)
                if ssr_result is not None:
                    if button_oos:
                        ssr_result.in_stock = False
                    logger.info(
                        "Extracted from %s (price=%s, in_stock=%s, name=%s)",
                        ssr_result.source,
                        ssr_result.price,
                        ssr_result.in_stock,
                        ssr_result.product_name,
                    )
                    return ssr_result

                if dom_oos:
                    return PriceResult(
                        price=None,
                        in_stock=False,
                        source="dom_oos",
                        product_name=_extract_dom_product_name(page),
                    )

                dom_result = _extract_price_from_dom(page)
                if dom_result is not None:
                    logger.info(
                        "Extracted via %s (price=%s, name=%s)",
                        dom_result.source,
                        dom_result.price,
                        dom_result.product_name,
                    )
                    return dom_result

                snippet = " ".join(body_text.split())[:180]
                if "something's not right" in body_text.lower():
                    last_error = (
                        f"Instamart returned 'Oops Something's not right' at {attempt_url} "
                        f"(status={main_status}, title='{title}')"
                    )
                else:
                    last_error = (
                        f"Unable to extract price at {attempt_url} "
                        f"(status={main_status}, title='{title}', snippet='{snippet}')"
                    )

                if attempt_idx < len(candidates):
                    logger.warning("%s — trying next fallback URL.", last_error)
                    continue

                _save_failure_screenshot(page, screenshot_paths)
                raise ScrapeError(last_error)

            except PlaywrightTimeoutError as exc:
                last_error = f"Timed out loading {attempt_url}: {exc}"
                if attempt_idx < len(candidates):
                    logger.warning("%s — trying next fallback URL.", last_error)
                    continue
                _save_failure_screenshot(page, screenshot_paths)
                raise ScrapeError(last_error) from exc

        _save_failure_screenshot(page, screenshot_paths)
        raise ScrapeError(last_error)
    except ScrapeError:
        raise
    except Exception as exc:
        _save_failure_screenshot(page, screenshot_paths)
        raise ScrapeError(f"Unexpected scraping error: {exc}") from exc
    finally:
        page.close()


def scrape_products(config: Config) -> list[tuple[ProductTarget, PriceResult | ScrapeError]]:
    """Launch headless Chromium once and scrape every configured Swiggy Instamart URL."""
    from playwright.sync_api import sync_playwright

    outcomes: list[tuple[ProductTarget, PriceResult | ScrapeError]] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ],
        )
        context_kwargs: dict[str, Any] = {
            "user_agent": USER_AGENT,
            "viewport": VIEWPORT,
            "locale": "en-IN",
            "timezone_id": "Asia/Kolkata",
            "geolocation": {
                "latitude": config.latitude,
                "longitude": config.longitude,
                "accuracy": 20,
            },
            "permissions": ["geolocation"],
            "extra_http_headers": {"Accept-Language": "en-IN,en;q=0.9"},
        }
        if config.proxy_url:
            context_kwargs["proxy"] = {"server": config.proxy_url}
        context = browser.new_context(**context_kwargs)
        context_stealth_ok = _apply_context_stealth(context)

        # Pre-seed Instamart/Swiggy userLocation cookie so SSR resolves the configured
        # delivery dark store immediately (browser geolocation alone isn't read by SSR).
        user_location_cookie = quote(
            json.dumps(
                {
                    "lat": config.latitude,
                    "lng": config.longitude,
                    "address": "Delivery Location",
                },
                separators=(",", ":"),
            )
        )
        context.add_cookies(
            [
                {
                    "name": "userLocation",
                    "value": user_location_cookie,
                    "domain": ".instamart.in",
                    "path": "/",
                },
                {
                    "name": "userLocation",
                    "value": user_location_cookie,
                    "domain": ".swiggy.com",
                    "path": "/",
                },
            ]
        )

        try:
            total = len(config.products)
            for idx, product in enumerate(config.products, start=1):
                screenshot_paths = [config.debug_dir / "failure.png"]
                if total > 1:
                    screenshot_paths.insert(0, config.debug_dir / f"failure_{idx}.png")

                try:
                    result = _scrape_single_page(
                        context,
                        product,
                        use_page_stealth=not context_stealth_ok,
                        screenshot_paths=screenshot_paths,
                    )
                    outcomes.append((product, result))
                except ScrapeError as exc:
                    outcomes.append((product, exc))

                if idx < total:
                    # Brief jitter between products avoids bursty request patterns.
                    time.sleep(random.uniform(1.2, 2.4))
        finally:
            context.close()
            browser.close()

    return outcomes


# ---------------------------------------------------------------------------
# Deduplication state & ntfy.sh notifications
# ---------------------------------------------------------------------------


def load_state(state_file: Path, *, legacy_url: str | None = None) -> dict[str, Any]:
    """Load persisted multi-product deduplication state, migrating legacy v1 schema if needed."""
    default_state: dict[str, Any] = {
        "consecutive_errors": 0,
        "products": {},
    }
    if not state_file.is_file():
        return default_state

    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default_state

        # Migrate old single-product schema cleanly.
        if "products" not in data:
            migrated_products: dict[str, Any] = {}
            if legacy_url and (
                data.get("last_notified_price") is not None
                or data.get("last_checked_price") is not None
            ):
                migrated_products[legacy_url] = {
                    "last_notified_price": data.get("last_notified_price"),
                    "last_checked_price": data.get("last_checked_price"),
                    "last_checked_at": data.get("last_checked_at"),
                }
            return {
                "consecutive_errors": int(data.get("consecutive_errors") or 0),
                "products": migrated_products,
            }

        products = data.get("products")
        return {
            "consecutive_errors": int(data.get("consecutive_errors") or 0),
            "products": products if isinstance(products, dict) else {},
        }
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("Could not read state file %s (%s); starting fresh.", state_file, exc)
        return default_state


def save_state(state_file: Path, state: dict[str, Any]) -> None:
    """Persist deduplication state atomically to JSON."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_file.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(state_file)


def evaluate_alert(
    current_price: float,
    target_price: float,
    last_notified_price: float | None,
) -> tuple[bool, float | None, str]:
    """Decide whether to send a notification and what last_notified_price to store."""
    if current_price > target_price:
        return (
            False,
            None,
            f"Price ₹{format_inr(current_price)} is above target ₹{format_inr(target_price)}; reset alert state.",
        )

    if last_notified_price is None:
        return (
            True,
            current_price,
            f"Price ₹{format_inr(current_price)} is at or below target ₹{format_inr(target_price)} (first alert).",
        )

    if current_price < last_notified_price:
        return (
            True,
            current_price,
            f"Price dropped further from ₹{format_inr(last_notified_price)} to ₹{format_inr(current_price)}.",
        )

    return (
        False,
        last_notified_price,
        f"Price ₹{format_inr(current_price)} already notified at ₹{format_inr(last_notified_price)}; skipping duplicate alert.",
    )


def _latin1_header_safe(text: str) -> str:
    """Strip or normalize characters outside Latin-1 so HTTP headers never raise."""
    normalized = (
        text.replace("₹", "INR ")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )
    return normalized.encode("latin-1", errors="ignore").decode("latin-1").strip()


def send_ntfy_notification(
    topic: str,
    *,
    title: str,
    message: str,
    priority: str,
    tags: str,
    click_url: str,
) -> None:
    """Send a push notification via ntfy.sh HTTP POST."""
    url = f"https://ntfy.sh/{quote(topic, safe='')}"
    headers = {
        # HTTP header values must remain Latin-1 safe; keep ₹ in UTF-8 body only.
        "Title": _latin1_header_safe(title),
        "Priority": priority,
        "Tags": tags,
        "Click": click_url,
    }
    response = requests.post(
        url,
        data=message.encode("utf-8"),
        headers=headers,
        timeout=15,
    )
    response.raise_for_status()


def send_price_drop_alert(
    config: Config, product: ProductTarget, result: PriceResult
) -> None:
    """Notify user of a Swiggy Instamart price drop via ntfy.sh."""
    assert result.price is not None
    price_str = format_inr(result.price)
    target_str = format_inr(product.target_price)
    item_label = product.name or result.product_name or "Swiggy Instamart Product"
    body_lines = [
        f"{item_label} is now ₹{price_str} (target: ₹{target_str}).",
        f"Tap to open: {product.url}",
    ]
    send_ntfy_notification(
        config.ntfy_topic,
        title=f"Price Drop: INR {price_str} - {item_label[:60]}",
        message="\n".join(body_lines),
        priority="high",
        tags="shopping_cart",
        click_url=product.url,
    )
    logger.info("Sent ntfy.sh price alert for %s (₹%s).", item_label, price_str)


def send_error_alert(
    config: Config, error_summary: str, consecutive_errors: int
) -> None:
    """Notify user when repeated scraping failures occur (if NOTIFY_ON_ERROR=true)."""
    send_ntfy_notification(
        config.ntfy_topic,
        title=f"Swiggy Tracker Error ({consecutive_errors}x consecutive runs)",
        message=(
            f"Swiggy Instamart price check failed {consecutive_errors} runs in a row.\n"
            f"Errors:\n{error_summary}\n"
            "Check GitHub Actions artifacts (debug/) for failure screenshots."
        ),
        priority="default",
        tags="warning",
        click_url=config.products[0].url,
    )
    logger.info("Sent ntfy.sh failure notification.")


def main() -> int:
    load_dotenv_if_present()

    try:
        config = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1

    legacy_url = config.products[0].url if len(config.products) == 1 else None
    state = load_state(config.state_file, legacy_url=legacy_url)
    product_states: dict[str, Any] = state["products"]
    now_iso = datetime.now(timezone.utc).isoformat()

    outcomes = scrape_products(config)
    failure_messages: list[str] = []

    for product, outcome in outcomes:
        label = product.name or product.url
        if isinstance(outcome, ScrapeError):
            msg = f"{label}: {outcome}"
            logger.error("Scrape failed for %s", msg)
            failure_messages.append(msg)
            continue

        entry = dict(product_states.get(product.url) or {})
        entry["last_checked_at"] = now_iso

        if not outcome.in_stock:
            logger.info(
                "Out of stock / unavailable (%s). Skipping alert.",
                product.name or outcome.product_name or product.url,
            )
            product_states[product.url] = entry
            continue

        if outcome.price is None:
            msg = f"{label}: returned in-stock status without a valid price."
            logger.error("%s", msg)
            failure_messages.append(msg)
            continue

        last_notified = entry.get("last_notified_price")
        last_notified_float = float(last_notified) if last_notified is not None else None
        should_notify, next_notified_price, reason = evaluate_alert(
            outcome.price, product.target_price, last_notified_float
        )
        logger.info("[%s] %s", label, reason)

        entry["last_checked_price"] = outcome.price
        if should_notify:
            try:
                send_price_drop_alert(config, product, outcome)
                entry["last_notified_price"] = next_notified_price
            except requests.RequestException as exc:
                msg = f"{label}: failed to send ntfy.sh alert ({exc})"
                logger.error("%s", msg)
                failure_messages.append(msg)
        else:
            entry["last_notified_price"] = next_notified_price

        product_states[product.url] = entry

    if failure_messages:
        consecutive_errors = int(state.get("consecutive_errors") or 0) + 1
        state["consecutive_errors"] = consecutive_errors
        save_state(config.state_file, state)

        if config.notify_on_error and consecutive_errors >= config.error_notify_threshold:
            try:
                send_error_alert(config, "\n".join(failure_messages), consecutive_errors)
            except Exception as notify_exc:  # noqa: BLE001
                logger.warning("Failed to send error alert: %s", notify_exc)
        return 1

    state["consecutive_errors"] = 0
    save_state(config.state_file, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
