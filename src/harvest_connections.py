"""Stage 1: Automated LinkedIn Connection List Harvester.

Navigates to the logged-in LinkedIn Connections page using a persistent browser
profile, scrolls incrementally with human-like pauses, clicks pagination buttons
when present, and saves each unique connection into SQLite + Excel immediately.
"""

from __future__ import annotations

import argparse
import logging
import re
import time
from dataclasses import replace
from typing import Any

from bs4 import BeautifulSoup, Tag
from playwright.sync_api import Page

from src.browser_utils import (
    SecurityChallengeError,
    detect_security_challenge,
    ensure_logged_in,
    launch_persistent_browser,
    smooth_scroll_step,
)
from src.config import Settings, load_settings
from src.database import PipelineDatabase
from src.utils import human_sleep, normalize_profile_url, setup_logging

CONNECTIONS_URL = "https://www.linkedin.com/mynetwork/invite-connect/connections/"

_NOISE_TEXT_RE = re.compile(
    r"^(?:message|remove connection|more actions|connected on\b.*|status is\b.*)$",
    flags=re.IGNORECASE,
)


def _clean_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _pick_text_link(card: Tag) -> Tag | None:
    """Prefer the profile anchor containing the member's name/headline over the avatar anchor."""
    links = card.select("a[href*='/in/']")
    if not links:
        return None
    for a in links:
        comp_key = str(a.get("componentkey") or "")
        if comp_key.startswith("ConnectionCardProfileImage_"):
            continue
        if _clean_text(a.get_text(" ", strip=True)):
            return a
    return links[0]


def _extract_name_from_card(card: Tag, link: Tag) -> str:
    """Extract the connection's full name from a card container."""
    for selector in (
        ".mn-connection-card__name",
        "[data-anonymize='person-name']",
        "a[href*='/in/'] span[aria-hidden='true']",
        "span[aria-hidden='true']",
    ):
        el = card.select_one(selector)
        if el:
            candidate = _clean_text(el.get_text(" ", strip=True))
            if candidate and not _NOISE_TEXT_RE.match(candidate):
                return candidate

    # Modern LinkedIn React cards place Name in the first <p> inside the text profile link.
    for p_tag in link.select("p"):
        candidate = _clean_text(p_tag.get_text(" ", strip=True))
        if candidate and not _NOISE_TEXT_RE.match(candidate):
            return candidate

    raw_link_text = _clean_text(link.get_text(" ", strip=True))
    raw_link_text = re.sub(r"^view\s+", "", raw_link_text, flags=re.IGNORECASE)
    raw_link_text = re.sub(r"['’]s\s+profile$", "", raw_link_text, flags=re.IGNORECASE)
    return _clean_text(raw_link_text)


def _extract_headline_from_card(card: Tag, full_name: str, text_link: Tag | None = None) -> str:
    """Extract the connection's headline/occupation from a card container."""
    for selector in (
        ".mn-connection-card__occupation",
        "[data-anonymize='headline']",
        ".entity-result__primary-subtitle",
    ):
        el = card.select_one(selector)
        if el:
            text = _clean_text(el.get_text(" ", strip=True))
            if text and text != full_name and not _NOISE_TEXT_RE.match(text):
                return text

    if text_link is not None:
        for p_tag in text_link.select("p"):
            text = _clean_text(p_tag.get_text(" ", strip=True))
            if text and text != full_name and not _NOISE_TEXT_RE.match(text):
                return text

    # Fallback: collect visible text fragments in card and pick first meaningful line after name.
    seen_name = False
    for el in card.find_all(["span", "p", "div"], recursive=True):
        # Skip nested containers to avoid concatenated duplicates
        if el.find(["span", "p", "div"]):
            continue
        text = _clean_text(el.get_text(" ", strip=True))
        if not text or _NOISE_TEXT_RE.match(text):
            continue
        if text == full_name:
            seen_name = True
            continue
        if seen_name and len(text) > 1:
            return text
    return ""


def parse_connection_cards(html: str) -> list[dict[str, str]]:
    """Parse connection cards (profile_url, full_name, headline) from LinkedIn Connections HTML."""
    soup = BeautifulSoup(html, "lxml")
    root = soup.find("main") or soup

    card_elements: list[Tag] = []
    for selector in (
        "[componentkey^='ConnectionCard_']",
        "li.mn-connection-card",
        "div.mn-connection-card",
        "[data-view-name='connections-list'] li",
    ):
        found = root.select(selector)
        if found:
            card_elements = found
            break

    results: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    if card_elements:
        for card in card_elements:
            link = _pick_text_link(card)
            if not link:
                continue
            profile_url = normalize_profile_url(link.get("href"))
            if not profile_url or profile_url in seen_urls:
                continue
            seen_urls.add(profile_url)
            full_name = _extract_name_from_card(card, link)
            headline = _extract_headline_from_card(card, full_name, text_link=link)
            results.append(
                {
                    "profile_url": profile_url,
                    "full_name": full_name,
                    "headline": headline,
                }
            )
        return results

    # Generic fallback for other LinkedIn React DOM structures
    for link in root.select("a[href*='/in/']"):
        profile_url = normalize_profile_url(link.get("href"))
        if not profile_url or profile_url in seen_urls:
            continue

        container: Tag = link
        for _ in range(5):
            parent = container.parent
            if not isinstance(parent, Tag) or parent.name in {"main", "body", "html"}:
                break
            in_links = parent.select("a[href*='/in/']")
            distinct_urls = {normalize_profile_url(a.get("href")) for a in in_links}
            distinct_urls.discard(None)
            if len(distinct_urls) > 1:
                break
            container = parent

        text_link = _pick_text_link(container) or link
        seen_urls.add(profile_url)
        full_name = _extract_name_from_card(container, text_link)
        headline = _extract_headline_from_card(container, full_name, text_link=text_link)
        results.append(
            {
                "profile_url": profile_url,
                "full_name": full_name,
                "headline": headline,
            }
        )

    return results


