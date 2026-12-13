"""Stage 3: Rule-Based Role Matcher & Template Outreach Engine.

Reads input/target_config.json, scores enriched LinkedIn contacts (0-100),
generates role-category-specific email drafts in Excel (DRY_RUN=True), or sends
approved/drafted emails via SMTP with optional resume attachment (DRY_RUN=False).
"""

from __future__ import annotations

import json
import logging
import mimetypes
import re
import smtplib
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any

from src.config import PROJECT_ROOT, Settings, load_settings
from src.database import PipelineDatabase
from src.utils import human_sleep, setup_logging, split_first_name


class _SafeFormatDict(dict):
    """Return placeholder unchanged if an unexpected template key appears."""

    def __missing__(self, key: str) -> str:
        return f"{{{key}}}"


def load_target_config(config_path: Path) -> dict[str, Any]:
    """Load and validate input/target_config.json."""
    if not config_path.exists():
        raise FileNotFoundError(f"Target config file not found: {config_path}")
    return json.loads(config_path.read_text(encoding="utf-8"))


def _keyword_in_text(keyword: str, lowered_text: str) -> bool:
    kw = keyword.strip().lower()
    if not kw:
        return False
    pattern = rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])"
    return bool(re.search(pattern, lowered_text))


def compute_match_score(contact: dict[str, Any], target_config: dict[str, Any]) -> tuple[int, str, list[str]]:
    """Compute a deterministic Match Score (0-100), best Matched Target Role, and shared skills.

    Scoring breakdown (max 100):
      - Required keywords overlap: up to 50 pts
      - Preferred keywords overlap: up to 25 pts
      - Shared skills with my_profile.top_skills: up to 15 pts
      - Preferred location match: 10 pts
    """
    searchable = " ".join(
        str(contact.get(field) or "")
        for field in (
            "headline",
            "top_skills",
            "current_designation",
            "current_company",
            "previous_companies_roles",
        )
    ).lower()

    location_text = f"{contact.get('location') or ''} {contact.get('headline') or ''}".lower()
    preferred_locations: list[str] = target_config.get("preferred_locations", [])
    location_hit = any(_keyword_in_text(loc, location_text) for loc in preferred_locations)
    location_score = 10.0 if location_hit else 0.0

    my_skills: list[str] = target_config.get("my_profile", {}).get("top_skills", [])
    matched_my_skills = [sk for sk in my_skills if _keyword_in_text(sk, searchable)]
    skill_score = 15.0 * min(1.0, len(matched_my_skills) / 3.0) if my_skills else 0.0

    target_roles: list[dict[str, Any]] = target_config.get("target_roles", [])
    if not target_roles:
        total = int(round(min(100.0, skill_score + location_score)))
        return total, "General Referral", matched_my_skills

    best_score = -1.0
    best_role_title = target_roles[0].get("title", "Target Role")
    best_role_keywords: list[str] = []

    for role in target_roles:
        req_kws: list[str] = role.get("required_keywords", [])
        pref_kws: list[str] = role.get("preferred_keywords", [])

        req_hits = [kw for kw in req_kws if _keyword_in_text(kw, searchable)]
        pref_hits = [kw for kw in pref_kws if _keyword_in_text(kw, searchable)]

        req_score = (50.0 * (len(req_hits) / len(req_kws))) if req_kws else 0.0
        pref_score = (25.0 * (len(pref_hits) / len(pref_kws))) if pref_kws else 0.0

        total = req_score + pref_score + skill_score + location_score
        if total > best_score:
            best_score = total
            best_role_title = role.get("title", "Target Role")
            best_role_keywords = req_hits + pref_hits

    shared: list[str] = []
    seen: set[str] = set()
    for item in matched_my_skills + best_role_keywords:
        if item.lower() not in seen:
            seen.add(item.lower())
            shared.append(item)

    clamped_score = max(0, min(100, int(round(best_score))))
    return clamped_score, best_role_title, shared


