#!/usr/bin/env python3
"""Automated, read-only health and import monitor for the Tsenoskop catalog."""
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone, timedelta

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


def get_biggeek_workflow_health(now):
    path = f"/repos/{GITHUB_REPOSITORY}/actions/workflows/{BIGGEEK_WORKFLOW_ID}/runs"
    data = github_request("GET", path, params={"per_page": 10})
    runs = data.get("workflow_runs", [])
    if not runs:
        return {"status": "missing", "issues": ["GitHub Actions ещё не содержит запусков импорта BIGGEEK."]}
    latest = runs[0]
    created = datetime.fromisoformat(latest["created_at"].replace("Z", "+00:00"))
    age_hours = round((now - created).total_seconds() / 3600, 1)
    issues = []
    if latest.get("status") != "completed":
        issues.append(f"Последний импорт BIGGEEK ещё выполняется (статус: {latest.get('status')}).")
    elif latest.get("conclusion") != "success":
        issues.append(f"Последний импорт BIGGEEK завершился со статусом: {latest.get('conclusion')}.")
    if age_hours > 30:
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
            + (f"\nПоследний запуск BIGGEEK: {report.get('biggeek_import', {}).get('run_url', 'нет данных')}\n")
            + "\n> Агент не удаляет товары и предложения и не меняет цены. Он только проверяет данные и сообщает о проблемах.\n"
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
    products = fetch_all("products", "id,category,source_id", "id.asc")
    offers = fetch_all(
        "offers",
        "id,product_id,shop_name,price,currency,availability,verified_at,delivery_price,product_url",
        "id.asc",
    )

    product_ids = {str(item["id"]) for item in products}
    by_shop, by_category = Counter(), Counter()
    stale_by_shop, invalid_prices = Counter(), []
    missing_urls, missing_verified, orphan_offers = [], [], []
    for product in products:
        by_category[product.get("category") or "uncategorized"] += 1
    for offer in offers:
        shop = offer.get("shop_name") or "unknown"
        by_shop[shop] += 1
        try:
            if float(offer.get("price") or 0) <= 0:
                invalid_prices.append(offer["id"])
        except (TypeError, ValueError):
            invalid_prices.append(offer["id"])
        if not offer.get("product_url"):
            missing_urls.append(offer["id"])
        verified = offer.get("verified_at")
        if not verified:
            missing_verified.append(offer["id"])
        else:
            try:
                verified_dt = datetime.fromisoformat(verified.replace("Z", "+00:00"))
                if verified_dt < stale_cutoff:
                    stale_by_shop[shop] += 1
            except (TypeError, ValueError):
                missing_verified.append(offer["id"])
        if str(offer.get("product_id")) not in product_ids:
            orphan_offers.append(offer["id"])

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
            out.write(f"- Синхронизация GitHub Issue: **{issue_sync}**\n\n")
            out.write("## Магазины\n\n")
            for shop, count in sorted(by_shop.items()):
                out.write(f"- {shop}: {count} предложений; устаревших: {stale_by_shop.get(shop, 0)}\n")
            out.write("\n## Категории\n\n")
            for category, count in sorted(by_category.items()):
                out.write(f"- {category}: {count}\n")
            out.write("\n## Замечания\n\n")
            if issues:
                for issue in issues:
                    out.write(f"- ⚠️ {issue}\n")
            else:
                out.write("- Все проверки пройдены.\n")
            out.write("\n> На этом этапе агент работает в безопасном режиме: читает базу и управляет только GitHub Issue с отчётом.\n")

    # Warnings such as stale data are visible and create/update an issue, but
    # only integrity failures make the workflow red.
    # Missing verification timestamps are reported in the GitHub issue, but do not
    # fail the daily run by themselves: some retired feed rows may remain visible.
    return 1 if invalid_prices or missing_urls or orphan_offers else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"Catalog agent failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(2)
