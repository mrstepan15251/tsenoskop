#!/usr/bin/env python3
"""Stream Admitad BIGGEEK YML into Supabase in bounded batches."""
import json, os, re, sys, time
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, unquote, urlparse, urlunparse
import requests
from xml.etree import ElementTree as ET

FEED_URL = os.environ["BIGGEEK_FEED_URL"]
SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() == "true"
BATCH_SIZE = 100
SHOP = "BIGGEEK"
VERIFIED_AT = datetime.now(timezone.utc).isoformat()

def api(method, table, *, params=None, payload=None, prefer=None, extra_headers=None):
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}",
               "Content-Type": "application/json", "Accept": "application/json"}
    if prefer:
        headers["Prefer"] = prefer
    if extra_headers:
        headers.update(extra_headers)
    url = f"{SUPABASE_URL}/rest/v1/{table}"
    for attempt in range(4):
        try:
            r = requests.request(method, url, params=params, json=payload, headers=headers, timeout=90)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            if not r.ok:
                raise RuntimeError(f"Supabase {table} request failed: HTTP {r.status_code}")
            return r.json() if r.content else []
        except requests.RequestException as exc:
            if attempt == 3:
                safe_host = urlparse(SUPABASE_URL).hostname or "missing"
                raise RuntimeError(f"Network error while accessing Supabase {table} (type={type(exc).__name__}, host={safe_host})")
            time.sleep(2 ** attempt)
    return []

def norm(v):
    return re.sub(r"[^a-z0-9а-яё]+", "", str(v or "").strip().lower())

def txt(v):
    return str(v).strip() if v is not None and str(v).strip() else None

def number(v):
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None

def slug(category):
    n = (category or "").lower()
    # Match the category keys already supported by the storefront. Put
    # accessories before device names so "cases for iPhone" stay accessories.
    rules = [
        # Accessory wording must win over the device named as its compatibility target.
        (r"чехл|накладк|обложк|защитн.*(?:ст[её]кл|пластин|экран)|плёнк|пленк|ремеш|браслет|зарядн|кабел|картхолдер|бумажник|подставк|док.?станц|рюкзак|сумк|аксессуар|стилус|держател|креплен|usb.?хаб|хаб.?usb", "accessories"),
        (r"наушник|гарнитур|акустическ|колонк|динамик|аудио|микрофон", "audio"),
        (r"телевизор|медиаплеер|apple tv|tv streamer", "tv"),
        (r"ноутбук|macbook", "laptops"),
        (r"смартфон|iphone|телефон", "phones"),
        (r"планшет|ipad|электронн.*книг", "tablets"),
        (r"монитор|дисплей", "monitors"),
        (r"принтер|мфу|сканер", "printers"),
        (r"жестк|ssd|накопител|флеш|карты памяти", "storage"),
        (r"видеокарт|процессор|материнск|оперативн|комплектующ", "components"),
        (r"сервер", "servers"),
        (r"роутер|маршрутизатор|коммутатор|сетев.*(?:оборуд|устройств)", "network")]
    for pattern, value in rules:
        if re.search(pattern, n):
            return value
    return "electronics"

def get_existing():
    rows, start = [], 0
    while True:
        page = api("GET", "products", params={
            "select": "id,name,brand,model,gtin,source_id,category",
            "order": "id.asc", "limit": 1000, "offset": start})
        rows.extend(page)
        if len(page) < 1000:
            break
        start += len(page)
    gtin, brand_model_candidates, source, model_aliases = {}, {}, {}, {}
    for p in rows:
        if p.get("gtin"):
            gtin[str(p["gtin"])] = p
        if p.get("brand") and p.get("model"):
            key = norm(p["brand"]) + "|" + norm(p["model"])
            brand_model_candidates.setdefault(key, []).append(p)
            model_aliases.setdefault(norm(p["brand"]), []).append((norm(p["model"]), p))
        if p.get("source_id"):
            source[p["source_id"]] = p
    ambiguous_model_keys = {
        key for key, candidates in brand_model_candidates.items() if len(candidates) > 1
    }
    brand_model = {
        key: candidates[0] for key, candidates in brand_model_candidates.items()
        if len(candidates) == 1
    }
    return gtin, brand_model, source, model_aliases, ambiguous_model_keys