def render_email_template(
    contact: dict[str, Any],
    matched_role: str,
    shared_skills: list[str],
    target_config: dict[str, Any],
) -> tuple[str, str]:
    """Render personalized (subject, body) from role-category templates in target_config.json."""
    templates: dict[str, dict[str, str]] = target_config.get("email_templates", {})
    role_category = (contact.get("role_category") or "Other").strip()
    template = (
        templates.get(role_category)
        or templates.get("Other")
        or templates.get("IC / Engineer")
        or {
            "subject": "Quick hello & {matched_role} opportunities at {company}",
            "body": "Hi {first_name},\n\nI'm exploring {matched_role} roles ({my_summary}) and would love to connect regarding openings at {company}.\n\nBest,\n{my_name}",
        }
    )

    my_profile = target_config.get("my_profile", {})
    my_name = my_profile.get("name", "Pavan")
    my_summary = my_profile.get("current_role_summary", "AI & Full Stack Engineer")
    fallback_skills = ", ".join(my_profile.get("top_skills", [])[:3]) or "AI & software engineering"
    shared_str = ", ".join(shared_skills[:4]) if shared_skills else fallback_skills

    company = (contact.get("current_company") or "").strip() or "your team"
    full_name = (contact.get("full_name") or "").strip()
    first_name = split_first_name(full_name)
    designation = (contact.get("current_designation") or contact.get("headline") or "").strip()

    context = _SafeFormatDict(
        first_name=first_name,
        full_name=full_name or first_name,
        company=company,
        designation=designation,
        matched_role=matched_role,
        shared_skills=shared_str,
        my_name=my_name,
        my_summary=my_summary,
    )

    subject = template.get("subject", "").format_map(context).strip()
    body = template.get("body", "").format_map(context).strip()
    return subject, body


def _resolve_resume_path(target_config: dict[str, Any]) -> Path | None:
    raw = (target_config.get("my_profile", {}).get("resume_path") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    resolved = p if p.is_absolute() else (PROJECT_ROOT / p).resolve()
    return resolved if resolved.is_file() else None


def _build_email_message(
    from_addr: str,
    from_name: str,
    to_addr: str,
    subject: str,
    body: str,
    resume_path: Path | None = None,
) -> EmailMessage:
    """Construct a plain-text EmailMessage with optional resume attachment."""
    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_addr)) if from_name else from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(body)

    if resume_path and resume_path.is_file():
        mime_type, _ = mimetypes.guess_type(str(resume_path))
        maintype, subtype = (mime_type or "application/octet-stream").split("/", 1)
        msg.add_attachment(
            resume_path.read_bytes(),
            maintype=maintype,
            subtype=subtype,
            filename=resume_path.name,
        )
    return msg


def _open_smtp_connection(cfg: Settings) -> smtplib.SMTP:
    """Open an authenticated SMTP connection (SSL on 465, STARTTLS on 587)."""
    if not cfg.smtp_user or not cfg.smtp_password:
        raise ValueError("SMTP_USER and SMTP_PASSWORD must be configured in .env before sending (DRY_RUN=False).")

    if cfg.smtp_port == 465:
        server: smtplib.SMTP = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=30)
    else:
        server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30)
        server.ehlo()
        server.starttls()
        server.ehlo()

    server.login(cfg.smtp_user, cfg.smtp_password)
    return server