def _click_show_more_if_present(page: Page, logger: logging.Logger) -> bool:
    """Click 'Show more results' / pagination button if visible."""
    selectors = (
        "button:has-text('Show more results')",
        "button:has-text('Load more')",
        "button.scaffold-finite-scroll__load-button",
    )
    for selector in selectors:
        try:
            btn = page.locator(selector).first
            if btn.count() > 0 and btn.is_visible():
                logger.info("Clicking pagination button (%s)...", selector)
                btn.scroll_into_view_if_needed()
                time.sleep(0.5)
                btn.click()
                time.sleep(2.0)
                return True
        except Exception:
            continue
    return False


def run_harvester(settings: Settings | None = None) -> int:
    """Execute Stage 1 connection harvesting and return count of newly saved connections."""
    cfg = settings or load_settings()
    logger = setup_logging("harvest_connections")

    newly_added = 0
    seen_in_session: set[str] = set()
    stall_scrolls = 0

    with PipelineDatabase(cfg.db_path, cfg.excel_path, logger=logger) as db:
        initial_counts = db.get_summary_counts()
        logger.info(
            "Starting Stage 1 Harvester | Existing DB records: %d | Cap this run: %d",
            initial_counts["total"],
            cfg.max_harvest_per_run,
        )

        with launch_persistent_browser(cfg, logger) as (_, page):
            try:
                ensure_logged_in(page, CONNECTIONS_URL, logger)
            except SecurityChallengeError as exc:
                logger.error("Stopped before harvesting: %s", exc)
                return 0

            # Give initial connection list a moment to render
            time.sleep(2.5)

            while newly_added < cfg.max_harvest_per_run:
                challenge = detect_security_challenge(page)
                if challenge:
                    logger.error(
                        "SECURITY / RATE-LIMIT ALERT: %s. Stopping cleanly; %d new records already saved.",
                        challenge,
                        newly_added,
                    )
                    break

                html = page.content()
                cards = parse_connection_cards(html)

                new_dom_cards_this_cycle = 0
                for card in cards:
                    url = card["profile_url"]
                    if url not in seen_in_session:
                        seen_in_session.add(url)
                        new_dom_cards_this_cycle += 1

                    inserted = db.upsert_harvested_connection(
                        raw_url=url,
                        full_name=card["full_name"],
                        headline=card["headline"],
                        sync_excel=True,
                    )
                    if inserted:
                        newly_added += 1
                        logger.info(
                            "[+%d/%d] Saved: %s | %s | %s",
                            newly_added,
                            cfg.max_harvest_per_run,
                            card["full_name"] or "(No Name)",
                            url,
                            card["headline"][:50],
                        )
                        if newly_added >= cfg.max_harvest_per_run:
                            break

                if newly_added >= cfg.max_harvest_per_run:
                    logger.info("Reached MAX_HARVEST_PER_RUN (%d). Stopping cleanly.", cfg.max_harvest_per_run)
                    break

                clicked_more = _click_show_more_if_present(page, logger)
                if new_dom_cards_this_cycle == 0 and not clicked_more:
                    stall_scrolls += 1
                    logger.info(
                        "No new connection cards loaded (stall %d/%d). Session seen: %d | Newly saved: %d",
                        stall_scrolls,
                        cfg.harvest_max_stall_scrolls,
                        len(seen_in_session),
                        newly_added,
                    )
                    if stall_scrolls >= cfg.harvest_max_stall_scrolls:
                        logger.info(
                            "No new cards loaded after %d consecutive scroll attempts. Harvesting complete for now.",
                            cfg.harvest_max_stall_scrolls,
                        )
                        break
                else:
                    stall_scrolls = 0

                smooth_scroll_step(page, total_delta=1100, steps=4)
                if stall_scrolls > 0:
                    try:
                        page.evaluate(
                            """() => {
                                const cards = document.querySelectorAll('[componentkey^="ConnectionCard_"], li.mn-connection-card');
                                if (cards.length > 0) {
                                    cards[cards.length - 1].scrollIntoView({ behavior: 'smooth', block: 'end' });
                                }
                            }"""
                        )
                    except Exception:
                        pass
                human_sleep(
                    cfg.harvest_scroll_delay_min,
                    cfg.harvest_scroll_delay_max,
                    logger=logger,
                    reason=f"Scrolling connections (seen={len(seen_in_session)}, new={newly_added})",
                )

        # Final sync guarantee
        db.sync_to_excel()
        final_counts = db.get_summary_counts()
        logger.info(
            "Stage 1 finished | Newly added: %d | Total DB: %d | Pending enrichment: %d",
            newly_added,
            final_counts["total"],
            final_counts["pending"],
        )
    return newly_added


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stage 1: LinkedIn Connection Harvester")
    parser.add_argument("--limit", type=int, default=None, help="Maximum new connections to harvest in this run")
    args = parser.parse_args()
    cfg = load_settings()
    if args.limit is not None and args.limit > 0:
        cfg = replace(cfg, max_harvest_per_run=args.limit)
    run_harvester(settings=cfg)
