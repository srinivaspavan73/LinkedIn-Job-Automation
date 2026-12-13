"""Shared utility helpers for URL normalization, date parsing, interval merging, and role rules."""

from __future__ import annotations

import calendar
import logging
import random
import re
import sys
import time
from datetime import date, datetime
from urllib.parse import urlsplit

from dateutil import parser as date_parser

ROLE_CATEGORIES = (
    "Student",
    "IT Employee",
    "Non-IT Employee",
    "Other",
)

# Built-in deterministic tech keyword catalog (case-insensitive matching, canonical casing output).
DEFAULT_TECH_KEYWORDS: tuple[str, ...] = (
    "Python",
    "TypeScript",
    "JavaScript",
    "React",
    "Next.js",
    "Node.js",
    "Angular",
    "Vue.js",
    "Java",
    "Spring Boot",
    "C#",
    ".NET",
    "Go",
    "Golang",
    "Rust",
    "C++",
    "SQL",
    "PostgreSQL",
    "MySQL",
    "MongoDB",
    "Redis",
    "GraphQL",
    "REST API",
    "FastAPI",
    "Django",
    "Flask",
    "Docker",
    "Kubernetes",
    "Terraform",
    "AWS",
    "Azure",
    "GCP",
    "CI/CD",
    "GitHub Actions",
    "Linux",
    "Microservices",
    "Kafka",
    "Spark",
    "Databricks",
    "Snowflake",
    "PyTorch",
    "TensorFlow",
    "Scikit-learn",
    "Machine Learning",
    "Deep Learning",
    "NLP",
    "Generative AI",
    "GenAI",
    "LLM",
    "RAG",
    "AI Agents",
    "LangChain",
    "LangGraph",
    "AutoGen",
    "CrewAI",
    "OpenAI",
    "Azure AI",
    "Copilot Studio",
    "Power Platform",
    "Power Automate",
    "Power Apps",
    "Power BI",
    "Dataverse",
    "Dynamics 365",
    "SharePoint",
    "Playwright",
    "Selenium",
    "Tailwind CSS",
    "HTML",
    "CSS",
)

_NON_IT_EXPLICIT_PATTERNS = (
    r"\brecruit(?:er|ing|ment)\b",
    r"\btalent\s+acquisition\b",
    r"\bta\s+(?:lead|partner|specialist|manager|head)\b",
    r"\bhuman\s+resources\b",
    r"\bhr\b",
    r"\bhrbp\b",
    r"\bpeople\s+(?:ops|operations|partner)\b",
    r"\bstaffing\b",
    r"\bsourc(?:er|ing)\b",
    r"\bchro\b",
    r"\bsales\b",
    r"\bbusiness\s+development\b",
    r"\bmarketing\b",
    r"\baccount(?:ant|ing)\b",
    r"\bfinance\b",
    r"\boperations\b",
    r"\bsupply\s+chain\b",
    r"\bprocurement\b",
    r"\blegal\b",
    r"\bprofessor\b",
    r"\bassistant\s+professor\b",
    r"\blecturer\b",
    r"\bplacement\s+(?:officer|director)\b",
    r"\baptitude\s+trainer\b",
    r"\b(?:mechanical|civil|electrical|chemical|biomedical|manufacturing|industrial)\s+(?:test\s+)?engineer\b",
    r"\b(?:radio\s+frequency|rf)\b",
    r"\badministrative\b",
    r"\boffice\s+manager\b",
    r"\bcustomer\s+(?:support|service)\b",
)

_IT_EXPLICIT_PATTERNS = (
    r"\b(?:software|ai|ml|ai/ml|genai|data|cloud|devops|sre|mlops|platform|cyber\s*security|security|qa|test|automation|full[\s-]?stack|front[\s-]?end|back[\s-]?end|web|mobile|ios|android|embedded|firmware|systems|network|solutions|database|product\s+development|power\s+platform|servicenow|salesforce|sap|mulesoft|workday|dynamics)\s*(?:engineer|developer|architect|specialist|consultant|administrator|lead|manager|intern|trainee)\b",
    r"\b(?:developer|programmer|coder|sde|swe|sdet|devops|sre|mlops|cto|cio|ciso)\b",
    r"\b(?:data\s+(?:scientist|analyst|engineer)|business\s+intelligence|bi\s+developer)\b",
    r"\b(?:engineering\s+manager|software\s+development\s+manager|sdm|tech(?:nical)?\s+lead|tlm|scrum\s+master)\b",
    r"\b(?:ui\s*/?\s*ux|ux\s+designer|ui\s+designer)\b",
    r"\b(?:member\s+of\s+technical\s+staff|mts|programmer\s+analyst(?:\s+trainee)?|pat)\b",
    r"\b(?:copilot\s+studio|power\s+platform|abap|react|python|java|angular|node\.?js|\.net|c#)\b",
    r"\b(?:it|information\s+technology|technical)\s+(?:engineer|analyst|consultant|specialist|trainer|architect|manager|lead)\b",
    r"\bproject\s+lead\b",
)

