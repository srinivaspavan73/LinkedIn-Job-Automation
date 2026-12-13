"""Stage 2: Safe LinkedIn Profile Enrichment Engine.

Reads Pending records from SQLite, visits profiles within strict daily and
per-request rate limits with human-like scrolling and breaks, extracts experience,
skills, and Contact Info deterministically (no LLM), and saves every record
immediately to SQLite and Excel.
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import re
import time
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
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
from src.utils import (
    classify_role_category,
    extract_tech_keywords,
    human_sleep,
    merge_intervals_years,
    parse_date_range,
    setup_logging,
    years_between,
)

_EMPLOYMENT_TYPE_RE = re.compile(
    r"\s*[·•]\s*(?:full-time|part-time|self-employed|freelance|contract|internship|apprenticeship|seasonal|permanent)\s*$",
    flags=re.IGNORECASE,
)

_STANDALONE_EMPLOYMENT_TYPE_RE = re.compile(
    r"^(?:full-time|part-time|self-employed|freelance|contract|internship|apprenticeship|seasonal|permanent)(?:\s*[·•].*)?$",
    flags=re.IGNORECASE,
)

_SKILLS_SUMMARY_RE = re.compile(r"\band\s+\+\d+\s+skills?\b", flags=re.IGNORECASE)

_DATE_RANGE_HINT_RE = re.compile(
    r"(?:\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{4}\b|\b(?:19|20)\d{2}\b).*(?:-|–|—|\bto\b).*(?:\bpresent\b|\bcurrent\b|\b(?:19|20)\d{2}\b)",
    flags=re.IGNORECASE,
)

_DURATION_ONLY_RE = re.compile(r"^\d+\s+yrs?(?:\s+\d+\s+mos?)?$|^\d+\s+mos?$", flags=re.IGNORECASE)

_SKILL_NOISE_RE = re.compile(
    r"^(?:endorse|endorsed|show all\b.*|\d+\s+endorsements?|passed linkedin skill assessment.*)$",
    flags=re.IGNORECASE,
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?:\+?\d[\d\s().-]{7,}\d)")


@dataclass
class ExperienceEntry:
    """Structured representation of a single LinkedIn experience entry."""

    title: str
    company: str
    date_text: str
    start_date: date | None
    end_date: date | None
    is_present: bool


def _clean_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _strip_employment_type(company_text: str) -> str:
    cleaned = _EMPLOYMENT_TYPE_RE.sub("", company_text).strip()
    # If still has "Company · Location/Other", take left side if clearly employment suffix
    return cleaned.strip(" ·•")


def _extract_aria_lines(container: Tag) -> list[str]:
    """Extract deduplicated visible text lines using LinkedIn's aria-hidden spans."""
    lines: list[str] = []
    aria_spans = container.select("span[aria-hidden='true']")
    if aria_spans:
        for span in aria_spans:
            # Skip spans nested inside another aria-hidden span
            if span.find_parent("span", attrs={"aria-hidden": "true"}):
                continue
            txt = _clean_text(span.get_text(" ", strip=True))
            if txt and (not lines or lines[-1] != txt):
                lines.append(txt)
        return lines

    for el in container.find_all(["span", "p", "div"], recursive=True):
        if el.find(["span", "p", "div"]) or "visually-hidden" in (el.get("class") or []):
            continue
        txt = _clean_text(el.get_text(" ", strip=True))
        if txt and (not lines or lines[-1] != txt):
            lines.append(txt)
    return lines


def _find_profile_section(soup: BeautifulSoup, section_id: str, heading_keyword: str) -> Tag | None:
    """Locate a LinkedIn profile section across classic and 2026 SDUI layouts."""
    anchor = soup.find(id=section_id)
    if anchor:
        parent_section = anchor.find_parent("section")
        if parent_section:
            return parent_section
        if isinstance(anchor, Tag) and anchor.name == "section":
            return anchor

    kw = heading_keyword.lower()
    # Exact heading match (e.g. "Experience", "Skills", "Skills (19)") avoids matching
    # "Volunteer experience" or unrelated outer wrapper sections containing Education.
    heading_re = re.compile(rf"^{re.escape(kw)}(?:\s*\(\d+\))?$", flags=re.IGNORECASE)
    for sec in soup.find_all("section"):
        heading = sec.find(["h2", "h3"])
        if heading and heading_re.match(_clean_text(heading.get_text(" ", strip=True))):
            return sec

    sdui_testids = {
        "experience": "profile_ExperienceTopLevelSection_",
        "skills": "profile_Skills_",
    }
    prefix = sdui_testids.get(section_id.lower())
    if prefix:
        el = soup.find(attrs={"data-testid": lambda v: isinstance(v, str) and v.startswith(prefix)})
        if el:
            return el.find_parent("section") or el

    return None


