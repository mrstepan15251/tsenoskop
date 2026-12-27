#!/usr/bin/env python3
"""Read-only catalog quality auditor for Tsenoskop. Never writes to Supabase."""
import json
import os
import sys
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from statistics import median

import requests

SUPABASE_BASE = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1"
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "mrstepan15251/tsenoskop")
BIGGEEK_WORKFLOW_ID = "469753900"
PAGE_SIZE = 1000
ISSUE_TITLE = "Автоматический мониторинг каталога: обнаружены проблемы"
SUPABASE_HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Accept": "application/json",
}
GITHUB_HEADERS = {
    "Accept": "application/vnd.github+json",
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "X-GitHub-Api-Version": "2022-11-28",
}


def fetch_all(table, select, order):
    rows, offset = [], 0
    while True:
        response = requests.get(
            f"{SUPABASE_BASE}/{table}",
            params={"select": select, "order": order, "limit": PAGE_SIZE, "offset": offset},
            headers=SUPABASE_HEADERS,
            timeout=60,
        )
        if not response.ok:
            raise RuntimeError(f"Supabase read failed for {table}: HTTP {response.status_code}")
        page = response.json()
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
        offset += len(page)


def github_request(method, path, **kwargs):
    if not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_TOKEN is unavailable")
    response = requests.request(
        method, f"https://api.github.com{path}", headers=GITHUB_HEADERS, timeout=30, **kwargs
    )
    if not response.ok:
        raise RuntimeError(f"GitHub API request failed: HTTP {response.status_code}")
    return response.json() if response.content else {}