_GENERIC_ROLE_PATTERNS = (
    r"\b(?:associate|senior\s+associate|trainee|intern|analyst|consultant|specialist|engineer|manager|lead|director|founder|co-founder|executive)\b",
)

_IT_CONTEXT_HINT_RE = re.compile(
    r"\b(?:software|tech|technologies|devs|dev|digital|systems|engineering|linux|security|infrastructure|ai|ml|data|cloud|python|java|javascript|typescript|react|sql|aws|azure|gcp|sap|servicenow|salesforce|dynamics|power\s+platform|copilot|devops|cyber|infosys|tcs|wipro|cognizant|accenture|capgemini|epam|hcl|tech\s+mahindra|deloitte|microsoft|google|amazon|cisco|dell|paypal|veeva|embedur)\b",
    flags=re.IGNORECASE,
)


def setup_logging(name: str = "linkedin_pipeline", level: int = logging.INFO) -> logging.Logger:
    """Configure console logging with concise timestamps and UTF-8 safe output."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            fmt="%(asctime)s | %(levelname)-7s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    logger.setLevel(level)
    return logger


def human_sleep(min_seconds: float, max_seconds: float, logger: logging.Logger | None = None, reason: str = "") -> float:
    """Sleep for a randomized duration between min_seconds and max_seconds."""
    low = max(0.0, min(min_seconds, max_seconds))
    high = max(low, max(min_seconds, max_seconds))
    duration = random.uniform(low, high)
    if logger and reason:
        logger.info("%s — sleeping %.1fs...", reason, duration)
    time.sleep(duration)
    return duration


def normalize_profile_url(raw_url: str | None) -> str | None:
    """Normalize a LinkedIn profile URL to canonical https://www.linkedin.com/in/<slug>."""
    if not raw_url:
        return None
    cleaned = raw_url.strip()
    if cleaned.startswith("/"):
        cleaned = f"https://www.linkedin.com{cleaned}"
    elif not cleaned.startswith(("http://", "https://")):
        if "linkedin.com" in cleaned:
            cleaned = f"https://{cleaned}"
        else:
            return None

    parts = urlsplit(cleaned)
    host = parts.netloc.lower()
    if "linkedin.com" not in host:
        return None

    path = re.sub(r"/+", "/", parts.path).strip("/")
    match = re.match(r"^(in/[^/]+)", path, flags=re.IGNORECASE)
    if not match:
        return None

    canonical_slug_path = match.group(1).lower()
    return f"https://www.linkedin.com/{canonical_slug_path}"


def _clean_date_text(text: str) -> str:
    """Strip duration suffixes and parenthetical notes from a date string."""
    # Remove anything after bullet / middle dot (e.g. "Jan 2022 - Present · 2 yrs 4 mos")
    base = re.split(r"[·•|]", text)[0]
    base = re.sub(r"\([^)]*\)", "", base)
    return re.sub(r"\s+", " ", base).strip()


def parse_date_token(token: str, today: date | None = None, is_end: bool = False, start_year_hint: int | None = None) -> date | None:
    """Parse a single date token such as 'Present', 'Jan 2022', or '2021'."""
    ref_today = today or date.today()
    cleaned = token.strip().strip(".,-–—")
    if not cleaned:
        return None

    if re.fullmatch(r"(?:present|current|now|till\s+date|to\s+date)", cleaned, flags=re.IGNORECASE):
        return ref_today

    year_only = re.fullmatch(r"(19\d{2}|20\d{2})", cleaned)
    if year_only:
        year = int(year_only.group(1))
        if is_end and start_year_hint is not None and year == start_year_hint:
            return min(ref_today, date(year, 12, 31))
        return date(year, 1, 1)

    try:
        # Use day=1 default so "Jan 2022" resolves deterministically.
        parsed = date_parser.parse(cleaned, default=datetime(1900, 1, 1), fuzzy=True)
        if parsed.year < 1950 or parsed.year > ref_today.year + 1:
            return None
        if is_end:
            last_day = calendar.monthrange(parsed.year, parsed.month)[1]
            return min(ref_today, date(parsed.year, parsed.month, last_day))
        return date(parsed.year, parsed.month, 1)
    except (ValueError, OverflowError):
        return None