def run_outreach(settings: Settings | None = None) -> dict[str, int]:
    """Execute Stage 3 matching and either draft generation (DRY_RUN=True) or SMTP sending."""
    cfg = settings or load_settings()
    logger = setup_logging("outreach_agent")
    target_config = load_target_config(cfg.target_config_path)

    stats = {"evaluated": 0, "drafted": 0, "sent": 0, "skipped": 0}
    mode_label = "DRY_RUN (Drafting to Excel only)" if cfg.dry_run else "LIVE SMTP SEND"
    logger.info("Starting Stage 3 Outreach | Mode: %s | Min Match Score: %d", mode_label, cfg.min_match_score)

    with PipelineDatabase(cfg.db_path, cfg.excel_path, logger=logger) as db:
        if not cfg.dry_run:
            synced_edits = db.import_draft_edits_from_excel()
            if synced_edits:
                logger.info("Synced %d manual edits from 'Email Drafts' sheet in Excel.", synced_edits)

        candidates = db.get_outreach_candidates(include_drafted=not cfg.dry_run)
        if not candidates:
            logger.info("No eligible outreach candidates (Completed + Email present). Nothing to do.")
            return stats

        logger.info("Found %d eligible contacts with email addresses.", len(candidates))

        if cfg.dry_run:
            for contact in candidates:
                stats["evaluated"] += 1
                if (contact.get("role_category") or "").strip().lower() == "student":
                    stats["skipped"] += 1
                    continue
                score, matched_role, shared_skills = compute_match_score(contact, target_config)
                if score < cfg.min_match_score:
                    stats["skipped"] += 1
                    logger.info(
                        "Skipped %s (score %d < MIN_MATCH_SCORE %d)",
                        contact.get("full_name") or contact["profile_url"],
                        score,
                        cfg.min_match_score,
                    )
                    continue

                subject, body = render_email_template(contact, matched_role, shared_skills, target_config)
                db.save_email_draft(
                    profile_url=contact["profile_url"],
                    full_name=contact.get("full_name") or "",
                    email=contact["email"],
                    company=contact.get("current_company") or "",
                    role_category=contact.get("role_category") or "Other",
                    matched_target_role=matched_role,
                    match_score=score,
                    subject=subject,
                    body=body,
                    draft_status="Drafted",
                    outreach_status="Drafted",
                    sync_excel=True,
                )
                stats["drafted"] += 1
                logger.info(
                    "Drafted [%d]: %s <%s> | Score: %d | Role: %s",
                    stats["drafted"],
                    contact.get("full_name") or "Unknown",
                    contact["email"],
                    score,
                    matched_role,
                )

            db.sync_to_excel()
            logger.info(
                "Stage 3 DRY_RUN complete | Drafted: %d | Skipped: %d | Review 'Email Drafts' tab in %s",
                stats["drafted"],
                stats["skipped"],
                cfg.excel_path,
            )
            return stats

        # LIVE SMTP SENDING MODE (DRY_RUN=False)
        resume_path = _resolve_resume_path(target_config)
        if resume_path:
            logger.info("Resume attachment enabled: %s", resume_path)
        else:
            logger.info("No resume file found at configured path; sending plain-text emails without attachment.")

        from_name = cfg.smtp_from_name or target_config.get("my_profile", {}).get("name", "")
        send_queue: list[dict[str, Any]] = []

        for contact in candidates:
            stats["evaluated"] += 1
            if (contact.get("role_category") or "").strip().lower() == "student":
                stats["skipped"] += 1
                continue
            existing_draft = db.get_email_draft(contact["profile_url"])

            if existing_draft:
                draft_status = (existing_draft.get("draft_status") or "Drafted").strip()
                if draft_status.lower() == "skipped":
                    stats["skipped"] += 1
                    continue
                if cfg.send_only_approved and draft_status.lower() != "approved":
                    stats["skipped"] += 1
                    continue
                subject = existing_draft["subject"]
                body = existing_draft["body"]
                score = existing_draft.get("match_score")
                matched_role = existing_draft.get("matched_target_role") or ""
            else:
                score, matched_role, shared_skills = compute_match_score(contact, target_config)
                if score < cfg.min_match_score:
                    stats["skipped"] += 1
                    continue
                subject, body = render_email_template(contact, matched_role, shared_skills, target_config)
                db.save_email_draft(
                    profile_url=contact["profile_url"],
                    full_name=contact.get("full_name") or "",
                    email=contact["email"],
                    company=contact.get("current_company") or "",
                    role_category=contact.get("role_category") or "Other",
                    matched_target_role=matched_role,
                    match_score=score,
                    subject=subject,
                    body=body,
                    draft_status="Drafted",
                    outreach_status="Drafted",
                    sync_excel=True,
                )

            send_queue.append(
                {
                    "profile_url": contact["profile_url"],
                    "full_name": contact.get("full_name") or "",
                    "email": contact["email"],
                    "subject": subject,
                    "body": body,
                    "score": score,
                    "matched_role": matched_role,
                }
            )
            if len(send_queue) >= cfg.max_emails_per_run:
                break

        if not send_queue:
            logger.info("No emails queued for sending after filtering.")
            return stats

        logger.info("Sending %d emails via SMTP (%s:%d)...", len(send_queue), cfg.smtp_host, cfg.smtp_port)
        with _open_smtp_connection(cfg) as smtp:
            for idx, item in enumerate(send_queue, start=1):
                msg = _build_email_message(
                    from_addr=cfg.smtp_user,
                    from_name=from_name,
                    to_addr=item["email"],
                    subject=item["subject"],
                    body=item["body"],
                    resume_path=resume_path,
                )
                smtp.send_message(msg)
                db.mark_email_sent(item["profile_url"], sync_excel=True)
                stats["sent"] += 1
                logger.info(
                    "Sent [%d/%d]: %s <%s> | Role: %s",
                    idx,
                    len(send_queue),
                    item["full_name"] or "Unknown",
                    item["email"],
                    item["matched_role"],
                )
                if idx < len(send_queue):
                    human_sleep(
                        cfg.email_delay_min,
                        cfg.email_delay_max,
                        logger=logger,
                        reason="Waiting safely between outgoing emails",
                    )

        db.sync_to_excel()
        logger.info("Stage 3 LIVE SEND complete | Sent: %d | Skipped: %d", stats["sent"], stats["skipped"])
    return stats


if __name__ == "__main__":
    run_outreach()
