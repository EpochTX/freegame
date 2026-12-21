#!/usr/bin/env python3
"""FreeGame Radar: Epic + Steam -> Bark (iOS) and ntfy (Android)."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import html
from http.client import HTTPException
import io
import ipaddress
import json
import os
import re
import tempfile
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlparse, urlsplit, urlunsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
SENT_FILE = ROOT / "data" / "sent.json"
CURRENT_FILE = ROOT / "data" / "current.json"
OUTPUT_FILE = ROOT / "FREE_GAMES.md"
FIRST_SEEN_FILE = ROOT / "data" / "first_seen.json"
EXPIRED_FILE = ROOT / "data" / "expired.json"
ARCHIVE_DAYS = 60
ARCHIVE_LIMIT = 80
STATE_MAX_ENTRIES = 2000
MAX_CATALOG_BYTES = 5 * 1024 * 1024
MAX_PUSH_RESPONSE_BYTES = 64 * 1024
CLOCK_SKEW_GRACE = timedelta(minutes=5)
HTTP_MAX_ATTEMPTS = 3
TRANSIENT_HTTP_CODES = frozenset({
    408, 425, 429, 500, 502, 503, 504,
    520, 521, 522, 523, 524, 525, 526, 530,
})
GAMERPOWER = "https://www.gamerpower.com/api/giveaways"
EPIC_API = "https://store-site-backend-static-ipv4.ak.epicgames.com/freeGamesPromotions"
EPIC_API_FALLBACK = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
STEAM_STORE_SEARCH_API = "https://store.steampowered.com/search/results/"
USER_AGENT = "EpochTX-FreeGame-Radar/1.0 (+https://github.com/EpochTX/freegame)"
UTC = timezone.utc

SLUG_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{1,120}")
EPIC_MYSTERY_TITLE_RE = re.compile(r"^\s*(?:mystery\s+game\b|神秘游戏)", re.I)
EPIC_PLACEHOLDER_SLUG_RE = re.compile(
    r"(?:^|[-_])mystery[-_]?game\d*(?:$|[-_])|^[0-9a-f]{32}$",
    re.I,
)
GAMERPOWER_REJECT_TITLE_RE = re.compile(
    r"\b(free weekend|weekend trial|playtest|free trial|demo|beta test|open beta|closed beta|alpha test|dlc|loot|in.game|cosmetic|skins?)\b"
)
GAMERPOWER_REJECT_DESC_RE = re.compile(r"free weekend|limited.time free to play|free trial")
STEAM_ROW_RE = re.compile(r'<a\b[^>]*class="search_result_row[^"]*"[^>]*>.*?</a>', re.S)
STEAM_APPID_RE = re.compile(r'data-ds-appid="(\d+)"')
STEAM_TITLE_RE = re.compile(r'<span\s+class="title">(.*?)</span>', re.S)
STEAM_DISCOUNT_BLOCK_RE = re.compile(
    r'<div\b[^>]*class="[^"]*search_discount_block[^"]*"[^>]*>',
    re.S,
)
STEAM_PRICE_FINAL_RE = re.compile(r'data-price-final="(\d+)"')
STEAM_DISCOUNT_PCT_RE = re.compile(r'data-discount="(\d+)"')
COUNTRY_RE = re.compile(r"[A-Z]{2}")
LOCALE_RE = re.compile(r"[a-z]{2}-[A-Z]{2}")
TZ_SUFFIX_RE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2})$", re.I)
NAIVE_DATETIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?")
NAIVE_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
NTFY_TOPIC_RE = re.compile(r"[A-Za-z0-9_-]{20,100}")
FINGERPRINT_SUFFIX_RE = re.compile(
    r"(?:\s*\((?:steam|epic(?:\s+games(?:\s+store)?)?)\))?\s*(?:key\s*)?(?:giveaway|free game)\s*$"
)
FINGERPRINT_PLATFORM_RE = re.compile(r"\s*\((?:steam|epic(?:\s+games(?:\s+store)?)?)\)\s*$")
BARK_PLACEHOLDER_SEGMENTS = frozenset({
    "title",
    "subtitle",
    "body",
    "标题",
    "副标题",
    "内容",
    "推送标题",
    "推送内容",
    "这里改成你自己的推送内容",
})
NON_WORD_RE = re.compile(r"[^\w]+", flags=re.UNICODE)
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
DNS_TLD_RE = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{2,59}")
UNSAFE_URL_CHARS = {
    " ": "%20",
    "(": "%28",
    ")": "%29",
    "<": "%3C",
    ">": "%3E",
    '"': "%22",
    "'": "%27",
    "`": "%60",
    "[": "%5B",
    "]": "%5D",
    "\\": "%5C",
}


def utc_now() -> datetime:
    return datetime.now(UTC)


def parse_date(raw: str | None) -> datetime | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned in {"N/A", "Unknown"}:
        return None
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except (ValueError, TypeError):
        return None


def _read_bounded(response, limit: int) -> bytes:
    try:
        body = response.read(limit + 1)
    except TypeError:
        body = response.read()
    if len(body) > limit:
        raise ValueError("响应体超出大小限制")
    return body


def _is_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_disallowed_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if ":" in host or "." not in host:
            return True
        tld = host.rsplit(".", 1)[-1]
        return not bool(DNS_TLD_RE.fullmatch(tld))
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and _is_non_public_ip(mapped):
        return True
    return _is_non_public_ip(ip)


def _escape_url_part(part: str) -> str:
    return "".join(UNSAFE_URL_CHARS.get(ch, ch) for ch in part)


def sanitize_http_url(raw_url: str) -> str:
    """Validate an external HTTPS URL and encode characters that break Markdown links."""
    if not isinstance(raw_url, str):
        raise ValueError("活动链接必须是 HTTPS URL")
    cleaned = raw_url.strip()
    if not cleaned or CONTROL_CHARS_RE.search(cleaned):
        raise ValueError("活动链接包含非法控制字符或为空")
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        raise ValueError("活动链接格式不正确") from None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("活动链接必须是完整的 HTTPS URL")
    if _is_disallowed_host(parsed.hostname):
        raise ValueError("活动链接主机名不受允许")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((
        "https",
        netloc,
        _escape_url_part(parsed.path),
        _escape_url_part(parsed.query),
        _escape_url_part(parsed.fragment),
    ))


class VerifiedPlatforms(set):
    """Set of verified platform names carrying optional per-source verification details."""

    def __init__(self, iterable=(), sources: set[str] | None = None):
        super().__init__(iterable)
        self.sources: set[str] = set(sources or ())


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _retry_delay(attempt: int, exc: Exception | None = None, base: float = 1.5) -> float:
    if isinstance(exc, HTTPError) and exc.headers is not None:
        retry_after = exc.headers.get("Retry-After")
        if isinstance(retry_after, str) and retry_after.strip().isdigit():
            return max(0.5, min(5.0, float(retry_after.strip())))
    return base * (attempt + 1)


def _decode_json_body(body: bytes):
    if body.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
            body = gz.read(MAX_CATALOG_BYTES + 1)
        if len(body) > MAX_CATALOG_BYTES:
            raise ValueError("响应体超出大小限制")
    return json.loads(body.decode("utf-8-sig"))


def fetch_json(url: str):
    """Return JSON with transient retries; HTTP 201 means GamerPower has no offers."""
    error: Exception | None = None
    for attempt in range(HTTP_MAX_ATTEMPTS):
        try:
            request = Request(url, headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            })
            with urlopen(request, timeout=20) as response:
                body = _read_bounded(response, MAX_CATALOG_BYTES)
                if response.status == 201 or not body.strip():
                    return []
                return _decode_json_body(body)
        except HTTPError as exc:
            exc.close()
            error = exc
            if attempt < HTTP_MAX_ATTEMPTS - 1 and exc.code in TRANSIENT_HTTP_CODES:
                time.sleep(_retry_delay(attempt, exc))
                continue
            break
        except (URLError, HTTPException, TimeoutError, OSError, ValueError, gzip.BadGzipFile) as exc:
            error = exc
            if isinstance(exc, ValueError) and "超出大小限制" in str(exc):
                break
            if attempt < HTTP_MAX_ATTEMPTS - 1:
                time.sleep(_retry_delay(attempt))
    if isinstance(error, HTTPError):
        raise RuntimeError(f"数据源请求失败：HTTP {error.code}") from error
    raise RuntimeError(f"数据源请求失败：{type(error).__name__}") from error


def _epic_custom_attr(item: dict, key: str) -> str | None:
    attrs = item.get("customAttributes")
    if not isinstance(attrs, list):
        return None
    for attr in attrs:
        if isinstance(attr, dict) and attr.get("key") == key:
            value = attr.get("value")
            if isinstance(value, str):
                return value.strip()
    return None


def _is_epic_vaulted(item: dict) -> bool:
    categories = item.get("categories")
    if isinstance(categories, list):
        for cat in categories:
            if isinstance(cat, dict) and str(cat.get("path") or "").strip().lower() == "freegames/vaulted":
                return True
    attrs = item.get("customAttributes")
    if isinstance(attrs, list):
        for attr in attrs:
            if isinstance(attr, dict) and str(attr.get("key") or "").startswith("com.epicgames.app.freegames.vault."):
                return True
    return False


def _epic_primary_slug_candidates(item: dict) -> list[tuple[str, str]]:
    default_route = "bundles" if str(item.get("offerType") or "").strip().upper() == "BUNDLE" else "p"
    offer_mappings = item.get("offerMappings") or []
    catalog_ns = item.get("catalogNs")
    catalog_mappings = (catalog_ns.get("mappings") or []) if isinstance(catalog_ns, dict) else []
    mappings = [m for m in (*offer_mappings, *catalog_mappings) if isinstance(m, dict)]

    preferred: list[tuple[str, str]] = []
    secondary: list[tuple[str, str]] = []
    for mapping in mappings:
        slug = mapping.get("pageSlug")
        if not isinstance(slug, str):
            continue
        cleaned = slug.strip().removesuffix("/home")
        page_type = str(mapping.get("pageType") or "").strip().lower()
        if page_type == "bundle":
            preferred.append(("bundles", cleaned))
        elif page_type == "producthome":
            preferred.append(("p", cleaned))
        else:
            secondary.append((default_route, cleaned))

    candidates = preferred + secondary
    for raw_slug in (item.get("productSlug"), _epic_custom_attr(item, "com.epicgames.app.productSlug")):
        if isinstance(raw_slug, str):
            cleaned = raw_slug.strip().removesuffix("/home")
            if cleaned and cleaned != "[]":
                candidates.append((default_route, cleaned))
    return candidates


def _is_unrevealed_epic_mystery(item: dict) -> bool:
    title = str(item.get("title") or "").strip()
    if not EPIC_MYSTERY_TITLE_RE.search(title):
        return False
    return not any(SLUG_RE.fullmatch(slug) for _, slug in _epic_primary_slug_candidates(item))


def epic_link(item: dict, locale: str) -> str:
    candidates = _epic_primary_slug_candidates(item)
    default_route = "bundles" if str(item.get("offerType") or "").strip().upper() == "BUNDLE" else "p"
    url_slug = item.get("urlSlug")
    if isinstance(url_slug, str):
        cleaned = url_slug.strip().removesuffix("/home")
        if cleaned and not EPIC_PLACEHOLDER_SLUG_RE.search(cleaned):
            candidates.append((default_route, cleaned))
    for route, slug in candidates:
        if isinstance(slug, str) and SLUG_RE.fullmatch(slug):
            return f"https://store.epicgames.com/{locale}/{route}/{slug}"
    return "https://store.epicgames.com/" + locale + "/browse?" + urlencode(
        {"q": str(item.get("title") or ""), "sortBy": "relevancy"}
    )


def _is_epic_free_promo(promo: dict, now: datetime) -> tuple[datetime, datetime] | None:
    start, end = parse_date(promo.get("startDate")), parse_date(promo.get("endDate"))
    if not (start and end and start <= now < end):
        return None
    discount_setting = promo.get("discountSetting")
    if isinstance(discount_setting, dict):
        dtype = str(discount_setting.get("discountType") or "").strip().upper()
        pct = discount_setting.get("discountPercentage")
        if dtype == "PERCENTAGE" and _is_number(pct) and pct != 0:
            return None
    return start, end


def parse_epic(data: dict, now: datetime, locale: str) -> list[dict]:
    # Unexpected response shapes must not be treated as an empty promotion list.
    if not isinstance(data, dict):
        raise ValueError("Epic 促销接口响应格式异常")
    root_data = data.get("data")
    catalog = root_data.get("Catalog") if isinstance(root_data, dict) else None
    search_store = catalog.get("searchStore") if isinstance(catalog, dict) else None
    elements = search_store.get("elements") if isinstance(search_store, dict) else None
    if not isinstance(elements, list):
        raise ValueError("Epic 促销接口缺少活动列表")
    found_with_rank: list[tuple[int, dict]] = []
    for item in elements:
        if not isinstance(item, dict):
            continue
        raw_price = item.get("price")
        price = (raw_price.get("totalPrice") if isinstance(raw_price, dict) else None) or {}
        original_price = price.get("originalPrice")
        discount_price = price.get("discountPrice")
        is_paid_to_free = (
            _is_number(original_price)
            and original_price > 0
            and _is_number(discount_price)
            and discount_price == 0
        )
        # Holiday Sale / Mega Sale mystery games use vaulted wrapper offers with originalPrice == 0.
        is_vaulted_free = (
            _is_epic_vaulted(item)
            and _is_number(discount_price)
            and discount_price == 0
            and not _is_unrevealed_epic_mystery(item)
        )
        if not (is_paid_to_free or is_vaulted_free):
            continue  # Ignore permanently free games, unrevealed teasers, and paid games.
        promotions = item.get("promotions")
        groups = (promotions.get("promotionalOffers") if isinstance(promotions, dict) else None) or []
        matched = False
        for group in groups:
            if not isinstance(group, dict):
                continue
            for promo in (group.get("promotionalOffers") or []):
                if not isinstance(promo, dict):
                    continue
                window = _is_epic_free_promo(promo, now)
                if window is None:
                    continue
                start, end = window
                identifier = str(item.get("id") or item.get("productSlug") or item.get("title"))
                game = {
                    "id": f"epic:{identifier}:{start.date().isoformat()}",
                    "platform": "Epic",
                    "title": str(item.get("title") or "未知游戏"),
                    "url": epic_link(item, locale),
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "note": "Epic 官方限时免费；领取时请核对账号所在地区。",
                }
                # Prefer full catalog offers (originalPrice > 0) if both wrapper and base appear.
                found_with_rank.append((0 if is_paid_to_free else 1, game))
                matched = True
                break
            if matched:
                break
    found_with_rank.sort(key=lambda pair: pair[0])
    deduped: list[dict] = []
    seen_fps: set[str] = set()
    for _, game in found_with_rank:
        fp = game_fingerprint(game)
        if fp in seen_fps:
            continue
        seen_fps.add(fp)
        deduped.append(game)
    return deduped


def parse_gamerpower(data, platform: str) -> list[dict]:
    if isinstance(data, dict):
        status_message = str(data.get("status_message") or "").lower()
        if data.get("status") == 0 and "no active giveaways" in status_message:
            return []
        raise ValueError("GamerPower 响应格式异常")
    if not isinstance(data, list):
        raise ValueError("GamerPower 响应格式异常")
    found = []
    for item in data:
        if not isinstance(item, dict) or str(item.get("type", "")).lower() != "game":
            continue
        raw_status = str(item.get("status") or "").strip().lower()
        if raw_status and raw_status != "active":
            continue
        listed_platforms = str(item.get("platforms", "")).lower()
        if platform == "Steam":
            if "steam" not in listed_platforms:
                continue
        else:
            if "epic games store" not in listed_platforms:
                continue
            # Ignore Epic mobile-only (Android/iOS without PC) giveaways in PC fallback.
            if ("android" in listed_platforms or "ios" in listed_platforms) and "pc" not in listed_platforms:
                continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        # Ignore rentals, free weekends, demos and common DLC/loot false positives.
        description = str(item.get("description") or "").lower()
        if (GAMERPOWER_REJECT_TITLE_RE.search(title.lower())
                or GAMERPOWER_REJECT_DESC_RE.search(description)):
            continue
        raw_link = str(item.get("open_giveaway_url") or item.get("gamerpower_url") or "")
        try:
            safe_link = sanitize_http_url(raw_link)
        except ValueError:
            continue
        parsed = urlparse(safe_link)
        if parsed.scheme != "https" or not (
            parsed.hostname == "gamerpower.com" or
            (parsed.hostname or "").endswith(".gamerpower.com")
        ):
            continue
        identifier = str(item.get("id") or "")
        if not identifier:
            continue
        found.append({
            "id": f"{platform.lower()}:gamerpower:{identifier}",
            "platform": platform,
            "title": title,
            "url": safe_link,
            "end": str(item.get("end_date") or ""),
            "note": "GamerPower 第三方活动；可能需领码、额外账号或满足地区条件。",
        })
    return found


def get_gamerpower(platform: str):
    slug = "steam" if platform == "Steam" else "epic-games-store"
    url = GAMERPOWER + "?" + urlencode({"platform": slug, "type": "game", "sort-by": "date"})
    return parse_gamerpower(fetch_json(url), platform)


def parse_steam_store_search(data) -> list[dict]:
    """Parse Steam Store's official search JSON for 100%-off free-to-keep base games."""
    if not isinstance(data, dict) or not isinstance(data.get("results_html"), str):
        raise ValueError("Steam 商店接口响应格式异常")
    found: list[dict] = []
    seen_appids: set[str] = set()
    for row in STEAM_ROW_RE.findall(data["results_html"]):
        appid_match = STEAM_APPID_RE.search(row)
        discount_match = STEAM_DISCOUNT_BLOCK_RE.search(row)
        title_match = STEAM_TITLE_RE.search(row)
        if not (appid_match and discount_match and title_match):
            continue
        block = discount_match.group(0)
        price_match = STEAM_PRICE_FINAL_RE.search(block)
        pct_match = STEAM_DISCOUNT_PCT_RE.search(block)
        if not (price_match and pct_match and price_match.group(1) == "0" and pct_match.group(1) == "100"):
            continue
        appid = appid_match.group(1)
        if appid in seen_appids:
            continue
        title = html.unescape(re.sub(r"<[^>]+>", "", title_match.group(1))).strip()
        if not title or GAMERPOWER_REJECT_TITLE_RE.search(title.lower()):
            continue
        seen_appids.add(appid)
        found.append({
            "id": f"steam:store:{appid}",
            "platform": "Steam",
            "title": title,
            "url": f"https://store.steampowered.com/app/{appid}/",
            "end": "",
            "note": "Steam 商店官方限时免费入库；领取资格与截止时间以商店页面为准。",
        })
    return found