def _parse_single_role_lines(
    lines: list[str],
    company_override: str = "",
    today: date | None = None,
) -> ExperienceEntry | None:
    """Parse an ExperienceEntry from a list of text lines."""
    if not lines:
        return None

    date_idx = -1
    for i, line in enumerate(lines):
        if _DATE_RANGE_HINT_RE.search(line):
            date_idx = i
            break

    title = lines[0] if lines else ""
    company = company_override
    date_text = ""

    if date_idx != -1:
        date_text = lines[date_idx]
        if not company:
            # Usually line 1 is company if date is at line 2; if date is at line 1, company may be missing.
            if date_idx >= 2:
                company = _strip_employment_type(lines[1])
            elif len(lines) > date_idx + 1 and not _DURATION_ONLY_RE.match(lines[date_idx + 1]):
                company = _strip_employment_type(lines[1]) if date_idx > 1 else ""
    else:
        if not company and len(lines) >= 2:
            company = _strip_employment_type(lines[1])

    start_dt, end_dt, is_present = parse_date_range(date_text, today=today)
    if not title and not company:
        return None

    return ExperienceEntry(
        title=title,
        company=company,
        date_text=date_text,
        start_date=start_dt,
        end_date=end_dt,
        is_present=is_present,
    )


def _is_sdui_noise_p(p_tag: Tag) -> bool:
    """Return True if a <p> tag is a description, skill link, badge, or noise line."""
    if p_tag.find(attrs={"data-testid": "expandable-text-box"}) or p_tag.find_parent(attrs={"data-testid": "expandable-text-box"}):
        return True
    if p_tag.select_one("a[href*='skill-associations-details']"):
        return True
    txt = _clean_text(p_tag.get_text(" ", strip=True))
    if not txt or txt.lower() in {"present", "more", "…", "show all"}:
        return True
    if _SKILLS_SUMMARY_RE.search(txt):
        return True
    # Long narrative/certificate paragraphs are descriptions, never titles/companies/dates
    if len(txt) > 140 and not _DATE_RANGE_HINT_RE.search(txt):
        return True
    return False


def _is_role_noise_line(txt: str) -> bool:
    """Return True if a line inside an Experience card is duration, employment type, or workplace location."""
    if not txt:
        return True
    if _DURATION_ONLY_RE.match(txt) or _STANDALONE_EMPLOYMENT_TYPE_RE.match(txt):
        return True
    if re.search(r"[·•]\s*(?:on-site|remote|hybrid)$", txt, flags=re.IGNORECASE):
        return True
    return False