def parse_date_range(raw_text: str, today: date | None = None) -> tuple[date | None, date | None, bool]:
    """Parse an experience date range into (start_date, end_date, is_present)."""
    if not raw_text:
        return None, None, False

    ref_today = today or date.today()
    cleaned = _clean_date_text(raw_text)
    if not cleaned:
        return None, None, False

    # Split on dash/en-dash/em-dash or ' to '
    parts = re.split(r"\s*(?:-|–|—|\bto\b)\s*", cleaned, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) == 2:
        start_raw, end_raw = parts[0], parts[1]
        is_present = bool(re.search(r"\b(?:present|current|now)\b", end_raw, flags=re.IGNORECASE))
        start_dt = parse_date_token(start_raw, today=ref_today, is_end=False)
        end_dt = parse_date_token(
            end_raw,
            today=ref_today,
            is_end=True,
            start_year_hint=start_dt.year if start_dt else None,
        )
        if start_dt and end_dt and end_dt < start_dt:
            end_dt = start_dt
        return start_dt, end_dt, is_present

    # Single date fallback (e.g., "Jan 2023")
    single_dt = parse_date_token(cleaned, today=ref_today, is_end=False)
    return single_dt, single_dt, False


def years_between(start_dt: date, end_dt: date) -> float:
    """Compute elapsed years between two dates, rounded to 1 decimal place."""
    if end_dt <= start_dt:
        return 0.0
    return round((end_dt - start_dt).days / 365.25, 1)


def merge_intervals_years(intervals: list[tuple[date, date]]) -> float:
    """Merge overlapping date intervals and return total duration in years (1 decimal)."""
    valid = sorted((s, e) for s, e in intervals if s and e and e >= s)
    if not valid:
        return 0.0

    merged: list[list[date]] = [[valid[0][0], valid[0][1]]]
    for start_dt, end_dt in valid[1:]:
        prev_end = merged[-1][1]
        if start_dt <= prev_end:
            if end_dt > prev_end:
                merged[-1][1] = end_dt
        else:
            merged.append([start_dt, end_dt])

    total_days = sum((end_dt - start_dt).days for start_dt, end_dt in merged)
    return round(total_days / 365.25, 1)


def classify_role_category(
    headline: str = "",
    designation: str = "",
    skills: str = "",
    company: str = "",
    has_experience: bool | None = None,
    has_education: bool = False,
) -> str:
    """Classify a profile into Student, IT Employee, Non-IT Employee, or Other.

    When has_experience is False, returns 'Student' if an Education section exists
    (otherwise 'Other'). When has_experience is True, classifies strictly from the
    Experience designation (falling back to company/skills only for generic titles
    like Associate/Intern/Trainee), never letting student headlines override roles.
    """
    if has_experience is False:
        return "Student" if has_education else "Other"

    role_text = (designation or "").strip().lower()
    if not role_text and has_experience is None:
        role_text = (headline or "").strip().lower()

    if not role_text:
        return "Non-IT Employee" if has_experience else ("Student" if has_education else "Other")

    for pattern in _NON_IT_EXPLICIT_PATTERNS:
        if re.search(pattern, role_text):
            return "Non-IT Employee"

    for pattern in _IT_EXPLICIT_PATTERNS:
        if re.search(pattern, role_text):
            return "IT Employee"

    # Generic titles (e.g., "Associate", "Trainee", "Consultant"): check company & skills for IT signals.
    if any(re.search(p, role_text) for p in _GENERIC_ROLE_PATTERNS):
        context_text = f"{company or ''} {skills or ''}"
        if _IT_CONTEXT_HINT_RE.search(context_text):
            return "IT Employee"

    return "Non-IT Employee"


def extract_tech_keywords(text: str, extra_keywords: list[str] | None = None) -> list[str]:
    """Match known tech stack keywords inside free text, preserving canonical casing."""
    if not text:
        return []

    catalog: dict[str, str] = {kw.lower(): kw for kw in DEFAULT_TECH_KEYWORDS}
    for extra in extra_keywords or []:
        cleaned = extra.strip()
        if cleaned and cleaned.lower() not in catalog:
            catalog[cleaned.lower()] = cleaned

    lowered = text.lower()
    matched: list[str] = []
    for kw_lower, canonical in catalog.items():
        # Use non-alphanumeric boundary checks so C#, .NET, Node.js, AI match reliably
        pattern = rf"(?<![a-z0-9]){re.escape(kw_lower)}(?![a-z0-9])"
        if re.search(pattern, lowered):
            matched.append(canonical)
    return matched


def split_first_name(full_name: str | None) -> str:
    """Extract a clean first name for email greetings."""
    if not full_name:
        return "there"
    cleaned = re.sub(r"\s+", " ", full_name).strip()
    if not cleaned:
        return "there"
    first = cleaned.split(" ")[0].strip(",.")
    return first or "there"
