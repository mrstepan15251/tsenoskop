#!/usr/bin/env python3
"""Read-only daily health audit for the Tsenoskop catalog."""
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone, timedelta

import requests

BASE = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1"
KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
HEADERS = {
    "apikey": KEY,
    "Authorization": f"Bearer {KEY}",
    "Accept": "application/json",
}
PAGE_SIZE = 1000


def fetch_all(table, select, order):
    rows = []
    offset = 0
    while True:
        response = requests.get(
            f"{BASE}/{table}",
            params={"select": select, "order": order, "limit": PAGE_SIZE, "offset": offset},
            headers={**HEADERS, "Range-Unit": "items"},
            timeout=60,
        )
        if not response.ok:
            raise RuntimeError(f"Supabase read failed for {table}: HTTP {response.status_code}")
        page = response.json()
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
        offset += len(page)


def main():
    products = fetch_all("products", "id,category,source_id", "id.asc")
    offers = fetch_all(
        "offers",
        "id,product_id,shop_name,price,currency,availability,verified_at,delivery_price,product_url",
        "id.asc",
    )

    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(hours=36)
    by_shop = Counter()
    by_category = Counter()
    stale = []
    invalid_price = []
    missing_url = []
    missing_verified = []
    product_ids = {str(p["id"]) for p in products}
    orphan_offers = []

    for product in products:
        by_category[product.get("category") or "uncategorized"] += 1

    for offer in offers:
        shop = offer.get("shop_name") or "unknown"
        by_shop[shop] += 1
        try:
            price = float(offer.get("price") or 0)
            if price <= 0:
                invalid_price.append(offer["id"])
        except (TypeError, ValueError):
            invalid_price.append(offer["id"])
        if not offer.get("product_url"):
            missing_url.append(offer["id"])
        verified = offer.get("verified_at")
        if not verified:
            missing_verified.append(offer["id"])
        else:
            try:
                dt = datetime.fromisoformat(verified.replace("Z", "+00:00"))
                if dt < stale_cutoff:
                    stale.append({"id": offer["id"], "shop": shop, "verified_at": verified})
            except (TypeError, ValueError):
                missing_verified.append(offer["id"])
        if str(offer.get("product_id")) not in product_ids:
            orphan_offers.append(offer["id"])

    issues = []
    if not products:
        issues.append("Каталог товаров пуст.")
    if not offers:
        issues.append("В каталоге нет предложений магазинов.")
    if invalid_price:
        issues.append(f"Предложений с некорректной/нулевой ценой: {len(invalid_price)}.")
    if missing_url:
        issues.append(f"Предложений без ссылки на товар: {len(missing_url)}.")
    if stale:
        issues.append(f"Предложений не обновлялись более 36 часов: {len(stale)}.")
    if missing_verified:
        issues.append(f"Предложений без корректной даты проверки: {len(missing_verified)}.")
    if orphan_offers:
        issues.append(f"Предложений без соответствующего товара: {len(orphan_offers)}.")

    report = {
        "checked_at_utc": now.isoformat(),
        "read_only": True,
        "products_total": len(products),
        "offers_total": len(offers),
        "offers_by_shop": dict(sorted(by_shop.items())),
        "products_by_category": dict(sorted(by_category.items())),
        "stale_offers_over_36h": len(stale),
        "invalid_price_offers": len(invalid_price),
        "offers_missing_product_url": len(missing_url),
        "offers_missing_verified_at": len(missing_verified),
        "orphan_offers": len(orphan_offers),
        "issues": issues,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write("# Ежедневная проверка каталога «Ценоскоп»\n\n")
            out.write(f"- Проверено (UTC): {now:%Y-%m-%d %H:%M}\n")
            out.write(f"- Товаров: **{len(products)}**\n")
            out.write(f"- Предложений: **{len(offers)}**\n")
            out.write("\n## Предложения по магазинам\n\n")
            for shop, count in sorted(by_shop.items()):
                out.write(f"- {shop}: {count}\n")
            out.write("\n## Категории товаров\n\n")
            for category, count in sorted(by_category.items()):
                out.write(f"- {category}: {count}\n")
            out.write("\n## Замечания\n\n")
            if issues:
                for issue in issues:
                    out.write(f"- ⚠️ {issue}\n")
            else:
                out.write("- Критичных проблем по проверенным показателям не обнаружено.\n")
            out.write("\n> Проверка только читает базу данных и ничего в ней не изменяет.\n")

    # Fail the run on integrity issues; stale offers are reported but do not
    # fail the workflow because a feed may be temporarily delayed.
    if invalid_price or missing_url or missing_verified or orphan_offers:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # Never print request URLs, headers, or credentials.
        print(f"Catalog audit failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(2)