def _parse_sdui_experience_section(sec: Tag, today: date | None = None) -> list[ExperienceEntry]:
    """Parse Experience entries from LinkedIn's 2026 SDUI entity-collection-item cards."""
    raw_items = sec.select("div[componentkey^='entity-collection-item-']")
    if not raw_items:
        return []

    # Keep only top-level entity-collection-items (skip nested ones inside another item)
    raw_set = set(raw_items)
    items = [it for it in raw_items if not any(parent in raw_set for parent in it.parents)]

    entries: list[ExperienceEntry] = []
    seen_keys: set[tuple[str, str, str]] = set()

    def _add_entry(title: str, company: str, date_text: str) -> None:
        start_dt, end_dt, is_present = parse_date_range(date_text, today=today)
        if not title and not company:
            return
        dedup_key = (title.lower(), company.lower(), date_text.lower())
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        entries.append(
            ExperienceEntry(
                title=title,
                company=company,
                date_text=date_text,
                start_date=start_dt,
                end_date=end_dt,
                is_present=is_present,
            )
        )

    for item in items:
        all_ps = [p for p in item.select("p") if not _is_sdui_noise_p(p)]
        if not all_ps:
            continue

        date_indices = [i for i, p in enumerate(all_ps) if _DATE_RANGE_HINT_RE.search(_clean_text(p.get_text(" ", strip=True)))]
        if not date_indices:
            continue

        if len(date_indices) == 1:
            idx = date_indices[0]
            date_text = _clean_text(all_ps[idx].get_text(" ", strip=True))
            raw_pre = [_clean_text(p.get_text(" ", strip=True)) for p in all_ps[:idx]]
            has_grouped_markers = any(
                _DURATION_ONLY_RE.match(t) or _STANDALONE_EMPLOYMENT_TYPE_RE.match(t)
                for t in raw_pre
            )
            clean_pre = [t for t in raw_pre if not _is_role_noise_line(t)]
            if not clean_pre:
                continue
            if has_grouped_markers and len(clean_pre) >= 2:
                # Grouped 1-role card: [Company, ..., Role Title]
                company = _strip_employment_type(clean_pre[0])
                title = clean_pre[-1]
            else:
                # Standard single-role card: [Role Title, Company · Full-time]
                title = clean_pre[0]
                company = _strip_employment_type(clean_pre[1]) if len(clean_pre) >= 2 else ""
            _add_entry(title, company, date_text)
        else:
            # Grouped multi-role card: first clean <p> is company name; each date <p> is preceded by its role title <p>.
            company_name = _strip_employment_type(_clean_text(all_ps[0].get_text(" ", strip=True)))
            for pos, idx in enumerate(date_indices):
                date_text = _clean_text(all_ps[idx].get_text(" ", strip=True))
                prev_bound = date_indices[pos - 1] + 1 if pos > 0 else 1
                candidates = [
                    _clean_text(all_ps[j].get_text(" ", strip=True))
                    for j in range(prev_bound, idx)
                ]
                role_titles = [c for c in candidates if not _is_role_noise_line(c) and not _EMPLOYMENT_TYPE_RE.search(c)]
                title = role_titles[-1] if role_titles else ""
                _add_entry(title, company_name, date_text)

    return entries


def parse_experience_section(soup: BeautifulSoup, today: date | None = None) -> list[ExperienceEntry]:
    """Extract ordered ExperienceEntry items from a LinkedIn profile BeautifulSoup tree."""
    sec = _find_profile_section(soup, "experience", "Experience")
    if not sec:
        return []

    # Try 2026 SDUI cards first if present
    sdui_entries = _parse_sdui_experience_section(sec, today=today)
    if sdui_entries:
        return sdui_entries

    # Classic LinkedIn DOM fallback
    top_list = sec.select_one("ul.pvs-list, ul")
    if not top_list:
        return []

    top_items = [li for li in top_list.find_all("li", recursive=False)]
    if not top_items:
        top_items = sec.select("li.artdeco-list__item")

    entries: list[ExperienceEntry] = []
    for item in top_items:
        nested_roles: list[Tag] = []
        sub_container = item.select_one("div.pvs-entity__sub-components")
        if sub_container:
            for sub_li in sub_container.select("li"):
                sub_text = _clean_text(sub_li.get_text(" ", strip=True))
                if _DATE_RANGE_HINT_RE.search(sub_text):
                    nested_roles.append(sub_li)

        if nested_roles:
            header_lines: list[str] = []
            for span in item.select("span[aria-hidden='true']"):
                if sub_container and sub_container in span.parents:
                    continue
                if span.find_parent("span", attrs={"aria-hidden": "true"}):
                    continue
                txt = _clean_text(span.get_text(" ", strip=True))
                if txt and not _DURATION_ONLY_RE.match(txt):
                    header_lines.append(txt)
            company_name = _strip_employment_type(header_lines[0]) if header_lines else ""

            for role_li in nested_roles:
                role_lines = _extract_aria_lines(role_li)
                entry = _parse_single_role_lines(role_lines, company_override=company_name, today=today)
                if entry:
                    entries.append(entry)
        else:
            item_lines: list[str] = []
            for span in item.select("span[aria-hidden='true']"):
                if sub_container and sub_container in span.parents:
                    continue
                if span.find_parent("span", attrs={"aria-hidden": "true"}):
                    continue
                txt = _clean_text(span.get_text(" ", strip=True))
                if txt and (not item_lines or item_lines[-1] != txt):
                    item_lines.append(txt)

            if not item_lines:
                item_lines = _extract_aria_lines(item)

            entry = _parse_single_role_lines(item_lines, today=today)
            if entry:
                entries.append(entry)

    return entries


