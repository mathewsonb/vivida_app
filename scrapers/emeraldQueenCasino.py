"""
emeraldQueenCasino.py
Autonomous Scraper for Emerald Queen Casino (Tacoma, WA).
Uses HTTP-first Astro/Payload CMS listing + concurrent HTTP detail enrichment (workers=10)
with lazy cross-platform browser hydration fallback and centralized parse_event_dates normalization.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import re
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from vivida_etl import (
    VividaIngestionPipeline,
    clean_html_source,
    create_stealth_driver,
    fetch_event_text,
    parse_event_dates,
    virtual_display,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(filename)s:%(lineno)d] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("scrape_eqc")

LOCAL_TZ = ZoneInfo("America/Los_Angeles")
BASE_URL = "https://emeraldqueen.com"
TICKETS_URL = "https://emeraldqueen.com/entertainment"
DEFAULT_VENUE = "Emerald Queen Casino Event Center"
DEFAULT_ADDRESS = "2920 E R St, Tacoma, WA 98404"
FIFE_VENUE = "Emerald Queen Casino Fife"
FIFE_ADDRESS = "5700 Pacific Hwy E, Fife, WA 98424"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def normalize_ws(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def resolve_url(raw_url: Optional[str]) -> Optional[str]:
    if not raw_url:
        return None
    clean = str(raw_url).strip()
    if (
        not clean
        or clean.startswith("#")
        or clean.lower().startswith("javascript:")
        or clean.lower().startswith("data:")
    ):
        return None
    if clean.startswith("//"):
        return f"https:{clean}"
    if clean.startswith("http://") or clean.startswith("https://"):
        return clean
    return f"{BASE_URL}{clean if clean.startswith('/') else '/' + clean}"


def build_http_session(pool_size: int = 12) -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)
    retries = Retry(
        total=2,
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(
        max_retries=retries,
        pool_connections=pool_size,
        pool_maxsize=pool_size,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def resolve_venue_and_address(raw_venue: Optional[str]) -> Tuple[str, str]:
    cleaned = normalize_ws(raw_venue)
    if not cleaned:
        return DEFAULT_VENUE, DEFAULT_ADDRESS
    upper = cleaned.upper()
    if "FIFE" in upper:
        return FIFE_VENUE, FIFE_ADDRESS
    if "EVENT CENTER" in upper or upper == "EQC":
        return DEFAULT_VENUE, DEFAULT_ADDRESS
    return f"Emerald Queen Casino - {cleaned.title()}", DEFAULT_ADDRESS


def infer_year_for_month_day(
    month_day_str: str, context_text: str = ""
) -> Optional[int]:
    """
    Infers the 4-digit year for yearless card dates like 'JANUARY 9' or 'DECEMBER 31'
    using explicit years in card description text first, then rolling forward from today.
    """
    explicit_years = re.findall(r"\b(20\d{2})\b", context_text)
    now = pd.Timestamp.now(tz=LOCAL_TZ)
    today = now.date()

    # Check if an explicit year in the description pairs directly with this month/day
    for yr_str in explicit_years:
        yr = int(yr_str)
        candidate = pd.to_datetime(f"{month_day_str}, {yr}", errors="coerce")
        if pd.notnull(candidate) and candidate.date() >= today:
            return yr

    # Otherwise test current year vs. next year (allow a 7-day grace window)
    for yr in (today.year, today.year + 1):
        candidate = pd.to_datetime(f"{month_day_str}, {yr}", errors="coerce")
        if pd.notnull(candidate) and candidate.date() >= (
            today - pd.Timedelta(days=7)
        ):
            return yr

    return today.year


def parse_eqc_date_block(
    raw_date_text: Optional[str], context_text: str = ""
) -> Tuple[List[str], Optional[str], Optional[str]]:
    """
    Parses pipe-delimited EQC card date strings such as:
      'DECEMBER 31 | 9PM | EQC EVENT CENTER'
      'JANUARY 22 & 23 | 8PM | EQC EVENT CENTER'
    Returns (iso_dates, time_str, raw_venue_str).
    """
    if not raw_date_text:
        return [], None, None

    segments = [
        normalize_ws(seg)
        for seg in raw_date_text.replace("•", "|").split("|")
        if normalize_ws(seg)
    ]
    date_part = segments[0] if len(segments) >= 1 else ""
    time_part: Optional[str] = None
    venue_part: Optional[str] = None

    for seg in segments[1:]:
        if re.search(r"\b\d{1,2}(?::\d{2})?\s*(?:AM|PM)\b", seg, re.I):
            time_part = seg
        else:
            venue_part = seg

    if not date_part:
        return [], time_part, venue_part

    # Handle multi-night '&' or 'and' schedules (e.g., 'JANUARY 22 & 23')
    if "&" in date_part or " and " in date_part.lower():
        year_match = re.search(r"\b(20\d{2})\b", date_part)
        month_match = re.match(
            r"^(?:[A-Za-z]+,?\s+)?([A-Za-z]+)\s+\d{1,2}", date_part
        )
        lead_month = month_match.group(1) if month_match else ""

        parts = re.split(r"\s*(?:&|\band\b)\s*", date_part, flags=re.IGNORECASE)
        collected: List[str] = []
        for part in parts:
            part_clean = part.strip().rstrip(",")
            if re.match(r"^\d{1,2}\b", part_clean) and lead_month:
                part_clean = f"{lead_month} {part_clean}"
            if year_match:
                if not re.search(r"\b20\d{2}\b", part_clean):
                    part_clean = f"{part_clean}, {year_match.group(1)}"
            else:
                inferred_yr = infer_year_for_month_day(part_clean, context_text)
                if inferred_yr:
                    part_clean = f"{part_clean}, {inferred_yr}"
            collected.extend(parse_event_dates(part_clean))

        if collected:
            return sorted(set(collected)), time_part, venue_part

    if not re.search(r"\b20\d{2}\b", date_part):
        inferred_yr = infer_year_for_month_day(date_part, context_text)
        if inferred_yr:
            date_part = f"{date_part}, {inferred_yr}"

    return parse_event_dates(date_part), time_part, venue_part


def parse_detail_html(
    html: str,
    card_desc: Optional[str],
    card_title: str,
    detail_url: str,
    current_ticket: Optional[str],
    current_image: Optional[str],
) -> Tuple[Optional[str], str, Optional[str]]:
    """Extracts Ticketmaster URL, rich description, and og:image fallback from detail HTML."""
    det_soup = BeautifulSoup(clean_html_source(html), "html.parser")
    if not det_soup:
        return current_ticket or detail_url, card_desc or card_title, current_image

    for tag in det_soup(["script", "style", "nav", "footer", "header"]):
        tag.decompose()

    content_root = (
        det_soup.find("main")
        or det_soup.find("article")
        or det_soup.find(id="section-content")
        or det_soup
    )

    ticket_link = current_ticket or detail_url
    if not current_ticket or current_ticket == detail_url:
        tm_link = content_root.find(
            "a", href=re.compile(r"ticketmaster|tickets", re.I)
        )
        if tm_link and tm_link.get("href"):
            ticket_link = resolve_url(tm_link["href"]) or ticket_link

    image_url = current_image
    if not image_url:
        og_img = det_soup.find("meta", property="og:image")
        if og_img and og_img.get("content"):
            image_url = resolve_url(og_img["content"])

    rich_text = fetch_event_text(content_root)
    cleaned_rich = normalize_ws(rich_text)
    if cleaned_rich and len(cleaned_rich) > len(card_desc or ""):
        big_desc = cleaned_rich
    else:
        big_desc = card_desc or cleaned_rich or card_title

    return ticket_link, big_desc, image_url


def fetch_detail_via_http(
    session: requests.Session, item: Dict[str, Any]
) -> Tuple[Dict[str, Any], bool]:
    detail_url = item.get("external_url")
    if not detail_url or detail_url == TICKETS_URL:
        return item, True

    try:
        resp = session.get(detail_url, timeout=15)
        resp.raise_for_status()
        if len(resp.text) < 500:
            return item, False

        ticket_link, big_desc, image_url = parse_detail_html(
            resp.text,
            item.get("description"),
            item["title"],
            detail_url,
            item.get("ticket_link"),
            item.get("image_url"),
        )
        item["ticket_link"] = ticket_link
        item["big_desc"] = big_desc
        if not item.get("description"):
            item["description"] = big_desc[:250]
        item["image_url"] = image_url
        return item, True
    except Exception:
        return item, False


def extract_cards_from_soup(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    """Extracts event cards from the Astro '.ent-grid > article.card' container."""
    grid_container = (
        soup.find("div", class_=re.compile(r"\bent-grid\b"))
        or soup.find("div", class_=re.compile(r"\bent-grid-wrap\b"))
        or soup.find("main")
        or soup
    )
    for tag in grid_container(["script", "style"]):
        tag.decompose()

    cards = grid_container.find_all("article", class_=re.compile(r"\bcard\b"))
    logger.info(
        f"[PARSER] Found {len(cards)} candidate event cards on EQC entertainment page."
    )

    staged_items: List[Dict[str, Any]] = []
    seen_keys: Set[str] = set()

    for card in cards:
        heading_el = card.find(["h3", "h2"], class_=re.compile(r"card__name")) or card.find(
            ["h3", "h2"]
        )
        base_title = (
            normalize_ws(heading_el.get_text(" ", strip=True)) if heading_el else ""
        )
        if not base_title:
            continue

        subtitle_el = card.find("span", class_=re.compile(r"card__subtitle"))
        subtitle = (
            normalize_ws(subtitle_el.get_text(" ", strip=True)) if subtitle_el else ""
        )
        if subtitle and subtitle.lower() not in base_title.lower():
            title = f"{base_title} - {subtitle}"
        else:
            title = base_title

        desc_el = card.find("p", class_=re.compile(r"card__desc"))
        card_desc = (
            normalize_ws(desc_el.get_text(" ", strip=True)) if desc_el else None
        )

        date_el = card.find("span", class_=re.compile(r"card__date"))
        raw_date_str = (
            normalize_ws(date_el.get_text(" ", strip=True)) if date_el else ""
        )
        start_dates, time_str, raw_venue = parse_eqc_date_block(
            raw_date_str, context_text=card_desc or ""
        )
        if not start_dates:
            logger.warning(
                f"[SKIP] Could not parse dates from '{raw_date_str}' for '{title}'."
            )
            continue

        venue_name, address = resolve_venue_and_address(raw_venue)

        # Resolve LEARN MORE (external_url) and BUY TICKETS (ticket_link)
        external_url: Optional[str] = None
        ticket_link: Optional[str] = None

        photo_link = card.find("a", class_=re.compile(r"card__photo-link"), href=True)
        if photo_link:
            external_url = resolve_url(photo_link["href"])

        for link in card.find_all("a", href=True):
            href = resolve_url(link["href"])
            if not href:
                continue
            label = normalize_ws(link.get_text(" ", strip=True)).upper()
            if "BUY TICKET" in label or "ticketmaster.com" in href.lower():
                ticket_link = href
            elif "LEARN MORE" in label or "/entertainment/" in href.lower():
                external_url = external_url or href

        external_url = external_url or TICKETS_URL
        ticket_link = ticket_link or external_url

        # Prefer primary card photo image (skip decorative card__wave pattern)
        img_el = card.find("img", class_=re.compile(r"card__photo-img"))
        if not img_el:
            for candidate_img in card.find_all("img"):
                classes = " ".join(candidate_img.get("class") or [])
                if "card__wave" not in classes:
                    img_el = candidate_img
                    break
        image_url = (
            resolve_url(img_el.get("data-src") or img_el.get("src"))
            if img_el
            else None
        )

        dedup_key = f"{external_url}|{','.join(start_dates)}".lower()
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        time_note = f" Doors/Show: {time_str}." if time_str else ""
        full_desc = normalize_ws(f"{card_desc or title}{time_note}")

        staged_items.append(
            {
                "venue_name": venue_name,
                "address": address,
                "title": title,
                "start_time": start_dates,
                "description": full_desc,
                "external_url": external_url,
                "image_url": image_url,
                "ticket_link": ticket_link,
                "big_desc": full_desc,
            }
        )

    return staged_items


def scraper() -> pd.DataFrame:
    """Scrapes Emerald Queen Casino events via HTTP-first listing + concurrent detail enrichment."""
    logger.info(f"[START] Scraping Emerald Queen Casino: {TICKETS_URL}")
    session = build_http_session(pool_size=12)

    try:
        staged_items: List[Dict[str, Any]] = []
        try:
            response = session.get(TICKETS_URL, timeout=15)
            response.raise_for_status()
            soup = BeautifulSoup(clean_html_source(response.text), "html.parser")
            staged_items = extract_cards_from_soup(soup)
        except Exception as e:
            logger.warning(
                f"[HTTP LISTING] Failed ({e}); falling back to stealth browser..."
            )

        # Lazy browser fallback if HTTP listing was blocked or returned 0 cards
        if not staged_items:
            driver = None
            try:
                with virtual_display(size=(1920, 1080)) as disp:
                    driver = create_stealth_driver(headless=(disp is None))
                    driver.get(TICKETS_URL)
                    time.sleep(2.5)
                    soup = BeautifulSoup(
                        clean_html_source(driver.page_source), "html.parser"
                    )
                    staged_items = extract_cards_from_soup(soup)
            except Exception as err:
                logger.error(f"[BROWSER FALLBACK ERROR] Failed {TICKETS_URL}: {err}")
            finally:
                if driver:
                    try:
                        driver.quit()
                    except Exception:
                        pass

        if not staged_items:
            logger.warning(
                "[PARSER WARNING] 0 valid events extracted from EQC entertainment page."
            )
            return pd.DataFrame()

        logger.info(
            f"[PARSER SUCCESS] Extracted {len(staged_items)} valid EQC events. Enriching details (workers=10)..."
        )

        # Concurrent HTTP detail enrichment
        enriched_items: List[Dict[str, Any]] = []
        fallback_items: List[Dict[str, Any]] = []

        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = [
                executor.submit(fetch_detail_via_http, session, item)
                for item in staged_items
            ]
            for fut in as_completed(futures):
                updated_item, ok = fut.result()
                if ok:
                    enriched_items.append(updated_item)
                else:
                    fallback_items.append(updated_item)

        if fallback_items:
            driver = None
            try:
                with virtual_display(size=(1920, 1080)) as disp:
                    driver = create_stealth_driver(headless=(disp is None))

                    for item in fallback_items:
                        detail_url = item.get("external_url")
                        if detail_url and detail_url != TICKETS_URL:
                            try:
                                driver.get(detail_url)
                                time.sleep(1.5)
                                ticket_link, big_desc, image_url = parse_detail_html(
                                    driver.page_source,
                                    item.get("description"),
                                    item["title"],
                                    detail_url,
                                    item.get("ticket_link"),
                                    item.get("image_url"),
                                )
                                item["ticket_link"] = ticket_link
                                item["big_desc"] = big_desc
                                if not item.get("description"):
                                    item["description"] = big_desc[:250]
                                item["image_url"] = image_url
                            except Exception as fb_err:
                                logger.warning(
                                    f"[FALLBACK WARN] Failed {detail_url}: {fb_err}"
                                )
                        enriched_items.append(item)
            except Exception as err:
                logger.warning(
                    f"[FALLBACK WARN] Browser fallback unavailable ({err}); keeping card data."
                )
                enriched_items.extend(fallback_items)
            finally:
                if driver:
                    try:
                        driver.quit()
                    except Exception:
                        pass

        # Consolidate multi-night rows sharing the same title / external_url
        grouped: Dict[str, Dict[str, Any]] = {}
        for item in enriched_items:
            key = (item.get("external_url") or item["title"]).lower()
            if key in grouped:
                grouped[key]["dates_set"].update(item["start_time"])
                continue
            entry = dict(item)
            entry["dates_set"] = set(item["start_time"])
            grouped[key] = entry

        final_rows: List[Dict[str, Any]] = []
        for entry in grouped.values():
            entry["start_time"] = sorted(entry.pop("dates_set"))
            final_rows.append(entry)

        return pd.DataFrame(final_rows) if final_rows else pd.DataFrame()
    finally:
        session.close()


if __name__ == "__main__":
    logger.info("Executing Emerald Queen Casino scraper task...")
    raw_df = scraper()

    if not raw_df.empty:
        pipeline = VividaIngestionPipeline(table_name="events")
        success = pipeline.run_standalone_pipeline(raw_df)
        if success:
            logger.info(
                "[PIPELINE SUCCESS] EQC scraper execution completed successfully."
            )
        else:
            logger.error(
                "[PIPELINE ERROR] EQC scraper pipeline execution reported errors."
            )
    else:
        logger.warning("[EXIT] No events scraped. Exiting task.")