#!/usr/bin/env python3
"""Discover Admitad electronics advertisers that publicly expose product-feed tools.

This scanner never accesses the user's Admitad account and never claims that a
publicly listed feed is enabled for that account. It only creates a review list.
"""
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests

BASE = "https://www.admitad.ru"
CATEGORY_URL = BASE + "/store/internet-magaziny/elektronika-i-bytovaya-tehnika/"
REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "mrstepan15251/tsenoskop")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
ISSUE_TITLE = "Новые магазины для подключения в «Ценоскоп»"
HEADERS = {
    "User-Agent": "TsenoskopCatalogBot/1.0 (+https://github.com/" + REPOSITORY + ")",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
}
GITHUB_HEADERS = {
    "Accept": "application/vnd.github+json",
    "Authorization": "Bearer " + TOKEN,
    "X-GitHub-Api-Version": "2022-11-28",
}
TIMEOUT = 25
MAX_PROGRAMS = 100
EXCLUDED_SLUGS = {"xcom-shop", "biggeek"}
SEED_PROGRAMS = [
    {"slug": "wishmaster", "name": "Wishmaster", "url": BASE + "/store/offers/wishmaster/"},
    {"slug": "hi-store-ru", "name": "Hi Store RU", "url": BASE + "/store/offers/hi-store-ru/"},
]

# Transparent conservative classification: unknown shops remain visible.
STORE_TIERS = {
    "priority": {
        "appleavenue", "e2e4online", "hi-store-ru", "ipoint-ru", "restore-2",
        "wishmaster", "xiaomi", "kotofoto-ru", "technoperry-ru", "z51ru",
        "bbk-ru", "shop-polaris-ru", "tefalru", "tefal-old",
        "weissgauff-ru-2", "redmond-ru-2", "krona", "moulinexru",
    },
    "specialist": {
        "aqara-ru", "audiomania", "formulatv-ru", "igroray-ru",
        "kinostore", "mircli", "okami-ru", "nespressopress",
        "pultru", "tion", "topradar-ru",
    },
    "exclude": {
        "aroma-buro-ru", "cosmogon", "goldapple", "maxmassage-ru",
        "revyline-ru", "yota", "internet-magazin-bilain",
        "megafon", "mts-2", "kuvalda-ru",
    },
}
EXISTING_STORE_SLUGS = {"xcom-shop", "xcom-shopru", "biggeek"}


def classify_program(program):
    slug = program.get("slug", "").lower()
    if slug in EXISTING_STORE_SLUGS:
        return {"store_tier": "existing", "store_reason": "Уже подключён или проверяется отдельно."}
    if slug in STORE_TIERS["priority"]:
        return {"store_tier": "priority", "store_reason": "Широкая электроника, IT, смартфоны или бытовая техника."}
    if slug in STORE_TIERS["specialist"]:
        return {"store_tier": "specialist", "store_reason": "Узкая профильная категория; полезен для отдельных моделей."}
    if slug in STORE_TIERS["exclude"]:
        return {"store_tier": "exclude", "store_reason": "Профиль слабо соответствует основному каталогу электроники."}
    return {"store_tier": "review", "store_reason": "Ассортимент не удалось надёжно определить по публичным данным."}


class AnchorParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self._href = None
        self._parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._parts = []

    def handle_data(self, data):
        if self._href is not None:
            self._parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join(" ".join(self._parts).split())))
            self._href = None
            self._parts = []


def decode_html(response):
    """Admitad sometimes labels UTF-8 pages with a legacy charset."""
    raw = response.content
    for encoding in ("utf-8-sig", response.apparent_encoding, response.encoding):
        if not encoding:
            continue
        try:
            return raw.decode(encoding), encoding
        except (UnicodeDecodeError, LookupError):
            pass
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def get(url):
    response = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    response.raise_for_status()
    return decode_html(response)[0]


def canonical_program_url(href):
    absolute = urljoin(BASE, href)
    parsed = urlparse(absolute)
    match = re.match(r"^/store/offers/([^/?#]+)/?", parsed.path)
    if parsed.netloc not in {"www.admitad.ru", "admitad.ru"} or not match:
        return None
    slug = match.group(1).lower()
    return slug, BASE + "/store/offers/" + slug + "/"


def discover_listing_pages(first_html):
    parser = AnchorParser()
    parser.feed(first_html)
    pages = [CATEGORY_URL]
    for href, label in parser.links:
        if label in {"2", "3", "4", "5", "След.", "Следующая"}:
            absolute = urljoin(BASE, href)
            parsed = urlparse(absolute)
            if parsed.netloc.endswith("admitad.ru") and "/store/" in parsed.path and absolute not in pages:
                pages.append(absolute)
    return pages[:6]