def parse_skills_section(soup: BeautifulSoup) -> list[str]:
    """Extract skill names from the LinkedIn Skills section (SDUI & classic)."""
    sec = _find_profile_section(soup, "skills", "Skills")
    if not sec:
        return []

    skills: list[str] = []
    seen_lower: set[str] = set()

    # SDUI skill cards
    sdui_cards = sec.select("[id^='com.linkedin.sdui.profile.skill(']") or sec.select(
        "[data-testid^='profile_Skills_'] div[componentkey^='entity-collection-item-']"
    )
    for card in sdui_cards:
        p_tag = card.select_one("p")
        if not p_tag:
            continue
        candidate = _clean_text(p_tag.get_text(" ", strip=True))
        if (
            candidate
            and len(candidate) <= 60
            and not _SKILL_NOISE_RE.match(candidate)
            and candidate.lower() not in seen_lower
        ):
            seen_lower.add(candidate.lower())
            skills.append(candidate)
    if skills:
        return skills

    # Classic LinkedIn skill list fallback
    for li in sec.select("li"):
        lines = _extract_aria_lines(li)
        if not lines:
            continue
        candidate = lines[0]
        if (
            not candidate
            or len(candidate) > 60
            or _SKILL_NOISE_RE.match(candidate)
            or candidate.lower().startswith("skills")
        ):
            continue
        if candidate.lower() not in seen_lower:
            seen_lower.add(candidate.lower())
            skills.append(candidate)

    return skills


def parse_contact_info_html(html: str) -> tuple[str, str]:
    """Extract (email, phone) from LinkedIn's Contact Info overlay modal HTML."""
    if not html:
        return "", ""
    soup = BeautifulSoup(html, "lxml")

    email = ""
    mailto = soup.select_one("a[href^='mailto:']")
    if mailto:
        candidate = mailto.get("href", "").replace("mailto:", "").strip()
        if _EMAIL_RE.fullmatch(candidate):
            email = candidate
    if not email:
        match = _EMAIL_RE.search(soup.get_text(" ", strip=True))
        if match:
            email = match.group(0).strip()

    phone = ""
    phone_sec = soup.select_one("section.ci-phone, div.ci-phone")
    if phone_sec:
        for span in phone_sec.select("span"):
            txt = _clean_text(span.get_text(" ", strip=True))
            if _PHONE_RE.search(txt) and len(re.sub(r"\D", "", txt)) >= 7:
                phone = txt
                break
    if not phone:
        # Fallback: look for any contact-type block mentioning Phone
        for block in soup.select(".pv-contact-info__contact-type, section, div"):
            block_txt = _clean_text(block.get_text(" ", strip=True))
            if "phone" in block_txt.lower() and len(block_txt) < 120:
                m = _PHONE_RE.search(block_txt)
                if m and len(re.sub(r"\D", "", m.group(0))) >= 7:
                    phone = m.group(0).strip()
                    break

    return email, phone


def _format_previous_roles(entries: list[ExperienceEntry], current_entry: ExperienceEntry | None, today: date) -> str:
    """Format past experience roles into a concise summary string."""
    parts: list[str] = []
    for entry in entries:
        if entry is current_entry:
            continue
        role_label = entry.title or "Role"
        if entry.company:
            role_label = f"{role_label} @ {entry.company}"

        duration_str = ""
        if entry.start_date and entry.end_date:
            yrs = years_between(entry.start_date, entry.end_date)
            date_span = f"{entry.start_date.strftime('%b %Y')} - {'Present' if entry.is_present else entry.end_date.strftime('%b %Y')}"
            duration_str = f" ({date_span}, {yrs:.1f} yrs)"
        elif entry.date_text:
            duration_str = f" ({entry.date_text})"

        parts.append(f"{role_label}{duration_str}")
    return "; ".join(parts)


_TOPCARD_NOISE_RE = re.compile(
    r"^(?:he/him|she/her|they/them|·|\d+(?:st|nd|rd)|·\s*\d+(?:st|nd|rd)|contact info|\d+\+?\s*(?:connections|followers))$",
    flags=re.IGNORECASE,
)