def canonical_path(o):
    """Extract the real BIGGEEK destination URL from Admitad's affiliate deeplink."""
    params = o.get("_params", {})
    candidates = [txt(params.get("productUrl"))]
    affiliate = txt(o.get("url"))
    if affiliate:
        try:
            # Admitad's affiliate link may carry the destination in ?ulp=<URL>.
            query = parse_qs(urlparse(affiliate).query)
            candidates.extend(query.get("ulp", []))
        except Exception:
            pass
    for raw in candidates:
        if not raw:
            continue
        raw = unquote(raw.strip())
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:https?://", raw):
            raw = raw.split(":", 1)[1]
        if raw.startswith("//"):
            raw = "https:" + raw
        try:
            parsed = urlparse(raw)
            host = (parsed.hostname or "").lower()
            if parsed.scheme in ("http", "https") and host in ("biggeek.ru", "www.biggeek.ru"):
                path = parsed.path.rstrip("/")
                if path and path != "/":
                    return host + path
        except Exception:
            continue
    # Relative /g/<token> redirect paths are shared across the whole feed.
    # Never use them as a product key: fall back to the stable feed offer ID.
    return "offer-id:" + str(o.get("id") or "")

def make_item(o, categories, gtin_map, brand_model_map, model_aliases, ambiguous_model_keys):
    name, price, affiliate = txt(o.get("name")), number(o.get("price")), txt(o.get("url"))
    if not name or not price or price <= 0 or not affiliate:
        return None
    brand = txt(o.get("vendor"))
    params = o.get("_params", {})
    # In this BIGGEEK feed, model/article are mostly supplied as YML <param>
    # values rather than top-level <model>/<vendorCode> elements.
    model = (txt(o.get("model")) or txt(params.get("Модель")) or
             txt(params.get("Модель товара")) or txt(params.get("model")) or
             txt(params.get("Model")))
    # Article/vendor codes are identifiers, not product model names; never use
    # them for cross-shop matching or as the product model.
    vendor_code = txt(o.get("vendorCode")) or txt(params.get("Артикул")) or txt(params.get("Код товара"))
    barcode_candidates = [txt(o.get("barcode"))]
    for key, value in params.items():
        key_norm = norm(key)
        if any(marker in key_norm for marker in ("штрихкод", "ean", "gtin", "upc", "баркод")):
            barcode_candidates.append(txt(value))
    barcode = None
    for raw_code in barcode_candidates:
        code_match = re.search(r"(?<!\d)\d{8,14}(?!\d)", raw_code or "")
        if code_match:
            barcode = code_match.group(0)
            break
    category_name = categories.get(str(o.get("categoryId") or ""), "Электроника")
    path_key = canonical_path(o)
    source_id = "biggeek:" + quote(path_key, safe="/._-")[:400]
    match = (gtin_map.get(barcode) if barcode else None)
    match_kind = "gtin" if match else None
    ambiguous_model = False
    if not match and brand and model:
        model_key = norm(brand) + "|" + norm(model)
        if model_key in ambiguous_model_keys:
            ambiguous_model = True
        else:
            candidate = brand_model_map.get(model_key)
            # Brand/model alone is not enough if the catalog category disagrees.
            if candidate and candidate.get("category") == slug(category_name):
                match = candidate
                match_kind = "brand_model_exact"
    # Relaxed substring matching is intentionally disabled: short or partial
    # model names can merge distinct variants (storage, generation, accessories).
    # Re-enable only after a normalized model+variant matcher is independently tested.
    image = params.get("productPicture") or params.get("extra_picture")
    if image and ":" in image:
        image = image.split(":", 1)[1]
    specs = {"source": "Admitad BIGGEEK", "feed_category_id": txt(o.get("categoryId")),
             "feed_category": category_name, "article": params.get("Артикул"),
             "parameters": params, "image_urls": [image] if image else []}
    return {"source_id": source_id, "name": name, "brand": brand, "model": model,
            "gtin": barcode, "category": slug(category_name), "specifications": specs,
            "price": price, "old_price": number(o.get("oldprice")),
            "currency": "RUB" if (txt(o.get("currencyId")) or "RUB") == "RUR" else (txt(o.get("currencyId")) or "RUB"),
            "product_url": affiliate,
            "availability": "out_of_stock" if txt(o.get("available")) == "false" else "in_stock",
            "path_key": path_key, "match": match, "match_kind": match_kind,
            "ambiguous_model": ambiguous_model}

