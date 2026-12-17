"""CLI helper to add, update, or remove tracked Swiggy Instamart products in products.json.

Used by `.github/workflows/manage-products.yml` (via environment variables) and
usable locally as a standalone script with zero third-party dependencies.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlparse


def _validate_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url:
        raise ValueError("product_url is required.")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"product_url must be a valid http(s) URL, got '{url}'.")
    return url


def _parse_target_price(raw_price: str) -> float:
    cleaned = raw_price.strip().lstrip("₹").strip()
    if cleaned.lower().startswith("rs."):
        cleaned = cleaned[3:].strip()
    elif cleaned.lower().startswith("rs"):
        cleaned = cleaned[2:].strip()
    elif cleaned.lower().startswith("inr"):
        cleaned = cleaned[3:].strip()

    if not cleaned:
        raise ValueError("target_price is required when adding or updating a product.")
    try:
        value = float(cleaned.replace(",", ""))
    except ValueError as exc:
        raise ValueError(f"target_price must be a valid number, got '{raw_price}'.") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"target_price must be greater than 0, got {value}.")
    return int(value) if value.is_integer() else round(value, 2)


def load_products_file(products_path: Path) -> list[dict[str, Any]]:
    """Load products.json, returning an empty list if the file does not exist yet."""
    if not products_path.is_file():
        return []
    data = json.loads(products_path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{products_path} must contain a JSON array.")
    return [dict(item) for item in data if isinstance(item, dict)]


def save_products_file(products_path: Path, products: list[dict[str, Any]]) -> None:
    """Atomically write products.json with clean formatting."""
    tmp_path = products_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(products, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(products_path)


def update_products(
    products_path: Path,
    *,
    action: str,
    product_url: str,
    target_price_raw: str = "",
    product_name_raw: str = "",
) -> str:
    """Apply add-or-update or remove on products_path and return a summary line."""
    normalized_action = action.strip().lower()
    if normalized_action not in {"add-or-update", "remove"}:
        raise ValueError(
            f"Unsupported action '{action}'. Expected 'add-or-update' or 'remove'."
        )

    url = _validate_url(product_url)
    products = load_products_file(products_path)

    existing_index = next(
        (
            idx
            for idx, item in enumerate(products)
            if (item.get("url") or item.get("product_url") or "").strip() == url
        ),
        None,
    )

    if normalized_action == "remove":
        if existing_index is None:
            raise ValueError(f"Product URL not found in {products_path}: {url}")
        removed = products.pop(existing_index)
        save_products_file(products_path, products)
        label = removed.get("name") or url
        return f"Removed '{label}' from {products_path} ({len(products)} total)."

    target_price = _parse_target_price(target_price_raw)
    clean_name = product_name_raw.strip()

    if existing_index is not None:
        entry = dict(products[existing_index])
        entry["url"] = url
        entry.pop("product_url", None)
        entry["target_price"] = target_price
        entry.pop("target", None)
        if clean_name:
            entry["name"] = clean_name
        products[existing_index] = entry
        save_products_file(products_path, products)
        label = entry.get("name") or url
        return f"Updated '{label}' target price to ₹{target_price} ({len(products)} total)."

    new_entry: dict[str, Any] = {}
    if clean_name:
        new_entry["name"] = clean_name
    new_entry["url"] = url
    new_entry["target_price"] = target_price
    products.append(new_entry)
    save_products_file(products_path, products)
    label = clean_name or url
    return f"Added '{label}' with target price ₹{target_price} ({len(products)} total)."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Add, update, or remove a product in products.json."
    )
    parser.add_argument(
        "--products-file",
        default=os.environ.get("PRODUCTS_FILE", "products.json"),
        help="Path to products JSON file (default: products.json)",
    )
    parser.add_argument(
        "--action",
        default=os.environ.get("ACTION", "add-or-update"),
        choices=("add-or-update", "remove"),
    )
    parser.add_argument("--url", default=os.environ.get("PRODUCT_URL", ""))
    parser.add_argument("--target-price", default=os.environ.get("TARGET_PRICE", ""))
    parser.add_argument("--name", default=os.environ.get("PRODUCT_NAME", ""))
    args = parser.parse_args(argv)

    try:
        summary = update_products(
            Path(args.products_file),
            action=args.action,
            product_url=args.url,
            target_price_raw=args.target_price,
            product_name_raw=args.name,
        )
    except (ValueError, json.JSONDecodeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