def get_steam_store_free() -> list[dict]:
    url = STEAM_STORE_SEARCH_API + "?" + urlencode({
        "query": "",
        "start": 0,
        "count": 50,
        "maxprice": "free",
        "specials": 1,
        "category1": 998,
        "cc": "us",
        "l": "schinese",
        "infinite": 1,
    })
    return parse_steam_store_search(fetch_json(url))


def fetch_epic_official(country: str, locale: str, now: datetime) -> list[dict]:
    query = urlencode({"locale": locale, "country": country, "allowCountries": country})
    last_error: Exception | None = None
    for endpoint in (EPIC_API, EPIC_API_FALLBACK):
        try:
            return parse_epic(fetch_json(f"{endpoint}?{query}"), now, locale)
        except (RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


def _dedupe_games(games: list[dict]) -> list[dict]:
    unique_by_id: dict[str, dict] = {}
    seen_fps: set[str] = set()
    for game in games:
        gid = game["id"]
        fp = game_fingerprint(game)
        if gid in unique_by_id or fp in seen_fps:
            continue
        unique_by_id[gid] = game
        seen_fps.add(fp)
    return sorted(unique_by_id.values(), key=lambda g: (g["platform"], g["title"].casefold()))


def collect_games(now: datetime) -> tuple[list[dict], list[str], set[str]]:
    country = os.environ.get("EPIC_COUNTRY", "CN").strip().upper() or "CN"
    locale = os.environ.get("EPIC_LOCALE", "zh-CN").strip() or "zh-CN"
    if not COUNTRY_RE.fullmatch(country) or not LOCALE_RE.fullmatch(locale):
        raise ValueError("EPIC_COUNTRY / EPIC_LOCALE 配置不正确")
    errors = []
    successes = 0
    verified_platforms: set[str] = set()
    verified_sources: set[str] = set()
    games = []

    with ThreadPoolExecutor(max_workers=4) as pool:
        epic_future = pool.submit(fetch_epic_official, country, locale, now)
        epic_us_future = (
            pool.submit(fetch_epic_official, "US", locale, now)
            if country != "US"
            else None
        )
        steam_store_future = pool.submit(get_steam_store_free)
        steam_gp_future = pool.submit(get_gamerpower, "Steam")

        epic_games: list[dict] = []
        epic_official_ok = False
        epic_error: Exception | None = None
        try:
            epic_games.extend(epic_future.result())
            epic_official_ok = True
        except (RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:
            epic_error = exc

        if epic_us_future is not None:
            try:
                us_games = epic_us_future.result()
                existing_ids = {g["id"] for g in epic_games}
                existing_fps = {game_fingerprint(g) for g in epic_games}
                existing_urls = {g["url"] for g in epic_games if "/browse?" not in g.get("url", "")}
                for us_game in us_games:
                    if (
                        us_game["id"] in existing_ids
                        or game_fingerprint(us_game) in existing_fps
                        or ("/browse?" not in us_game.get("url", "") and us_game["url"] in existing_urls)
                    ):
                        continue
                    tagged = dict(us_game)
                    tagged["note"] = (
                        f"Epic 官方限时免费（{country} 地区暂未开放，请核对账号地区，如美区/港区）。"
                    )
                    epic_games.append(tagged)
                    existing_ids.add(tagged["id"])
                    existing_fps.add(game_fingerprint(tagged))
                    if "/browse?" not in tagged.get("url", ""):
                        existing_urls.add(tagged["url"])
                if not epic_official_ok:
                    epic_official_ok = True
                    errors.append(f"Epic {country} 地区查询失败，已使用美区官方数据补充。")
            except (RuntimeError, ValueError, TypeError, AttributeError, KeyError):
                pass

        if epic_official_ok:
            if epic_games:
                games.extend(epic_games)
                successes += 1
                verified_platforms.add("Epic")
                verified_sources.add("epic:official")
            else:
                # Epic has run continuous free promotions since 2018; if official returns 0,
                # cross-check GamerPower so future API schema changes degrade safely.
                try:
                    fallback_epic = get_gamerpower("Epic")
                except (RuntimeError, ValueError, TypeError):
                    successes += 1
                    errors.append("Epic 官方接口返回 0 个活动且备用接口检查失败，暂不判定旧活动失效。")
                else:
                    successes += 1
                    if fallback_epic:
                        games.extend(fallback_epic)
                        errors.append(
                            "Epic 官方接口未解析到有效限免，已回退至 GamerPower 备用数据源，可能与官方活动略有差异。"
                        )
                    else:
                        verified_platforms.add("Epic")
                        verified_sources.add("epic:official")
        else:
            errors.append(f"Epic 官方接口失败：{type(epic_error).__name__}")
            try:
                games.extend(get_gamerpower("Epic"))
                successes += 1
                errors.append("Epic 已使用 GamerPower 备用数据源，可能与官方活动略有差异。")
            except (RuntimeError, ValueError, TypeError) as fallback_exc:
                errors.append(f"Epic 备用接口失败：{type(fallback_exc).__name__}")

        steam_store_ok = False
        steam_gp_ok = False
        try:
            games.extend(steam_store_future.result())
            steam_store_ok = True
            verified_sources.add("steam:store")
        except (RuntimeError, ValueError, TypeError) as exc:
            errors.append(f"Steam 官方商店接口失败：{type(exc).__name__}")

        try:
            games.extend(steam_gp_future.result())
            steam_gp_ok = True
            verified_platforms.add("Steam")
            verified_sources.add("steam:gamerpower")
        except (RuntimeError, ValueError, TypeError) as exc:
            errors.append(f"Steam 数据源失败：{type(exc).__name__}")

        if steam_gp_ok or steam_store_ok:
            successes += 1

    if not successes:
        raise RuntimeError("所有来源均不可用，取消更新以免覆盖有效状态")
    verified = VerifiedPlatforms(verified_platforms, sources=verified_sources)
    return _dedupe_games(games), errors, verified


def record_first_seen(
    games: list[dict],
    now: datetime,
    retained_ids: set[str] | None = None,
) -> dict[str, str]:
    """Persist when this radar first recorded each giveaway, across scan gaps.

    Pre-existing games receive their first tracked timestamp on upgrade; this
    cannot reconstruct the actual first appearance before tracking was added.
    """
    if FIRST_SEEN_FILE.exists():
        seen = json.loads(FIRST_SEEN_FILE.read_text(encoding="utf-8"))
        if not isinstance(seen, dict):
            raise ValueError("data/first_seen.json 需要是 JSON 对象")
    else:
        seen = {}
    cutoff = now - timedelta(days=180)
    upper_bound = now + CLOCK_SKEW_GRACE
    active_ids = {str(game["id"]) for game in games} | set(retained_ids or ())
    recent: dict[str, str] = {}
    for identifier, raw in seen.items():
        key = str(identifier)
        stamp = parse_date(raw) if isinstance(raw, str) else None
        if stamp and stamp <= upper_bound and (stamp >= cutoff or key in active_ids):
            recent[key] = stamp.isoformat()
    for game in games:
        identifier = game["id"]
        first = parse_date(recent.get(identifier)) or now
        game["added_at"] = first.isoformat()
        recent[identifier] = first.isoformat()
    if len(recent) > STATE_MAX_ENTRIES:
        ordered = sorted(
            recent.items(),
            key=lambda kv: (kv[0] in active_ids, kv[1]),
            reverse=True,
        )[:STATE_MAX_ENTRIES]
        recent = dict(ordered)
    return recent


def format_beijing(raw: str | None, unknown: str = "尚未记录") -> str:
    stamp = parse_date(raw)
    if stamp is None:
        return unknown
    bjt = stamp.astimezone(timezone(timedelta(hours=8)))
    return bjt.strftime("%Y-%m-%d %H:%M") + "（北京时间）"


def format_deadline(game: dict) -> str:
    """Never invent a timezone for GamerPower's naive end_date strings."""
    raw = str(game.get("end") or "").strip()
    if not raw or raw in {"N/A", "Unknown"}:
        return "未公布（请以活动页面为准）"
    if game.get("platform") == "Epic":
        return format_beijing(raw, "未公布（请以活动页面为准）")
    if TZ_SUFFIX_RE.search(raw):
        return format_beijing(raw, "未公布（请以活动页面为准）")
    if NAIVE_DATETIME_RE.fullmatch(raw):
        return raw[:16].replace("T", " ") + "（来源未注明时区）"
    if NAIVE_DATE_RE.fullmatch(raw):
        return raw + "（来源未注明时区）"
    return "时间信息不明确（请以活动页面为准）"


def reliable_deadline(game: dict) -> datetime | None:
    """Epic or timezone-aware deadlines only; GamerPower naive times stay unknown."""
    raw = str(game.get("end") or "").strip()
    if game.get("platform") == "Epic":
        return parse_date(raw)
    if TZ_SUFFIX_RE.search(raw):
        return parse_date(raw)
    return None


def load_games(path: Path) -> list[dict]:
    """Read our own tracked state; never silently lose history on malformed JSON."""
    if not path.exists():
        return []
    contents = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(contents, list) or any(
        not isinstance(x, dict) or not isinstance(x.get("id"), str)
        for x in contents
    ):
        raise ValueError(f"{path.name} 活动记录格式不正确")
    return contents


def _game_source(game: dict) -> str | None:
    gid = str(game.get("id") or "")
    if gid.startswith("epic:gamerpower:"):
        return "epic:gamerpower"
    if gid.startswith("epic:"):
        return "epic:official"
    if gid.startswith("steam:store:"):
        return "steam:store"
    if gid.startswith("steam:gamerpower:"):
        return "steam:gamerpower"
    return None


def _is_game_source_verified(game: dict, verified: set[str]) -> bool:
    verified_sources = getattr(verified, "sources", None)
    source = _game_source(game)
    if verified_sources is not None and source is not None:
        if source in verified_sources:
            return True
        # Once official Epic succeeds, old GamerPower Epic fallback items can retire cleanly.
        if source == "epic:gamerpower" and "epic:official" in verified_sources:
            return True
        return False
    return game.get("platform") in verified


def reconcile_games(fresh: list[dict], now: datetime,
                    verified: set[str]) -> tuple[list[dict], list[dict]]:
    """Move vanished/ended giveaways into a bounded archive, keeping uncertain ones separate.

    A successful primary platform scan confirms absence. Epic's GamerPower
    fallback is incomplete, so it must not mark missing Epic games as ended.
    """
    previous = {game["id"]: game for game in load_games(CURRENT_FILE)}
    previous_by_fp = {game_fingerprint(game): game for game in previous.values()}
    archived = {game["id"]: game for game in load_games(EXPIRED_FILE)}
    fresh_ids = {game["id"] for game in fresh}
    fresh_fps = {game_fingerprint(game) for game in fresh}
    current = []

    def finish(game: dict, reason: str, at: datetime) -> None:
        copy = dict(game)
        copy.pop("status", None)
        copy["invalid_reason"] = reason
        copy["invalid_at"] = at.isoformat()
        archived[copy["id"]] = copy

    for game in fresh:
        item = dict(game)
        fp = game_fingerprint(item)
        old = previous.get(item["id"]) or previous_by_fp.get(fp) or archived.get(item["id"], {})
        # Some fallback sources may omit official promotion details or use a different ID.
        if not item.get("start") and old.get("start"):
            item["start"] = old["start"]
        old_added = parse_date(old.get("added_at")) if isinstance(old, dict) else None
        cur_added = parse_date(item.get("added_at"))
        if old_added and (cur_added is None or old_added < cur_added):
            item["added_at"] = old["added_at"]
        deadline = reliable_deadline(item)
        if deadline and now >= deadline:
            finish(item, "已到截止时间", deadline)
        else:
            item["status"] = "active"
            current.append(item)

    for identifier, old in previous.items():
        if identifier in fresh_ids or game_fingerprint(old) in fresh_fps:
            continue
        deadline = reliable_deadline(old)
        if deadline and now >= deadline:
            finish(old, "已到截止时间", deadline)
        elif _is_game_source_verified(old, verified):
            finish(old, "来源不再列出", now)
        else:
            waiting = dict(old)
            waiting["status"] = "unverified"
            current.append(waiting)

    active_fps = {game_fingerprint(item) for item in current if item.get("status") == "active"}
    for item in current:
        archived.pop(item["id"], None)
    recent_restore_cutoff = now - timedelta(days=7)
    for archived_id in list(archived):
        entry = archived[archived_id]
        if (
            entry.get("invalid_reason") == "来源不再列出"
            and game_fingerprint(entry) in active_fps
            and (stamp := parse_date(entry.get("invalid_at")))
            and stamp >= recent_restore_cutoff
        ):
            archived.pop(archived_id, None)
    cutoff = now - timedelta(days=ARCHIVE_DAYS)
    upper_bound = now + CLOCK_SKEW_GRACE
    expired = [
        item for item in archived.values()
        if (stamp := parse_date(item.get("invalid_at"))) and cutoff <= stamp <= upper_bound
    ]
    expired.sort(key=lambda x: (x["invalid_at"], str(x.get("title", "")).casefold()), reverse=True)
    expired = expired[:ARCHIVE_LIMIT]
    current.sort(key=lambda x: (x["status"] != "active", x["platform"], str(x.get("title", "")).casefold()))
    return current, expired


def read_sent() -> dict[str, str]:
    if not SENT_FILE.exists():
        return {}
    obj = json.loads(SENT_FILE.read_text(encoding="utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("data/sent.json 需要是 JSON 对象")
    return {
        key: value
        for key, value in obj.items()
        if isinstance(key, str) and isinstance(value, str)
    }


def save_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp_", suffix=path.suffix or ".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save_json(path: Path, value) -> None:
    save_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def normalize_bark_url(url: str) -> str:
    """Remove GET-example placeholders and query settings from a Bark POST URL.

    A copied example such as /KEY/title/body?group=example&ttl=600 can
    override POST content and make history disappear after 10 minutes.
    Never log the original URL: it contains the device key.
    """
    if not isinstance(url, str):
        raise ValueError("BARK_URL 必须是完整的 HTTPS 推送 URL")
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("BARK_URL 必须是完整的 HTTPS 推送 URL")
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        raise ValueError("BARK_URL 必须是完整的 HTTPS 推送 URL") from None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("BARK_URL 必须是完整的 HTTPS 推送 URL")
    if _is_disallowed_host(parsed.hostname):
        raise ValueError("BARK_URL 主机名不受允许")
    segments = [unquote(part) for part in parsed.path.split("/") if part]
    if any(not seg or seg in {".", ".."} or "/" in seg or CONTROL_CHARS_RE.search(seg) for seg in segments):
        raise ValueError("BARK_URL 路径格式不正确")
    lower_segments = [seg.lower() for seg in segments]
    if len(segments) >= 3 and lower_segments[-2:] == ["title", "body"]:
        segments = segments[:-2]
    elif len(segments) >= 4 and lower_segments[-3:] == ["title", "subtitle", "body"]:
        segments = segments[:-3]
    elif (
        len(segments) >= 2
        and lower_segments[0] not in BARK_PLACEHOLDER_SEGMENTS
        and lower_segments[0] != "push"
        and all(seg in BARK_PLACEHOLDER_SEGMENTS for seg in lower_segments[1:])
    ):
        segments = segments[:1]
    if not segments or segments[-1] == "push":
        raise ValueError("请将 BARK_URL 设置为 /设备密钥/，不要使用 /push 或 curl 命令")
    if parsed.hostname == "api.day.app" and len(segments) != 1:
        raise ValueError("BARK_URL 应为 https://api.day.app/设备密钥/，不要附带 title/body")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    netloc = f"{host}:{port}" if port is not None else host
    encoded_path = "/" + "/".join(quote(seg, safe="-._~") for seg in segments)
    # Remove ALL query parameters, especially ttl=600: a push should stay archived.
    # group, title, body and the target page are sent separately in the JSON POST.
    return urlunsplit(("https", netloc, encoded_path, "", ""))


def bark_notify(url: str, title: str, message: str, jump_url: str) -> None:
    safe_endpoint = normalize_bark_url(url)
    safe_jump = sanitize_http_url(jump_url)
    payload = json.dumps({
        "title": title,
        "body": message,
        "group": "免费游戏雷达",
        "url": safe_jump,
        "level": "active",
        "isArchive": "1",
        # Do not pass ttl: the user should control Bark history retention.
    }, ensure_ascii=False).encode("utf-8")
    for attempt in range(HTTP_MAX_ATTEMPTS):
        request = Request(safe_endpoint, data=payload, method="POST", headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": USER_AGENT,
        })
        try:
            with urlopen(request, timeout=20) as response:
                raw = _read_bounded(response, MAX_PUSH_RESPONSE_BYTES)
                if response.status < 200 or response.status >= 300:
                    raise RuntimeError("Bark 返回非成功状态")
                result = json.loads(raw) if raw else {}
                if isinstance(result, dict) and result.get("code", 200) not in (200,):
                    raise RuntimeError("Bark 返回业务错误")
                return
        except HTTPError as exc:
            exc.close()
            if attempt < HTTP_MAX_ATTEMPTS - 1 and exc.code in TRANSIENT_HTTP_CODES:
                time.sleep(_retry_delay(attempt, exc, base=1.0))
                continue
            # Never log the request URL: it includes the secret Bark device key.
            raise RuntimeError(f"Bark 推送失败（HTTP {exc.code}），请检查 Secret / 网络") from None
        except (URLError, HTTPException, TimeoutError, OSError, ValueError) as exc:
            if attempt < HTTP_MAX_ATTEMPTS - 1 and isinstance(exc, (URLError, HTTPException, TimeoutError, OSError)):
                time.sleep(_retry_delay(attempt, base=1.0))
                continue
            # Never log the request URL: it includes the secret Bark device key.
            raise RuntimeError(f"Bark 推送失败（{type(exc).__name__}），请检查 Secret / 网络") from None


def ntfy_notify(topic: str, title: str, message: str, jump_url: str) -> None:
    """Send Android notifications using public ntfy.sh (no new server needed)."""
    if not isinstance(topic, str) or not NTFY_TOPIC_RE.fullmatch(topic):
        raise ValueError("NTFY_TOPIC 应是至少 20 位的随机订阅主题，不能是 URL")
    safe_jump = sanitize_http_url(jump_url)
    payload = json.dumps({
        "topic": topic,
        "title": title,
        "message": message,
        "priority": 3,
        "click": safe_jump,
    }, ensure_ascii=False).encode("utf-8")
    for attempt in range(HTTP_MAX_ATTEMPTS):
        request = Request("https://ntfy.sh/", data=payload, method="POST", headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": USER_AGENT,
        })
        try:
            with urlopen(request, timeout=20) as response:
                _read_bounded(response, MAX_PUSH_RESPONSE_BYTES)
                if not 200 <= response.status < 300:
                    raise RuntimeError("ntfy 返回非成功状态")
                return
        except HTTPError as exc:
            exc.close()
            if attempt < HTTP_MAX_ATTEMPTS - 1 and exc.code in TRANSIENT_HTTP_CODES:
                time.sleep(_retry_delay(attempt, exc, base=1.0))
                continue
            # Do not print the topic in logs: it acts as an access secret.
            raise RuntimeError(f"ntfy 推送失败（HTTP {exc.code}）") from None
        except (URLError, HTTPException, TimeoutError, OSError, ValueError) as exc:
            if attempt < HTTP_MAX_ATTEMPTS - 1 and isinstance(exc, (URLError, HTTPException, TimeoutError, OSError)):
                time.sleep(_retry_delay(attempt, base=1.0))
                continue
            # Do not print the topic in logs: it acts as an access secret.
            raise RuntimeError(f"ntfy 推送失败（{type(exc).__name__}）") from None


def configured_channels(required: bool = True) -> dict[str, str]:
    """Return enabled push channels; scans may run without any secrets.

    When both BARK_URL and NTFY_TOPIC are absent the radar still scans and
    refreshes FREE_GAMES.md, but sends absolutely no notification.
    """
    channels = {}
    bark = os.environ.get("BARK_URL", "").strip()
    ntfy = os.environ.get("NTFY_TOPIC", "").strip()
    if bark:
        channels["bark"] = bark
    if ntfy:
        channels["ntfy"] = ntfy
    if required and not channels:
        raise RuntimeError("请先设置 BARK_URL（iOS）或 NTFY_TOPIC（安卓）Secret")
    return channels


def game_fingerprint(game: dict) -> str:
    """Canonical identity for overlapping giveaways of the same game.

    GamerPower may list the same game under new giveaway IDs or names such
    as '(Steam) Key Giveaway'. The fingerprint prevents repeated alerts for
    the same title within 45 days, while allowing later new promotions.
    """
    title = unicodedata.normalize("NFKC", str(game.get("title") or "")).casefold()
    title = FINGERPRINT_SUFFIX_RE.sub("", title)
    title = FINGERPRINT_PLATFORM_RE.sub("", title)
    name = NON_WORD_RE.sub("-", title).strip("-")
    if not name:
        name = str(game.get("id", "unknown"))
    return f"game:{str(game.get('platform', '')).casefold()}:{name}"


def game_is_sent(sent: dict[str, str], channel: str, game: dict,
                 now: datetime) -> bool:
    game_id = game["id"]
    if f"{channel}:{game_id}" in sent:
        return True
    # Legacy id-only entries were delivered via Bark before ntfy was added.
    if channel == "bark" and game_id in sent:
        return True
    stamp = parse_date(sent.get(f"{channel}:{game_fingerprint(game)}"))
    return bool(stamp and now - timedelta(days=45) <= stamp <= now + CLOCK_SKEW_GRACE)


def mark_game_sent(sent: dict[str, str], channel: str,
                   game: dict, stamp: datetime) -> None:
    sent[f"{channel}:{game['id']}"] = stamp.isoformat()
    sent[f"{channel}:{game_fingerprint(game)}"] = stamp.isoformat()


def upgrade_old_game_state(sent: dict[str, str]) -> None:
    """Backfill fingerprints from last snapshot, without notifying again.

    Old Bark state had bare IDs; early dual-channel state had namespaced IDs.
    """
    if not CURRENT_FILE.exists():
        return
    try:
        previous = json.loads(CURRENT_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return
    if not isinstance(previous, list):
        return
    for game in previous:
        if not isinstance(game, dict) or not game.get("id"):
            continue
        for channel in ("bark", "ntfy"):
            old = sent.get(f"{channel}:{game['id']}")
            if channel == "bark":
                old = old or sent.get(game["id"])
            key = f"{channel}:{game_fingerprint(game)}"
            if old and key not in sent:
                sent[key] = old


def send_to_channel(channel: str, endpoint: str, title: str,
                    message: str, jump_url: str) -> None:
    if channel == "bark":
        bark_notify(endpoint, title, message, jump_url)
    elif channel == "ntfy":
        ntfy_notify(endpoint, title, message, jump_url)
    else:
        raise ValueError("未知通知渠道")


def sanitize_log_text(raw: object) -> str:
    return CONTROL_CHARS_RE.sub(" ", str(raw or "")).strip()


def sanitize_markdown_inline(raw: object, *, for_link_text: bool = False) -> str:
    """Neutralize control chars, newlines, raw HTML tags, and link delimiters."""
    text = CONTROL_CHARS_RE.sub(" ", str(raw or "")).strip()
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    if for_link_text:
        text = text.replace("[", "［").replace("]", "］")
    return text


def make_push_text(game: dict) -> tuple[str, str]:
    """Human-readable notification; do not assume unknown Steam timezone."""
    platform = sanitize_log_text(game["platform"])
    name = sanitize_log_text(game["title"])
    title = f"🎁 {platform} 限免：{name[:65]}"
    lines = [
        f"游戏：{name}",
        f"平台：{platform}",
        "状态：可免费领取（请以活动页面实际显示为准）",
    ]
    end = parse_date(str(game.get("end") or ""))
    if platform == "Epic" and end:
        beijing = end.astimezone(timezone(timedelta(hours=8)))
        lines.append("截止：北京时间 " + beijing.strftime("%m月%d日 %H:%M"))
    else:
        lines.append("截止：以活动页面为准")
    lines.extend([sanitize_log_text(game["note"]), "👉 点击通知查看活动与领取方式"])
    return title, "\n".join(lines)


def markdown_games(games: list[dict], errors: list[str],
                   expired: list[dict] | None = None) -> str:
    expired = expired or []
    active = [g for g in games if g.get("status", "active") == "active"]
    pending = [g for g in games if g.get("status") == "unverified"]
    lines = [
        "# 🎁 免费游戏雷达｜领取状态",
        "",
        "> 自动查询 Epic 官方限免、Steam 商店与 GamerPower 赠送活动。所有时间和领取资格以活动页面为准。",
        "",
        "> 🕒 **加入时间**指本雷达首次收录时间；Epic 已知起止时间显示为北京时间。"
        " Steam 未提供时区的截止时间保留来源原文，不擅自换算。",
        "",
        f"**当前：{len(active)} 款可领取 · {len(expired)} 款已失效 · {len(pending)} 款待核实**",
        "",
        "## ✅ 正在免费领取（" + str(len(active)) + "）",
        "",
    ]

    def add_game(game: dict, kind: str) -> None:
        title = sanitize_markdown_inline(game.get("title") or "未知游戏", for_link_text=True)
        try:
            safe_url = sanitize_http_url(str(game.get("url") or ""))
            lines.append(f"- **[{title}]({safe_url})**")
        except ValueError:
            lines.append(f"- **{title}**（链接不可用）")
        lines.append(f"  - 📥 **加入时间**：{format_beijing(game.get('added_at'), '尚未记录')}")
        if game.get("platform") == "Epic":
            lines.append(f"  - 🕓 **活动开始**：{format_beijing(game.get('start'), '来源未提供')}")
        lines.append(f"  - ⏳ **截止时间**：{format_deadline(game)}")
        if kind == "expired":
            reason = sanitize_markdown_inline(game.get("invalid_reason") or "已失效")
            lines.append(f"  - ⛔ **状态**：{reason}")
            lines.append("  - 📅 **记录时间**：" + format_beijing(game.get("invalid_at")))
        elif kind == "pending":
            lines.append("  - ⚠️ **状态**：数据源暂不可核实，不能保证仍可领取")
        note = sanitize_markdown_inline(game.get("note") or "活动以来源页面为准。")
        lines.extend([f"  - ℹ️ {note}", ""])

    def add_group(items: list[dict], kind: str) -> None:
        if not items:
            lines.extend(["暂无符合条件的活动。", ""])
            return
        for platform in ("Epic", "Steam"):
            group = [g for g in items if g.get("platform") == platform]
            if not group:
                continue
            lines.extend([f"### {platform}（{len(group)}）", ""])
            for game in group:
                add_game(game, kind)

    add_group(active, "active")
    lines += [
        "## ⛔ 已结束 / 已失效（" + str(len(expired)) + "）",
        "",
        "> 保留最近 60 天内最多 80 条失效记录。"
        "“来源不再列出”表示本雷达已无法确认该优惠，并非官方宣布结束。",
        "",
    ]
    add_group(expired, "expired")
    if pending:
        lines += ["## ⚠️ 状态待核实（" + str(len(pending)) + "）", "",
                  "> 数据源暂时不可用；为了避免误报，这些活动暂不归入可领取或失效列表。", ""]
        add_group(pending, "pending")
    if errors:
        lines += ["## 数据源提示", ""]
        lines += [f"- {sanitize_markdown_inline(warning)}" for warning in errors]
        lines += [""]
    lines += [
        "---", "",
        "来源：[Epic Games Store](https://store.epicgames.com/) · "
        "[Steam Store](https://store.steampowered.com/) · "
        "[GamerPower](https://www.gamerpower.com/api-read) · "
        "[返回项目说明](./README.md)", "",
    ]
    return "\n".join(lines)


def _prune_sent(sent: dict[str, str], fresh_ids: set[str], now: datetime) -> dict[str, str]:
    cutoff = now - timedelta(days=120)
    upper_bound = now + CLOCK_SKEW_GRACE
    active_keys = set(fresh_ids)
    for gid in fresh_ids:
        active_keys.add(f"bark:{gid}")
        active_keys.add(f"ntfy:{gid}")
    kept: dict[str, str] = {}
    for key, value in sent.items():
        stamp = parse_date(value)
        if stamp is None or stamp > upper_bound:
            continue
        if stamp >= cutoff or key in active_keys:
            kept[key] = stamp.isoformat()
    if len(kept) > STATE_MAX_ENTRIES:
        ordered = sorted(
            kept.items(),
            key=lambda kv: (kv[0] in active_keys, kv[1]),
            reverse=True,
        )[:STATE_MAX_ENTRIES]
        kept = dict(ordered)
    return kept


def _parse_max_push() -> int:
    raw = os.environ.get("MAX_PUSH", "8").strip() or "8"
    try:
        parsed = int(raw)
    except ValueError:
        raise ValueError("MAX_PUSH 必须是 1 到 20 之间的整数") from None
    return max(1, min(20, parsed))


def scan(now: datetime | None = None) -> None:
    channels = configured_channels(required=False)
    if not channels:
        print("通知已关闭：未配置任何推送 Secret；只扫描并更新免费游戏列表。")
    now = now or utc_now()
    fresh, warnings, verified = collect_games(now)
    unverified_ids = {
        str(g["id"])
        for g in load_games(CURRENT_FILE)
        if not _is_game_source_verified(g, verified)
    }
    seen = record_first_seen(fresh, now, retained_ids=unverified_ids)
    games, expired = reconcile_games(fresh, now, verified)
    for g in games:
        if g.get("added_at") and g["id"] in seen:
            seen[g["id"]] = g["added_at"]
    for warning in warnings:
        print("提示：", sanitize_log_text(warning))
    sent = read_sent()
    upgrade_old_game_state(sent)
    fresh_ids = {g["id"] for g in fresh}
    tracked_ids = fresh_ids | {str(g["id"]) for g in games}
    sent = _prune_sent(sent, tracked_ids, now)
    limit = _parse_max_push()
    counts = {channel: 0 for channel in channels}
    failures = []
    for game in games:
        if game.get("status") != "active" or game["id"] not in fresh_ids:
            continue
        title, body = make_push_text(game)
        for channel, endpoint in channels.items():
            if game_is_sent(sent, channel, game, now) or counts[channel] >= limit:
                continue
            try:
                send_to_channel(channel, endpoint, title, body, game["url"])
            except (RuntimeError, ValueError) as exc:
                reason = sanitize_log_text(exc)
                failures.append(f"{channel} 通知失败：{reason}")
                print("警告：", channel, f"未推送成功（{reason}），稍后将重试")
                continue
            mark_game_sent(sent, channel, game, now)
            counts[channel] += 1
            print("已发送：", channel, sanitize_log_text(game["platform"]), sanitize_log_text(game["title"]))
    save_json(SENT_FILE, sent)
    save_json(FIRST_SEEN_FILE, seen)
    save_json(CURRENT_FILE, games)
    save_json(EXPIRED_FILE, expired)
    save_text(OUTPUT_FILE, markdown_games(games, warnings, expired))
    summary = ", ".join(f"{channel}={count}" for channel, count in counts.items()) or "通知关闭（0 条）"
    print(f"检索到 {len(fresh)} 个活动；已失效存档 {len(expired)} 个；{summary}；已更新公开活动清单。")
    if failures:
        print(f"本次有 {len(failures)} 项通知失败，下次扫描将重试。")


def main() -> None:
    parser = argparse.ArgumentParser(description="Epic / Steam FreeGame Radar")
    parser.add_argument("--test-push", action="store_true", help="仅测试已配置的推送通道（Bark / ntfy）")
    args = parser.parse_args()
    if args.test_push:
        channels = configured_channels(required=False)
        if not channels:
            print("未配置 BARK_URL 或 NTFY_TOPIC；通知测试已跳过（正常状态）。")
            return
        failed = False
        for channel, endpoint in channels.items():
            try:
                send_to_channel(
                    channel, endpoint,
                    "✅ FreeGame Radar 测试成功",
                    "GitHub Actions 推送已连接！可以手动运行 scan 模式。",
                    "https://github.com/EpochTX/freegame",
                )
                print(channel, "测试通知已发送")
            except (RuntimeError, ValueError) as exc:
                failed = True
                print(f"{channel} 测试通知失败：{exc}")
        if failed:
            raise SystemExit(1)
    else:
        scan()


if __name__ == "__main__":
    main()