def _extract_top_card(soup: BeautifulSoup) -> tuple[str, str, str]:
    """Extract (full_name, headline, location) across classic and 2026 SDUI top cards."""
    full_name = ""
    for sel in (
        "h1.text-heading-xlarge",
        ".pv-text-details__left-panel h1",
        "main h1",
        "h1",
        "[componentkey^='ProfileVerificationTriggerRef'] h2",
        "main section h2",
    ):
        el = soup.select_one(sel)
        if el:
            candidate = _clean_text(el.get_text(" ", strip=True))
            if candidate and candidate.lower() not in {"highlights", "about", "activity", "experience", "education", "skills"}:
                full_name = candidate
                break

    headline = ""
    for sel in (
        ".pv-text-details__left-panel .text-body-medium",
        "main .text-body-medium.break-words",
        ".text-body-medium.break-words",
    ):
        el = soup.select_one(sel)
        if el:
            headline = _clean_text(el.get_text(" ", strip=True))
            if headline:
                break

    location = ""
    for sel in (
        ".pv-text-details__left-panel span.text-body-small.inline",
        "main span.text-body-small.inline.t-black--light",
        "span.text-body-small.inline.t-black--light",
    ):
        el = soup.select_one(sel)
        if el:
            candidate = _clean_text(el.get_text(" ", strip=True))
            if candidate and "connection" not in candidate.lower() and "follower" not in candidate.lower():
                location = candidate
                break

    # SDUI Top Card fallback for location & headline
    contact_link = soup.select_one("a[href*='/overlay/contact-info']")
    if not location and contact_link:
        row_div = contact_link.find_parent("div")
        if row_div:
            for p_tag in row_div.select("p"):
                txt = _clean_text(p_tag.get_text(" ", strip=True))
                if txt and not _TOPCARD_NOISE_RE.match(txt) and "contact info" not in txt.lower():
                    location = txt
                    break

    if not headline:
        top_section = None
        name_el = soup.select_one("[componentkey^='ProfileVerificationTriggerRef'] h2") or soup.select_one("main section h2")
        if name_el:
            top_section = name_el.find_parent("section")
        if top_section:
            for p_tag in top_section.select("p"):
                txt = _clean_text(p_tag.get_text(" ", strip=True))
                if (
                    not txt
                    or txt == full_name
                    or txt == location
                    or _TOPCARD_NOISE_RE.match(txt)
                    or "connections" in txt.lower()
                ):
                    continue
                headline = txt
                break

    return full_name, headline, location


def has_education_section(soup: BeautifulSoup) -> bool:
    """Return True if the LinkedIn profile contains an Education section."""
    if soup.find(id="education"):
        return True
    if soup.find(attrs={"data-testid": lambda v: isinstance(v, str) and v.startswith("profile_Education")}):
        return True
    if soup.find(attrs={"id": lambda v: isinstance(v, str) and "EducationTopLevelSection" in v}):
        return True
    edu_re = re.compile(r"^education(?:\s*\(\d+\))?$", flags=re.IGNORECASE)
    for sec in soup.find_all("section"):
        heading = sec.find(["h2", "h3"])
        if heading and edu_re.match(_clean_text(heading.get_text(" ", strip=True))):
            return True
    return False