def write_batch(items, gtin_map, brand_model_map, source_map, ambiguous_model_keys):
    groups = {}
    for x in items:
        match = x["match"]
        key = "id:" + str(match["id"]) if match else "src:" + x["source_id"]
        groups.setdefault(key, {"match": match, "first": x, "items": []})["items"].append(x)
    product_rows = []
    for key, group in groups.items():
        x = group["first"]
        if not group["match"]:
            product_rows.append({k: x[k] for k in ("source_id", "name", "brand", "model", "gtin", "category", "specifications")})
    id_by_key = {key: group["match"]["id"] for key, group in groups.items() if group["match"]}
    if product_rows:
        saved = api("POST", "products", params={"on_conflict": "source_id"},
                    payload=product_rows, prefer="resolution=merge-duplicates,return=representation")
        returned = {row["source_id"]: row for row in saved}
        for key, group in groups.items():
            if group["match"]:
                continue
            row = returned.get(group["first"]["source_id"]) or source_map.get(group["first"]["source_id"])
            if not row:
                raise RuntimeError("Product upsert returned no product identifier")
            id_by_key[key] = row["id"]
            source_map[row["source_id"]] = row
            if row.get("gtin"):
                gtin_map[str(row["gtin"])] = row
            if row.get("brand") and row.get("model"):
                model_key = norm(row["brand"]) + "|" + norm(row["model"])
                existing = brand_model_map.get(model_key)
                if model_key in ambiguous_model_keys:
                    pass
                elif existing and existing.get("id") != row.get("id"):
                    brand_model_map.pop(model_key, None)
                    ambiguous_model_keys.add(model_key)
                else:
                    brand_model_map[model_key] = row
    offer_rows = {}
    for key, group in groups.items():
        product_id = id_by_key.get(key)
        if not product_id:
            raise RuntimeError("Unable to resolve product identifier")
        for x in group["items"]:
            row = {"product_id": product_id, "shop_name": SHOP, "price": x["price"],
                   "old_price": x["old_price"], "currency": x["currency"],
                   "product_url": x["product_url"], "availability": x["availability"],
                   "verified_at": VERIFIED_AT}
            offer_rows[str(product_id) + "|" + x["product_url"]] = row
    saved = api("POST", "offers", params={"on_conflict": "product_id,shop_name,product_url"},
                payload=list(offer_rows.values()),
                prefer="resolution=merge-duplicates,return=minimal")
    return len(offer_rows), len(product_rows)