def discover_programs():
    first = get(CATEGORY_URL)
    listing_pages = discover_listing_pages(first)
    programs = {}
    for page_url in listing_pages:
        html = first if page_url == CATEGORY_URL else get(page_url)
        parser = AnchorParser()
        parser.feed(html)
        for href, label in parser.links:
            result = canonical_program_url(href)
            if not result:
                continue
            slug, url = result
            if slug in EXCLUDED_SLUGS or not label:
                continue
            programs.setdefault(slug, {"slug": slug, "name": label, "url": url})
            if len(programs) >= MAX_PROGRAMS:
                break
    for item in SEED_PROGRAMS:
        programs.setdefault(item["slug"], item.copy())
    return list(programs.values()), listing_pages


def inspect_program(program):
    try:
        response = requests.get(program["url"], headers=HEADERS, timeout=TIMEOUT)
        response.raise_for_status()
        html, detected_encoding = decode_html(response)
        title_match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.I | re.S)
        title = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", title_match.group(1)))).strip() if title_match else ""
        full_text = unescape(re.sub(r"<[^>]+>", " ", html))
        full_text = re.sub(r"\s+", " ", full_text).strip()
        # Only trust labels inside the program's own tools/regions/categories
        # sections; global page navigation contains unrelated labels.
        tools_match = re.search(r"Инструменты(.*?)Категории", full_text, flags=re.I | re.S)
        regions_match = re.search(r"Регионы(.*?)Инструменты", full_text, flags=re.I | re.S)
        categories_match = re.search(r"Категории(.*?)Информация о партнерской программе", full_text, flags=re.I | re.S)
        tools_text = tools_match.group(1) if tools_match else ""
        regions_text = regions_match.group(1) if regions_match else ""
        categories_text = categories_match.group(1) if categories_match else ""
        has_products_label = bool(re.search(r"(?<![А-Яа-яЁё])Товары(?![А-Яа-яЁё])", tools_text, flags=re.I))
        has_deeplink_label = bool(re.search(r"(?<![A-Za-z])Deeplink(?![A-Za-z])|Диплинк", tools_text, flags=re.I))
        has_russia = bool(re.search(r"(?<![А-Яа-яЁё])Россия(?![А-Яа-яЁё])", regions_text, flags=re.I))
        electronics_category = bool(re.search(r"Электроника и бытовая техника|Умный дом", categories_text, flags=re.I))
        has_products_tool = has_products_label and has_deeplink_label and has_russia and electronics_category
        program.update({
            "product_feed_tool_public": has_products_tool,
            "russia_publicly_listed": has_russia,
            "electronics_category_public": electronics_category,
            "public_tools_excerpt": "Товары + Deeplink" if has_products_label and has_deeplink_label else "",
            "check": "ok",
            "http_status": response.status_code,
            "final_url": response.url,
            "html_bytes": len(response.content),
            "page_title": title[:180],
            "debug_encoding": {
                "detected": detected_encoding,
                "declared": response.encoding,
                "apparent": response.apparent_encoding,
            },
            "debug_labels": {
                "products": has_products_label,
                "deeplink": has_deeplink_label,
                "russia": has_russia,
                "electronics_category": electronics_category,
                "tools_section_found": bool(tools_match),
                "regions_section_found": bool(regions_match),
                "categories_section_found": bool(categories_match),
                "utf8_products": "Товары" in html,
                "utf8_russia": "Россия" in html,
            },
        })
    except requests.RequestException as exc:
        program.update({"check": "error", "error_type": type(exc).__name__})
    return program


def github_api(method, path, **kwargs):
    if not TOKEN:
        raise RuntimeError("GITHUB_TOKEN unavailable")
    response = requests.request(
        method, "https://api.github.com" + path,
        headers=GITHUB_HEADERS, timeout=TIMEOUT, **kwargs
    )
    if not response.ok:
        raise RuntimeError("GitHub API failed with HTTP " + str(response.status_code))
    return response.json() if response.content else {}