def parse_timestamp(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def normalize_gtin(value):
    digits = re.sub(r"\D", "", str(value or ""))
    return digits if len(digits) in (8, 12, 13, 14) else None


def get_biggeek_workflow_health(now):
    path = f"/repos/{GITHUB_REPOSITORY}/actions/workflows/{BIGGEEK_WORKFLOW_ID}/runs"
    data = github_request("GET", path, params={"per_page": 10})
    runs = data.get("workflow_runs", [])
    if not runs:
        return {"status": "missing", "issues": ["GitHub Actions ещё не содержит запусков импорта BIGGEEK."]}
    latest = runs[0]
    created = parse_timestamp(latest.get("created_at"))
    age_hours = round((now - created).total_seconds() / 3600, 1) if created else None
    issues = []
    if latest.get("status") != "completed":
        issues.append(f"Последний импорт BIGGEEK ещё выполняется (статус: {latest.get('status')}).")
    elif latest.get("conclusion") != "success":
        issues.append(f"Последний импорт BIGGEEK завершился со статусом: {latest.get('conclusion')}.")
    if age_hours is not None and age_hours > 30:
        issues.append(f"Последний запуск импорта BIGGEEK был {age_hours} ч назад (ожидается ежедневный запуск).")
    return {
        "status": latest.get("conclusion") if latest.get("status") == "completed" else latest.get("status"),
        "run_id": latest.get("id"),
        "run_url": latest.get("html_url"),
        "created_at": latest.get("created_at"),
        "age_hours": age_hours,
        "issues": issues,
    }


def sync_github_issue(issues, report):
    if not GITHUB_TOKEN:
        return "skipped_no_token"
    path = f"/repos/{GITHUB_REPOSITORY}/issues"
    existing = github_request("GET", path, params={"state": "open", "per_page": 100})
    current = next((item for item in existing if item.get("title") == ISSUE_TITLE), None)
    if issues:
        body = (
            "Автоматический ежедневный мониторинг «Ценоскопа» обнаружил замечания.\n\n"
            "## Что требует внимания\n"
            + "\n".join(f"- {item}" for item in issues)
            + "\n\n## Сводка\n\n"
            + f"- Проверено (UTC): {report['checked_at_utc']}\n"
            + f"- Товаров: {report['products_total']}\n"
            + f"- Предложений: {report['offers_total']}\n"
            + f"- Магазины: {json.dumps(report['offers_by_shop'], ensure_ascii=False)}\n"
            + f"- Групп одинакового GTIN: {report['duplicate_gtin_groups']}\n"
            + f"- Повторных предложений магазина для товара: {report['duplicate_shop_product_groups']}\n"
            + f"- Подозрительных межмагазинных ценовых различий: {report['price_outliers_count']}\n"
            + f"- Карточек с 20+ предложениями одного магазина: {report['oversized_product_groups_count']}\n"
            + f"- Некорректной стоимости доставки: {report['invalid_delivery_prices']}\n"
            + (f"\nПоследний запуск BIGGEEK: {report.get('biggeek_import', {}).get('run_url', 'нет данных')}\n")
            + "\n> Агент работает в режиме read-only: не удаляет и не объединяет товары, не меняет цены и предложения. "
              "Совпадения и выбросы — кандидаты на ручную проверку, а не доказанные ошибки.\n"
        )
        if current:
            github_request("PATCH", f"{path}/{current['number']}", json={"body": body})
            return f"updated_issue_{current['number']}"
        created = github_request("POST", path, json={"title": ISSUE_TITLE, "body": body})
        return f"created_issue_{created.get('number')}"
    if current:
        github_request(
            "PATCH", f"{path}/{current['number']}",
            json={"state": "closed", "state_reason": "completed",
                  "body": current.get("body", "") + "\n\nАвтоматический мониторинг: все текущие проверки прошли."},
        )
        return f"closed_issue_{current['number']}"
    return "no_action"


def main():
    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(hours=36)
    products = fetch_all("products", "id,name,brand,model,category,gtin,source_id", "id.asc")
    offers = fetch_all(
        "offers",
        "id,product_id,shop_name,price,currency,availability,verified_at,delivery_price,product_url",
        "id.asc",
    )

    product_ids = {str(item["id"]) for item in products}
    by_shop, by_category = Counter(), Counter()
    stale_by_shop, invalid_prices = Counter(), []
    missing_urls, missing_verified, orphan_offers = [], [], []
    invalid_delivery, duplicate_gtin, duplicate_shop_product = [], [], []
    gtin_products = defaultdict(list)
    for product in products:
        by_category[product.get("category") or "uncategorized"] += 1
        gtin = normalize_gtin(product.get("gtin"))
        if gtin:
            gtin_products[gtin].append(product)
    for gtin, group in gtin_products.items():
        distinct_ids = {str(p["id"]) for p in group}
        if len(distinct_ids) > 1:
            duplicate_gtin.append({
                "gtin": gtin,
                "product_ids": sorted(distinct_ids),
                "names": [p.get("name") for p in group[:5]],
            })

    offers_by_product = defaultdict(list)
    shop_product_counts = Counter()
    product_by_id = {str(item["id"]): item for item in products}
    for offer in offers:
        shop = offer.get("shop_name") or "unknown"
        by_shop[shop] += 1
        product_id = str(offer.get("product_id"))
        offers_by_product[product_id].append(offer)
        shop_product_counts[(product_id, shop)] += 1
        try:
            if float(offer.get("price") or 0) <= 0:
                invalid_prices.append(offer["id"])
        except (TypeError, ValueError):
            invalid_prices.append(offer["id"])
        if not offer.get("product_url"):
            missing_urls.append(offer["id"])
        verified_dt = parse_timestamp(offer.get("verified_at"))
        if not verified_dt:
            missing_verified.append(offer["id"])
        elif verified_dt < stale_cutoff:
            stale_by_shop[shop] += 1
        if offer.get("delivery_price") is not None:
            try:
                if float(offer["delivery_price"]) < 0:
                    invalid_delivery.append(offer["id"])
            except (TypeError, ValueError):
                invalid_delivery.append(offer["id"])
        if product_id not in product_ids:
            orphan_offers.append(offer["id"])

    for (product_id, shop), count in shop_product_counts.items():
        if count > 1:
            duplicate_shop_product.append({
                "product_id": product_id, "shop": shop, "offers_count": count,
            })

    # Compare store-level medians, not individual offers. A store can publish
    # many URLs/variants for one item; comparing all of them to one pooled median
    # creates thousands of false positives. A price anomaly requires 2+ stores.
    price_outliers = []
    for product_id, group in offers_by_product.items():
        prices_by_shop = defaultdict(list)
        for offer in group:
            try:
                price = float(offer.get("price") or 0)
                if price > 0:
                    prices_by_shop[offer.get("shop_name") or "unknown"].append(price)
            except (TypeError, ValueError):
                continue
        if len(prices_by_shop) < 2:
            continue
        shop_medians = {shop: median(values) for shop, values in prices_by_shop.items() if values}
        if len(shop_medians) < 2:
            continue
        center = median(shop_medians.values())
        for shop, shop_price in shop_medians.items():
            ratio = shop_price / center if center else 1
            if ratio >= 4 or ratio <= 0.25:
                price_outliers.append({
                    "product_id": product_id,
                    "product_name": product_by_id.get(product_id, {}).get("name"),
                    "shop": shop,
                    "shop_median_price": round(shop_price, 2),
                    "cross_shop_median_price": round(center, 2),
                    "ratio_to_median": round(ratio, 2),
                })

    # Extremely large same-store groups are a stronger signal of bad product
    # identity (e.g. a shared affiliate redirect path used as source_id).
    oversized_product_groups = []
    for (product_id, shop), count in shop_product_counts.items():
        if count >= 20:
            product = product_by_id.get(product_id, {})
            oversized_product_groups.append({
                "product_id": product_id,
                "product_name": product.get("name"),
                "shop": shop,
                "offers_count": count,
                "source_id": product.get("source_id"),
            })
    oversized_product_groups.sort(key=lambda item: item["offers_count"], reverse=True)

    issues = []
    if not products:
        issues.append("Каталог товаров пуст.")
    if not offers:
        issues.append("В каталоге нет предложений магазинов.")
    if invalid_prices:
        issues.append(f"Некорректных или нулевых цен: {len(invalid_prices)}.")
    if missing_urls:
        issues.append(f"Предложений без ссылки на товар: {len(missing_urls)}.")
    if missing_verified:
        issues.append(f"Предложений без корректной даты проверки: {len(missing_verified)}.")
    if orphan_offers:
        issues.append(f"Предложений без соответствующего товара: {len(orphan_offers)}.")
    if invalid_delivery:
        issues.append(f"Некорректной или отрицательной стоимости доставки: {len(invalid_delivery)}.")
    if duplicate_gtin:
        issues.append(f"Найдено групп товаров с повторяющимся GTIN: {len(duplicate_gtin)} (кандидаты на ручное объединение).")
    if duplicate_shop_product:
        issues.append(f"Найдено повторных предложений одного магазина для товара: {len(duplicate_shop_product)} групп (проверьте варианты и URL).")
    if price_outliers:
        issues.append(f"Подозрительных межмагазинных ценовых различий: {len(price_outliers)} (медианы магазинов отличаются минимум в 4 раза).")
    if oversized_product_groups:
        examples = ", ".join(
            f"{item['product_id']} ({item['shop']}: {item['offers_count']})"
            for item in oversized_product_groups[:5]
        )
        issues.append(
            f"Карточек с 20+ предложениями одного магазина: {len(oversized_product_groups)} "
            f"(возможное ошибочное объединение; примеры product_id: {examples})."
        )
    for shop, count in sorted(stale_by_shop.items()):
        if count:
            issues.append(f"{shop}: {count} предложений не обновлялись более 36 часов.")

    biggeek = get_biggeek_workflow_health(now)
    issues.extend(biggeek["issues"])
    report = {
        "checked_at_utc": now.isoformat(),
        "read_only": True,
        "products_total": len(products),
        "offers_total": len(offers),
        "offers_by_shop": dict(sorted(by_shop.items())),
        "products_by_category": dict(sorted(by_category.items())),
        "stale_offers_by_shop_over_36h": dict(sorted(stale_by_shop.items())),
        "invalid_price_offers": len(invalid_prices),
        "offers_missing_product_url": len(missing_urls),
        "offers_missing_verified_at": len(missing_verified),
        "orphan_offers": len(orphan_offers),
        "invalid_delivery_prices": len(invalid_delivery),
        "duplicate_gtin_groups": len(duplicate_gtin),
        "duplicate_gtin_examples": duplicate_gtin[:20],
        "duplicate_shop_product_groups": len(duplicate_shop_product),
        "duplicate_shop_product_examples": duplicate_shop_product[:20],
        "price_outliers_count": len(price_outliers),
        "price_outliers_examples": price_outliers[:30],
        "oversized_product_groups_count": len(oversized_product_groups),
        "oversized_product_groups_examples": oversized_product_groups[:20],
        "biggeek_import": biggeek,
        "issues": issues,
    }

    try:
        issue_sync = sync_github_issue(issues, report)
    except Exception as exc:
        issue_sync = f"failed_{type(exc).__name__}"
        print(f"GitHub issue synchronization failed: {type(exc).__name__}", file=sys.stderr)
    report["github_issue_sync"] = issue_sync
    print(json.dumps(report, ensure_ascii=False, indent=2))

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as out:
            out.write("# Автоматический мониторинг «Ценоскопа»\n\n")
            out.write(f"- Проверено UTC: {now:%Y-%m-%d %H:%M}\n")
            out.write(f"- Товаров: **{len(products)}** · предложений: **{len(offers)}**\n")
            out.write(f"- BIGGEEK: **{biggeek['status']}**, последний запуск: {biggeek.get('age_hours', 'нет данных')} ч назад\n")
            out.write(f"- Повторяющийся GTIN: **{len(duplicate_gtin)} групп**\n")
            out.write(f"- Повторные предложения магазин/товар: **{len(duplicate_shop_product)} групп**\n")
            out.write(f"- Выбросы цен: **{len(price_outliers)}** · плохая доставка: **{len(invalid_delivery)}**\n")
            out.write(f"- Синхронизация GitHub Issue: **{issue_sync}**\n\n")
            out.write("## Магазины\n\n")
            for shop, count in sorted(by_shop.items()):
                out.write(f"- {shop}: {count} предложений; устаревших: {stale_by_shop.get(shop, 0)}\n")
            out.write("\n## Замечания\n\n")
            if issues:
                for issue in issues:
                    out.write(f"- ⚠️ {issue}\n")
            else:
                out.write("- Все проверки пройдены.\n")
            out.write("\n> Агент работает в режиме read-only. Найденные совпадения и ценовые выбросы требуют проверки и не исправляются автоматически.\n")

    return 1 if invalid_prices or missing_urls or orphan_offers or invalid_delivery else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"Catalog agent failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(2)