def parse_profile_html(
    profile_html: str,
    contact_html: str = "",
    extra_keywords: list[str] | None = None,
    today: date | None = None,
    extra_snapshots: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministically parse all Stage 2 fields from profile HTML + Contact Info HTML."""
    ref_today = today or date.today()
    soup = BeautifulSoup(profile_html, "lxml")

    full_name, headline, location = _extract_top_card(soup)

    # Experience parsing (check extra scroll snapshots only if Experience wasn't in primary snapshot)
    entries = parse_experience_section(soup, today=ref_today)
    snapshot_soups: list[BeautifulSoup] | None = None
    if not entries and extra_snapshots:
        snapshot_soups = [BeautifulSoup(h, "lxml") for h in extra_snapshots]
        for snap in snapshot_soups:
            entries = parse_experience_section(snap, today=ref_today)
            if entries:
                break

    current_entry: ExperienceEntry | None = None
    for entry in entries:
        if entry.is_present:
            current_entry = entry
            break
    if current_entry is None and entries:
        current_entry = entries[0]

    current_company = current_entry.company if current_entry else ""
    current_designation = current_entry.title if current_entry else ""

    current_tenure: float | None = None
    if current_entry and current_entry.start_date:
        end_ref = ref_today if current_entry.is_present else (current_entry.end_date or ref_today)
        current_tenure = years_between(current_entry.start_date, end_ref)

    intervals = [(e.start_date, e.end_date) for e in entries if e.start_date and e.end_date]
    total_exp: float | None = merge_intervals_years(intervals) if intervals else None
    previous_roles_summary = _format_previous_roles(entries, current_entry, ref_today)

    # Skills + keyword enrichment
    dom_skills = parse_skills_section(soup)
    if not dom_skills and extra_snapshots:
        if snapshot_soups is None:
            snapshot_soups = [BeautifulSoup(h, "lxml") for h in extra_snapshots]
        for snap in snapshot_soups:
            dom_skills = parse_skills_section(snap)
            if dom_skills:
                break

    exp_text = " ".join(f"{e.title} {e.company}" for e in entries)
    keyword_hits = extract_tech_keywords(f"{headline} {exp_text}", extra_keywords=extra_keywords)

    merged_skills: list[str] = []
    seen_skill_lower: set[str] = set()
    for sk in dom_skills + keyword_hits:
        if sk.lower() not in seen_skill_lower:
            seen_skill_lower.add(sk.lower())
            merged_skills.append(sk)
    top_skills_str = ", ".join(merged_skills[:20])

    # Contact info
    email, phone = parse_contact_info_html(contact_html)

    # Role category classification (strictly separates Student vs IT/Non-IT Employee from Designation)
    has_edu = has_education_section(soup)
    if not has_edu and extra_snapshots:
        if snapshot_soups is None:
            snapshot_soups = [BeautifulSoup(h, "lxml") for h in extra_snapshots]
        has_edu = any(has_education_section(snap) for snap in snapshot_soups)

    role_category = classify_role_category(
        headline=headline,
        designation=current_designation,
        skills=f"{top_skills_str} {exp_text}".strip(),
        company=current_company,
        has_experience=bool(entries),
        has_education=has_edu,
    )

    return {
        "full_name": full_name,
        "headline": headline,
        "current_company": current_company,
        "current_designation": current_designation,
        "current_company_tenure_years": current_tenure,
        "previous_companies_roles": previous_roles_summary,
        "total_experience_years": total_exp,
        "location": location,
        "email": email,
        "phone": phone,
        "top_skills": top_skills_str,
        "role_category": role_category,
        "scrape_status": "Completed",
        "last_scraped_date": ref_today.isoformat(),
    }


def _load_extra_keywords(target_config_path: Path) -> list[str]:
    """Load target skill/role keywords from target_config.json if available."""
    if not target_config_path.exists():
        return []
    try:
        cfg = json.loads(target_config_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    keywords: list[str] = list(cfg.get("my_profile", {}).get("top_skills", []))
    for role in cfg.get("target_roles", []):
        keywords.extend(role.get("required_keywords", []))
        keywords.extend(role.get("preferred_keywords", []))
    return keywords


def _inspect_contact_info(page: Page, logger: logging.Logger) -> str:
    """Click the 'Contact info' overlay link, capture modal HTML, and close it cleanly."""
    selectors = (
        "a#top-card-text-details-contact-info",
        "a[href*='/overlay/contact-info']",
        "a:has-text('Contact info')",
    )
    for sel in selectors:
        try:
            link = page.locator(sel).first
            if link.count() > 0 and link.is_visible():
                link.click()
                modal = page.locator(
                    "div.artdeco-modal__content, [role='dialog']:has-text('Contact info'), dialog:has-text('Contact info')"
                ).first
                try:
                    modal.wait_for(state="visible", timeout=5000)
                    loader = modal.locator("[data-testid='loader']")
                    if loader.count() > 0:
                        loader.first.wait_for(state="detached", timeout=8000)
                except Exception:
                    pass
                time.sleep(random.uniform(0.8, 1.5))
                modal_html = modal.inner_html(timeout=5000) if modal.count() > 0 else page.content()
                # Close modal safely
                try:
                    close_btn = page.locator(
                        "button[data-dialog-dismiss], button[aria-label='Dismiss'], button.artdeco-modal__dismiss"
                    ).first
                    if close_btn.count() > 0 and close_btn.is_visible():
                        close_btn.click()
                    else:
                        page.keyboard.press("Escape")
                except Exception:
                    page.keyboard.press("Escape")
                time.sleep(0.8)
                return modal_html
        except Exception as exc:
            logger.debug("Contact info selector %s failed: %s", sel, exc)
    return ""


def _scroll_profile_to_top(page: Page) -> None:
    """Scroll both #workspace/main containers and window back to the top."""
    try:
        page.evaluate(
            """() => {
                const ws = document.getElementById('workspace') || document.querySelector('main');
                if (ws) ws.scrollTo({ top: 0, behavior: 'smooth' });
                window.scrollTo({ top: 0, behavior: 'smooth' });
            }"""
        )
    except Exception:
        pass
    time.sleep(random.uniform(1.0, 1.8))


def _simulate_profile_reading(page: Page) -> tuple[str, list[str]]:
    """Scroll through Experience, Education & Skills, capturing snapshots before scrolling up."""
    extra_snapshots: list[str] = []
    for step in range(1, 7):
        smooth_scroll_step(page, total_delta=random.randint(600, 850), steps=3)
        time.sleep(random.uniform(0.8, 1.5))
        if step in (2, 4):
            extra_snapshots.append(page.content())
    bottom_html = page.content()
    _scroll_profile_to_top(page)
    return bottom_html, extra_snapshots


def _handle_challenge_pause(page: Page, reason: str, logger: logging.Logger) -> bool:
    """Alert the user on CAPTCHA/authwall/rate-limit and let them resolve or abort."""
    logger.error("SECURITY / RATE-LIMIT PAUSE: %s", reason)
    print("\n" + "=" * 72, flush=True)
    print(f"ALERT: {reason}", flush=True)
    print("All previously scraped profiles are already saved in SQLite & Excel.", flush=True)
    print("You can inspect the browser window now:", flush=True)
    print("  - Press ENTER after resolving manually (if safe) to resume, OR", flush=True)
    print("  - Type 'q' and press ENTER (or Ctrl+C) to stop safely for today.", flush=True)
    print("=" * 72, flush=True)
    try:
        choice = input("Resume [Enter] or Quit [q]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if choice == "q":
        return False
    return detect_security_challenge(page) is None


def run_enrichment(settings: Settings | None = None, max_profiles: int | None = None) -> dict[str, int]:
    """Execute Stage 2 profile enrichment respecting daily caps and human delays."""
    cfg = settings or load_settings()
    logger = setup_logging("enrich_profiles")
    extra_keywords = _load_extra_keywords(cfg.target_config_path)

    stats = {"processed": 0, "completed": 0, "skipped": 0, "failed": 0}

    with PipelineDatabase(cfg.db_path, cfg.excel_path, logger=logger) as db:
        enriched_today = db.get_daily_enriched_count()
        remaining_quota = max(0, cfg.max_profiles_per_day - enriched_today)
        run_limit = min(remaining_quota, max_profiles) if (max_profiles is not None and max_profiles > 0) else remaining_quota
        logger.info(
            "Starting Stage 2 Enrichment | Today's quota: %d/%d used | Remaining: %d | This run cap: %d",
            enriched_today,
            cfg.max_profiles_per_day,
            remaining_quota,
            run_limit,
        )

        if remaining_quota <= 0 or run_limit <= 0:
            logger.info("Daily profile limit (%d) already reached. Stopping cleanly until tomorrow.", cfg.max_profiles_per_day)
            return stats

        pending = db.get_pending_connections(limit=run_limit)
        if not pending:
            logger.info("No Pending profiles found in SQLite. Run Stage 1 harvester or check Excel.")
            return stats

        logger.info("Loaded %d Pending profiles to enrich this run.", len(pending))
        next_break_at = random.randint(
            min(cfg.enrich_break_every_min, cfg.enrich_break_every_max),
            max(cfg.enrich_break_every_min, cfg.enrich_break_every_max),
        )

        with launch_persistent_browser(cfg, logger) as (_, page):
            try:
                ensure_logged_in(page, "https://www.linkedin.com/feed/", logger)
            except SecurityChallengeError as exc:
                logger.error("Could not start enrichment: %s", exc)
                return stats

            for idx, row in enumerate(pending, start=1):
                profile_url = row["profile_url"]
                logger.info("[%d/%d] Visiting: %s (%s)", idx, len(pending), row.get("full_name") or "Unknown", profile_url)

                try:
                    response = page.goto(profile_url, wait_until="domcontentloaded")
                    time.sleep(random.uniform(2.5, 4.5))

                    challenge = detect_security_challenge(page)
                    if challenge:
                        if not _handle_challenge_pause(page, challenge, logger):
                            logger.info("Stopping Stage 2 safely at user request.")
                            break
                        page.goto(profile_url, wait_until="domcontentloaded")
                        time.sleep(3.0)

                    # Detect unavailable / 404 profile pages
                    status_code = response.status if response else 200
                    page_title = (page.title() or "").lower()
                    if status_code == 404 or "page not found" in page_title or "profile unavailable" in page_title:
                        logger.warning("Profile unavailable/404 — marking Skipped: %s", profile_url)
                        db.save_enrichment_result(
                            profile_url,
                            {
                                "scrape_status": "Skipped",
                                "last_scraped_date": date.today().isoformat(),
                                "error_message": f"Unavailable (HTTP {status_code})",
                            },
                            count_towards_daily_quota=True,
                            sync_excel=True,
                        )
                        stats["processed"] += 1
                        stats["skipped"] += 1
                    else:
                        profile_html, extra_snapshots = _simulate_profile_reading(page)
                        contact_html = _inspect_contact_info(page, logger)

                        parsed = parse_profile_html(
                            profile_html=profile_html,
                            contact_html=contact_html,
                            extra_keywords=extra_keywords,
                            extra_snapshots=extra_snapshots,
                        )
                        db.save_enrichment_result(
                            profile_url,
                            parsed,
                            count_towards_daily_quota=True,
                            sync_excel=True,
                        )
                        stats["processed"] += 1
                        stats["completed"] += 1
                        logger.info(
                            "Enriched: %s | %s @ %s | Exp: %s yrs | Email: %s | Category: %s",
                            parsed.get("full_name") or row.get("full_name"),
                            parsed.get("current_designation") or "-",
                            parsed.get("current_company") or "-",
                            parsed.get("total_experience_years") if parsed.get("total_experience_years") is not None else "-",
                            parsed.get("email") or "None",
                            parsed.get("role_category"),
                        )

                except Exception as exc:
                    logger.exception("Failed to enrich %s: %s", profile_url, exc)
                    db.save_enrichment_result(
                        profile_url,
                        {
                            "scrape_status": "Failed",
                            "last_scraped_date": date.today().isoformat(),
                            "error_message": str(exc)[:300],
                        },
                        count_towards_daily_quota=True,
                        sync_excel=True,
                    )
                    stats["processed"] += 1
                    stats["failed"] += 1

                # Stop immediately if we reached the last profile for this run
                if idx >= len(pending):
                    break

                # Take a longer break every 15-20 profiles, otherwise normal randomized delay
                if stats["processed"] >= next_break_at:
                    human_sleep(
                        cfg.enrich_break_seconds_min,
                        cfg.enrich_break_seconds_max,
                        logger=logger,
                        reason=f"Extended human break after {stats['processed']} profiles",
                    )
                    next_break_at = stats["processed"] + random.randint(
                        min(cfg.enrich_break_every_min, cfg.enrich_break_every_max),
                        max(cfg.enrich_break_every_min, cfg.enrich_break_every_max),
                    )
                else:
                    human_sleep(
                        cfg.enrich_delay_min,
                        cfg.enrich_delay_max,
                        logger=logger,
                        reason="Waiting between profile visits",
                    )

        db.sync_to_excel()
        summary = db.get_summary_counts()
        logger.info(
            "Stage 2 finished | Run completed=%d, skipped=%d, failed=%d | Overall DB Completed=%d, Pending=%d",
            stats["completed"],
            stats["skipped"],
            stats["failed"],
            summary["completed"],
            summary["pending"],
        )
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stage 2: LinkedIn Profile Enrichment Engine")
    parser.add_argument("--limit", type=int, default=None, help="Maximum number of profiles to enrich in this run")
    parser.add_argument("--delay-min", type=float, default=None, help="Override minimum delay (seconds) between profiles")
    parser.add_argument("--delay-max", type=float, default=None, help="Override maximum delay (seconds) between profiles")
    args = parser.parse_args()
    cfg = load_settings()
    if args.delay_min is not None:
        cfg = replace(cfg, enrich_delay_min=args.delay_min)
    if args.delay_max is not None:
        cfg = replace(cfg, enrich_delay_max=args.delay_max)
    run_enrichment(settings=cfg, max_profiles=args.limit)