def publish_issue(candidates, total, errors, diagnostics):
    if not TOKEN:
        return "skipped_no_token"
    path = "/repos/" + REPOSITORY + "/issues"
    open_issues = github_api("GET", path, params={"state": "open", "per_page": 100})
    current = next((item for item in open_issues if item.get("title") == ISSUE_TITLE), None)
    priority = [x for x in candidates if x.get("store_tier") == "priority"]
    specialist = [x for x in candidates if x.get("store_tier") == "specialist"]
    review = [x for x in candidates if x.get("store_tier") == "review"]
    excluded = [x for x in candidates if x.get("store_tier") == "exclude"]
    lines = [
        "Еженедельный автоматический поиск магазинов для каталога «Ценоскоп».",
        "",
        f"- Найдено программ в публичном разделе электроники: {total}",
        f"- Публично указан инструмент «Товары»: {len(candidates)}",
        f"- Приоритетных магазинов: {len(priority)}",
        f"- Специализированных: {len(specialist)}",
        f"- Требуют ручной проверки: {len(review)}",
        f"- Исключены из основной очереди: {len(excluded)}",
        f"- Ошибок проверки страниц: {errors}",
        "",
        "## Очередь подключения",
        "",
        "Приоритет — магазины с реальными альтернативами по тем же моделям и потенциально более низкой итоговой ценой с доставкой.",
        "",
    ]
    for heading, items in [
        ("Приоритет 1 — широкая электроника и бытовая техника", priority),
        ("Приоритет 2 — специализированные категории", specialist),
        ("Нужна ручная проверка ассортимента", review),
    ]:
        lines += ["### " + heading, ""]
        if not items:
            lines.append("Нет кандидатов.")
        for item in items:
            region = "Россия указана" if item.get("russia_publicly_listed") else "География не подтверждена"
            lines.append(f"- **[{item['name']}]({item['url']})** — {item['store_reason']} Товарный инструмент и Deeplink обнаружены; {region}.")
        lines.append("")
    if excluded:
        lines += ["### Исключены из основной очереди", ""]
        for item in excluded:
            lines.append(f"- {item['name']} — {item['store_reason']}")
        lines.append("")
    lines += ["", "## Диагностика контрольных страниц", ""]
    for item in diagnostics:
        labels = item.get("debug_labels", {})
        enc = item.get("debug_encoding", {})
        lines.append(
            f"- **{item['name']}**: HTTP {item.get('http_status')}; "
            f"кодировка {enc.get('detected')}; Товары={labels.get('products')}; "
            f"Deeplink={labels.get('deeplink')}; Россия={labels.get('russia')}."
        )
    lines += [
        "",
        "## Важно",
        "",
        "- Публичное наличие инструмента «Товары» не подтверждает, что фид доступен именно в аккаунте веб-мастера.",
        "- До появления реального фида и партнёрской ссылки магазин не подключается к базе.",
        "- Приоритет «Ценоскопа» — низкая итоговая цена для покупателя, включая доставку и наличие; комиссия вторична.",
        "- Бот не отправляет заявки на подключение и не использует чужие учётные данные.",
        "",
        "Проверка основана на публичном каталоге Admitad: " + CATEGORY_URL,
    ]
    body = "\n".join(lines)
    if current:
        github_api("PATCH", path + "/" + str(current["number"]), json={"body": body})
        return "updated_issue_" + str(current["number"])
    created = github_api("POST", path, json={"title": ISSUE_TITLE, "body": body})
    return "created_issue_" + str(created.get("number"))


def main():
    programs, pages = discover_programs()
    checked = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(inspect_program, item) for item in programs]
        for future in as_completed(futures):
            checked.append(future.result())
    checked.sort(key=lambda item: (not item.get("product_feed_tool_public", False), item["name"].casefold()))
    public_candidates = [item for item in checked if item.get("product_feed_tool_public")]
    for item in public_candidates:
        item.update(classify_program(item))
    candidates = [item for item in public_candidates if item.get("store_tier") != "existing"]
    errors = sum(1 for item in checked if item.get("check") != "ok")
    diagnostics = [item for item in checked if item.get("slug") in {seed["slug"] for seed in SEED_PROGRAMS}]
    issue_result = publish_issue(candidates, len(programs), errors, diagnostics)
    report = {
        "category_url": CATEGORY_URL,
        "listing_pages_checked": pages,
        "programs_discovered": len(programs),
        "program_pages_checked": len(checked),
        "programs_with_public_products_tool": len(public_candidates),
        "new_store_candidates": len(candidates),
        "priority_candidates": [x for x in candidates if x.get("store_tier") == "priority"],
        "specialist_candidates": [x for x in candidates if x.get("store_tier") == "specialist"],
        "manual_review_candidates": [x for x in candidates if x.get("store_tier") == "review"],
        "excluded_candidates": [x for x in candidates if x.get("store_tier") == "exclude"],
        "page_errors": errors,
        "issue_sync": issue_result,
        "candidates": candidates,
        "seed_diagnostics": diagnostics,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write("# Поиск новых магазинов Admitad\n\n")
            out.write(f"- Найдено программ: **{len(programs)}**\n")
            out.write(f"- Публично указан инструмент «Товары»: **{len(public_candidates)}**\n")
            out.write(f"- Новых кандидатов: **{len(candidates)}**\n")
            out.write(f"- Приоритетных: **{sum(x.get('store_tier') == 'priority' for x in candidates)}**\n")
            out.write(f"- Специализированных: **{sum(x.get('store_tier') == 'specialist' for x in candidates)}**\n")
            out.write(f"- На ручную проверку: **{sum(x.get('store_tier') == 'review' for x in candidates)}**\n")
            out.write(f"- GitHub Issue: **{issue_result}**\n\n")
            for item in candidates:
                out.write(f"- [{item['name']}]({item['url']}) — {item['store_tier']}: {item['store_reason']}\n")
            out.write("\n> Доступность фида в личном кабинете и реальные цены требуют отдельной проверки.\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("Store discovery failed: " + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        sys.exit(1)