def main():
    raw_feed_url = FEED_URL.strip()
    # GitHub secrets are sometimes saved without the URL scheme.
    if "://" not in raw_feed_url:
        raw_feed_url = "https://" + raw_feed_url
    parsed = urlparse(raw_feed_url)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in ("export.admitad.ru", "export.admitad.com"):
        raise RuntimeError(f"BIGGEEK feed host/protocol validation failed (scheme={parsed.scheme or 'missing'}, host={parsed.hostname or 'missing'})")
    # Admitad may provide an http download link; upgrade it before sending credentials.
    if parsed.scheme == "http":
        parsed = parsed._replace(scheme="https")
        feed_url = urlunparse(parsed)
    feed_url = urlunparse(parsed)
    gtin_map, brand_model_map, source_map, model_aliases, ambiguous_model_keys = get_existing()
    categories, batch = {}, []
    counts = {"feed_offer_count": 0, "valid_offer_count": 0, "category_count": 0,
              "offer_upsert_rows_submitted": 0, "product_upsert_rows_submitted": 0}
    groups_seen, matched_seen, new_seen = set(), set(), set()
    diagnostics = {"offers_with_barcode": 0, "offers_with_brand_model": 0,
                   "gtin_matches": 0, "exact_brand_model_matches": 0,
                   "relaxed_model_matches": 0, "ambiguous_model_candidates": 0}
    top_level_field_counts, parameter_key_counts, sample_offer_fields = {}, {}, []
    model_article_samples = []
    with requests.get(feed_url, headers={"Accept": "application/xml, text/xml"},
                      stream=True, timeout=(30, 180), allow_redirects=False) as response:
        if response.status_code != 200:
            raise RuntimeError(f"Admitad feed request failed: HTTP {response.status_code}")
        response.raw.decode_content = True
        stack = []
        shop_name = None
        current_offer = None
        for event, elem in ET.iterparse(response.raw, events=("start", "end")):
            tag = elem.tag.rsplit("}", 1)[-1]
            if event == "start":
                stack.append(tag)
                if tag == "offer" and len(stack) >= 3 and stack[-2] == "offers":
                    counts["feed_offer_count"] += 1
                    current_offer = {"id": elem.attrib.get("id"), "_params": {}}
                elif tag == "category" and len(stack) >= 3 and stack[-2] == "categories":
                    current_offer = current_offer
                elif tag == "param" and current_offer is not None and stack[-2:] == ["offer", "param"]:
                    current_offer["_param_name"] = elem.attrib.get("name")
                continue
            parent = stack[-2] if len(stack) >= 2 else ""
            value = (elem.text or "").strip()
            if tag == "name" and stack[-2:] == ["shop", "name"]:
                shop_name = value
            elif tag == "category" and parent == "categories":
                if value:
                    categories[elem.attrib.get("id", "")] = value
                counts["category_count"] += 1
            elif current_offer is not None and parent == "offer" and tag in (
                "name", "vendor", "model", "barcode", "vendorCode", "price",
                "oldprice", "currencyId", "categoryId", "url", "available"):
                current_offer[tag] = value
                top_level_field_counts[tag] = top_level_field_counts.get(tag, 0) + 1
            elif current_offer is not None and tag == "param" and parent == "offer":
                pname = current_offer.pop("_param_name", None)
                if pname and value:
                    current_offer["_params"][pname] = value
                    parameter_key_counts[pname] = parameter_key_counts.get(pname, 0) + 1
            elif tag == "offer" and parent == "offers" and current_offer is not None:
                if len(model_article_samples) < 25 and (current_offer.get("_params", {}).get("Модель") or current_offer.get("_params", {}).get("Артикул")):
                    p = current_offer.get("_params", {})
                    model_article_samples.append({"vendor": txt(current_offer.get("vendor")), "name": txt(current_offer.get("name")), "model_param": txt(p.get("Модель")), "article_param": txt(p.get("Артикул"))})
                if len(sample_offer_fields) < 5:
                    sample_offer_fields.append({
                        "vendor": txt(current_offer.get("vendor")),
                        "model": txt(current_offer.get("model")),
                        "vendorCode": txt(current_offer.get("vendorCode")),
                        "barcode_present": bool(txt(current_offer.get("barcode"))),
                        "param_keys": sorted(current_offer.get("_params", {}).keys())[:30]
                    })
                item = make_item(current_offer, categories, gtin_map, brand_model_map, model_aliases, ambiguous_model_keys)
                if item:
                    counts["valid_offer_count"] += 1
                    if item["gtin"]:
                        diagnostics["offers_with_barcode"] += 1
                    if item["brand"] and item["model"]:
                        diagnostics["offers_with_brand_model"] += 1
                    if item["match_kind"] == "gtin":
                        diagnostics["gtin_matches"] += 1
                    elif item["match_kind"] == "brand_model_exact":
                        diagnostics["exact_brand_model_matches"] += 1
                    elif item["match_kind"] == "brand_model_relaxed":
                        diagnostics["relaxed_model_matches"] += 1
                    if item["ambiguous_model"]:
                        diagnostics["ambiguous_model_candidates"] += 1
                    key = ("id:" + str(item["match"]["id"])) if item["match"] else ("src:" + item["source_id"])
                    groups_seen.add(key)
                    (matched_seen if item["match"] else new_seen).add(key)
                    if not DRY_RUN:
                        batch.append(item)
                        if len(batch) >= BATCH_SIZE:
                            saved, products = write_batch(batch, gtin_map, brand_model_map, source_map, ambiguous_model_keys)
                            counts["offer_upsert_rows_submitted"] += saved
                            counts["product_upsert_rows_submitted"] += products
                            batch.clear()
                current_offer = None
                elem.clear()
            if tag == "category":
                elem.clear()
            if stack:
                stack.pop()
    if not shop_name or "биг гик" not in shop_name.lower():
        raise RuntimeError("Feed identity validation failed; no data was imported")
    if not DRY_RUN and batch:
        saved, products = write_batch(batch, gtin_map, brand_model_map, source_map, ambiguous_model_keys)
        counts["offer_upsert_rows_submitted"] += saved
        counts["product_upsert_rows_submitted"] += products
    result = {"ok": True, "stage": "dry_run" if DRY_RUN else "import_complete",
              "shop_name": shop_name, **counts, "unique_product_groups": len(groups_seen),
              "matched_existing_products": len(matched_seen), "new_product_groups": len(new_seen),
              "dry_run": DRY_RUN, "matching_diagnostics": diagnostics,
              "feed_structure": {"top_level_field_counts": top_level_field_counts,
                                 "parameter_key_counts": parameter_key_counts,
                                 "sample_offer_fields": sample_offer_fields,
                                 "model_article_samples": model_article_samples}}
    print(json.dumps(result, ensure_ascii=False))
if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never print request exceptions verbatim: they may contain the secret feed URL.
        safe_message = str(exc)[:240] if isinstance(exc, RuntimeError) else type(exc).__name__
        print(json.dumps({"ok": False, "error": safe_message}, ensure_ascii=False))
        sys.exit(1)
