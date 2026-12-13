"""SQLite persistence and continuous atomic Excel synchronization."""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from src.utils import normalize_profile_url

CONNECTIONS_HEADERS: tuple[str, ...] = (
    "Profile URL",
    "Full Name",
    "Headline",
    "Current Company",
    "Current Designation",
    "Current Company Tenure (Years)",
    "Previous Companies & Roles",
    "Total Experience (Years)",
    "Location",
    "Email",
    "Phone",
    "Top Skills / Tech Stack",
    "Role Category",
    "Scrape Status",
    "Last Scraped Date",
    "Match Score",
    "Matched Target Role",
    "Outreach Status",
)

EMAIL_DRAFTS_HEADERS: tuple[str, ...] = (
    "Profile URL",
    "Full Name",
    "Email",
    "Company",
    "Role Category",
    "Matched Target Role",
    "Match Score",
    "Subject",
    "Body",
    "Draft Status",
    "Updated At",
)

_COLUMN_WIDTHS: dict[str, int] = {
    "Profile URL": 42,
    "Full Name": 24,
    "Headline": 40,
    "Current Company": 24,
    "Current Designation": 28,
    "Current Company Tenure (Years)": 16,
    "Previous Companies & Roles": 45,
    "Total Experience (Years)": 16,
    "Location": 22,
    "Email": 28,
    "Phone": 18,
    "Top Skills / Tech Stack": 38,
    "Role Category": 20,
    "Scrape Status": 14,
    "Last Scraped Date": 18,
    "Match Score": 12,
    "Matched Target Role": 30,
    "Outreach Status": 16,
    "Company": 24,
    "Subject": 44,
    "Body": 65,
    "Draft Status": 14,
    "Updated At": 20,
}

_HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
_HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)


def _utc_now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class PipelineDatabase:
    """Manages SQLite state and syncs every change to the master Excel workbook."""

    def __init__(self, db_path: Path, excel_path: Path, logger: logging.Logger | None = None) -> None:
        self.db_path = Path(db_path)
        self.excel_path = Path(excel_path)
        self.logger = logger or logging.getLogger("linkedin_pipeline")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.excel_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def close(self) -> None:
        """Close the SQLite connection cleanly."""
        if self.conn:
            self.conn.close()

    def __enter__(self) -> "PipelineDatabase":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _init_schema(self) -> None:
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS connections (
                    profile_url TEXT PRIMARY KEY,
                    full_name TEXT DEFAULT '',
                    headline TEXT DEFAULT '',
                    current_company TEXT DEFAULT '',
                    current_designation TEXT DEFAULT '',
                    current_company_tenure_years REAL,
                    previous_companies_roles TEXT DEFAULT '',
                    total_experience_years REAL,
                    location TEXT DEFAULT '',
                    email TEXT DEFAULT '',
                    phone TEXT DEFAULT '',
                    top_skills TEXT DEFAULT '',
                    role_category TEXT DEFAULT '',
                    scrape_status TEXT NOT NULL DEFAULT 'Pending',
                    last_scraped_date TEXT DEFAULT '',
                    match_score INTEGER,
                    matched_target_role TEXT DEFAULT '',
                    outreach_status TEXT NOT NULL DEFAULT 'Not Started',
                    error_message TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_connections_scrape_status
                    ON connections(scrape_status);

                CREATE INDEX IF NOT EXISTS idx_connections_outreach_status
                    ON connections(outreach_status);

                CREATE TABLE IF NOT EXISTS daily_stats (
                    stat_date TEXT PRIMARY KEY,
                    connections_harvested INTEGER NOT NULL DEFAULT 0,
                    profiles_enriched INTEGER NOT NULL DEFAULT 0,
                    emails_sent INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS email_drafts (
                    profile_url TEXT PRIMARY KEY,
                    full_name TEXT DEFAULT '',
                    email TEXT DEFAULT '',
                    company TEXT DEFAULT '',
                    role_category TEXT DEFAULT '',
                    matched_target_role TEXT DEFAULT '',
                    match_score INTEGER,
                    subject TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL DEFAULT '',
                    draft_status TEXT NOT NULL DEFAULT 'Drafted',
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(profile_url) REFERENCES connections(profile_url) ON DELETE CASCADE
                );
                """
            )

    # ------------------------------------------------------------------
    # Stage 1: Harvesting helpers
    # ------------------------------------------------------------------
    def connection_exists(self, raw_url: str) -> bool:
        """Return True if normalized Profile URL already exists in SQLite."""
        url = normalize_profile_url(raw_url)
        if not url:
            return False
        cur = self.conn.execute("SELECT 1 FROM connections WHERE profile_url = ?", (url,))
        return cur.fetchone() is not None

    def upsert_harvested_connection(
        self,
        raw_url: str,
        full_name: str,
        headline: str,
        sync_excel: bool = True,
    ) -> bool:
        """Insert a new harvested connection with Scrape Status='Pending'.

        Returns True if a brand-new row was inserted, False if it already existed or URL was invalid.
        """
        profile_url = normalize_profile_url(raw_url)
        if not profile_url:
            return False

        now = _utc_now_iso()
        today_str = date.today().isoformat()
        clean_name = (full_name or "").strip()
        clean_headline = (headline or "").strip()

        with self.conn:
            existing = self.conn.execute(
                "SELECT full_name, headline FROM connections WHERE profile_url = ?",
                (profile_url,),
            ).fetchone()
            if existing is not None:
                # Refresh basic metadata only if currently empty, without resetting scrape_status.
                updated_name = existing["full_name"] or clean_name
                updated_headline = existing["headline"] or clean_headline
                if updated_name != existing["full_name"] or updated_headline != existing["headline"]:
                    self.conn.execute(
                        """
                        UPDATE connections
                        SET full_name = ?, headline = ?, updated_at = ?
                        WHERE profile_url = ?
                        """,
                        (updated_name, updated_headline, now, profile_url),
                    )
                    if sync_excel:
                        self.sync_to_excel()
                return False

            self.conn.execute(
                """
                INSERT INTO connections (
                    profile_url, full_name, headline,
                    scrape_status, outreach_status, created_at, updated_at
                ) VALUES (?, ?, ?, 'Pending', 'Not Started', ?, ?)
                """,
                (profile_url, clean_name, clean_headline, now, now),
            )
            self._increment_daily_stat(today_str, "connections_harvested", 1)

        if sync_excel:
            self.sync_to_excel()
        return True

    # ------------------------------------------------------------------
    # Stage 2: Enrichment helpers
    # ------------------------------------------------------------------
    def get_pending_connections(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Return connections with Scrape Status == 'Pending' in deterministic order."""
        sql = "SELECT * FROM connections WHERE scrape_status = 'Pending' ORDER BY created_at ASC"
        params: tuple[Any, ...] = ()
        if limit is not None and limit > 0:
            sql += " LIMIT ?"
            params = (limit,)
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_daily_enriched_count(self, stat_date: str | None = None) -> int:
        """Return the number of profiles processed today."""
        target_date = stat_date or date.today().isoformat()
        row = self.conn.execute(
            "SELECT profiles_enriched FROM daily_stats WHERE stat_date = ?",
            (target_date,),
        ).fetchone()
        return int(row["profiles_enriched"]) if row else 0

    def _increment_daily_stat(self, stat_date: str, column: str, delta: int = 1) -> None:
        if column not in {"connections_harvested", "profiles_enriched", "emails_sent"}:
            raise ValueError(f"Unsupported daily_stats column: {column}")
        self.conn.execute(
            f"""
            INSERT INTO daily_stats (stat_date, {column})
            VALUES (?, ?)
            ON CONFLICT(stat_date) DO UPDATE SET {column} = {column} + excluded.{column}
            """,
            (stat_date, delta),
        )

    def save_enrichment_result(
        self,
        profile_url: str,
        data: dict[str, Any],
        count_towards_daily_quota: bool = True,
        sync_excel: bool = True,
    ) -> None:
        """Persist enriched profile fields to SQLite and sync to Excel."""
        now = _utc_now_iso()
        today_str = date.today().isoformat()

        with self.conn:
            self.conn.execute(
                """
                UPDATE connections
                SET
                    full_name = COALESCE(NULLIF(?, ''), full_name),
                    headline = COALESCE(NULLIF(?, ''), headline),
                    current_company = ?,
                    current_designation = ?,
                    current_company_tenure_years = ?,
                    previous_companies_roles = ?,
                    total_experience_years = ?,
                    location = ?,
                    email = ?,
                    phone = ?,
                    top_skills = ?,
                    role_category = ?,
                    scrape_status = ?,
                    last_scraped_date = ?,
                    error_message = ?,
                    updated_at = ?
                WHERE profile_url = ?
                """,
                (
                    data.get("full_name", ""),
                    data.get("headline", ""),
                    data.get("current_company", ""),
                    data.get("current_designation", ""),
                    data.get("current_company_tenure_years"),
                    data.get("previous_companies_roles", ""),
                    data.get("total_experience_years"),
                    data.get("location", ""),
                    data.get("email", ""),
                    data.get("phone", ""),
                    data.get("top_skills", ""),
                    data.get("role_category", ""),
                    data.get("scrape_status", "Completed"),
                    data.get("last_scraped_date", today_str),
                    data.get("error_message", ""),
                    now,
                    profile_url,
                ),
            )
            if count_towards_daily_quota:
                self._increment_daily_stat(today_str, "profiles_enriched", 1)

        if sync_excel:
            self.sync_to_excel()

    # ------------------------------------------------------------------
    # Stage 3: Matching & Outreach helpers
    # ------------------------------------------------------------------
    def get_outreach_candidates(self, include_drafted: bool = False) -> list[dict[str, Any]]:
        """Fetch completed profiles that have an email address and eligible outreach status."""
        statuses = ("'Not Started'", "'Drafted'") if include_drafted else ("'Not Started'",)
        status_list = ", ".join(statuses)
        rows = self.conn.execute(
            f"""
            SELECT *
            FROM connections
            WHERE scrape_status = 'Completed'
              AND TRIM(COALESCE(email, '')) != ''
              AND outreach_status IN ({status_list})
            ORDER BY COALESCE(match_score, -1) DESC, updated_at ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_email_draft(self, profile_url: str) -> dict[str, Any] | None:
        """Fetch an existing email draft by profile_url."""
        row = self.conn.execute(
            "SELECT * FROM email_drafts WHERE profile_url = ?",
            (profile_url,),
        ).fetchone()
        return dict(row) if row else None

    def save_email_draft(
        self,
        profile_url: str,
        full_name: str,
        email: str,
        company: str,
        role_category: str,
        matched_target_role: str,
        match_score: int,
        subject: str,
        body: str,
        draft_status: str = "Drafted",
        outreach_status: str = "Drafted",
        sync_excel: bool = True,
    ) -> None:
        """Upsert a personalized email draft and update connection match/outreach status."""
        now = _utc_now_iso()
        with self.conn:
            self.conn.execute(
                """
                UPDATE connections
                SET
                    match_score = ?,
                    matched_target_role = ?,
                    outreach_status = ?,
                    updated_at = ?
                WHERE profile_url = ?
                """,
                (match_score, matched_target_role, outreach_status, now, profile_url),
            )
            self.conn.execute(
                """
                INSERT INTO email_drafts (
                    profile_url, full_name, email, company, role_category,
                    matched_target_role, match_score, subject, body, draft_status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_url) DO UPDATE SET
                    full_name = excluded.full_name,
                    email = excluded.email,
                    company = excluded.company,
                    role_category = excluded.role_category,
                    matched_target_role = excluded.matched_target_role,
                    match_score = excluded.match_score,
                    subject = excluded.subject,
                    body = excluded.body,
                    draft_status = excluded.draft_status,
                    updated_at = excluded.updated_at
                """,
                (
                    profile_url,
                    full_name,
                    email,
                    company,
                    role_category,
                    matched_target_role,
                    match_score,
                    subject,
                    body,
                    draft_status,
                    now,
                ),
            )

        if sync_excel:
            self.sync_to_excel()

    def mark_email_sent(self, profile_url: str, sync_excel: bool = True) -> None:
        """Mark connection and email draft as Sent and increment daily sent counter."""
        now = _utc_now_iso()
        today_str = date.today().isoformat()
        with self.conn:
            self.conn.execute(
                "UPDATE connections SET outreach_status = 'Sent', updated_at = ? WHERE profile_url = ?",
                (now, profile_url),
            )
            self.conn.execute(
                "UPDATE email_drafts SET draft_status = 'Sent', updated_at = ? WHERE profile_url = ?",
                (now, profile_url),
            )
            self._increment_daily_stat(today_str, "emails_sent", 1)

        if sync_excel:
            self.sync_to_excel()

    def get_summary_counts(self) -> dict[str, int]:
        """Return quick pipeline status counts for logging."""
        row = self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN scrape_status = 'Pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN scrape_status = 'Completed' THEN 1 ELSE 0 END) AS completed,
                SUM(CASE WHEN scrape_status = 'Skipped' THEN 1 ELSE 0 END) AS skipped,
                SUM(CASE WHEN scrape_status = 'Failed' THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN outreach_status = 'Drafted' THEN 1 ELSE 0 END) AS drafted,
                SUM(CASE WHEN outreach_status = 'Sent' THEN 1 ELSE 0 END) AS sent
            FROM connections
            """
        ).fetchone()
        return {k: int(row[k] or 0) for k in row.keys()}

    # ------------------------------------------------------------------
    # Excel Synchronization
    # ------------------------------------------------------------------
    def import_draft_edits_from_excel(self) -> int:
        """Sync manual user edits (Subject, Body, Draft Status) from Email Drafts sheet into SQLite."""
        if not self.excel_path.exists():
            return 0
        try:
            wb = load_workbook(self.excel_path, data_only=True)
        except Exception as exc:
            self.logger.warning("Could not read %s for draft edits: %s", self.excel_path, exc)
            return 0

        if "Email Drafts" not in wb.sheetnames:
            wb.close()
            return 0

        ws = wb["Email Drafts"]
        rows_iter = ws.iter_rows(values_only=True)
        header_row = next(rows_iter, None)
        if not header_row:
            wb.close()
            return 0

        col_idx = {str(name).strip(): i for i, name in enumerate(header_row) if name is not None}
        required = {"Profile URL", "Subject", "Body", "Draft Status"}
        if not required.issubset(col_idx):
            wb.close()
            return 0

        updated = 0
        now = _utc_now_iso()
        with self.conn:
            for row in rows_iter:
                raw_url = row[col_idx["Profile URL"]]
                profile_url = normalize_profile_url(str(raw_url) if raw_url else "")
                if not profile_url:
                    continue
                subject = str(row[col_idx["Subject"]] or "")
                body = str(row[col_idx["Body"]] or "")
                draft_status = str(row[col_idx["Draft Status"]] or "Drafted").strip()
                res = self.conn.execute(
                    """
                    UPDATE email_drafts
                    SET subject = ?, body = ?, draft_status = ?, updated_at = ?
                    WHERE profile_url = ? AND draft_status != 'Sent'
                    """,
                    (subject, body, draft_status, now, profile_url),
                )
                if res.rowcount > 0:
                    updated += 1
        wb.close()
        return updated

    def sync_to_excel(self) -> bool:
        """Write the full SQLite state atomically to output/linkedin_connections_enriched.xlsx."""
        conn_rows = self.conn.execute(
            """
            SELECT
                profile_url, full_name, headline, current_company, current_designation,
                current_company_tenure_years, previous_companies_roles, total_experience_years,
                location, email, phone, top_skills, role_category, scrape_status,
                last_scraped_date, match_score, matched_target_role, outreach_status
            FROM connections
            ORDER BY created_at ASC
            """
        ).fetchall()

        draft_rows = self.conn.execute(
            """
            SELECT
                profile_url, full_name, email, company, role_category,
                matched_target_role, match_score, subject, body, draft_status, updated_at
            FROM email_drafts
            ORDER BY COALESCE(match_score, 0) DESC, updated_at DESC
            """
        ).fetchall()

        wb = Workbook()
        ws_conn = wb.active
        ws_conn.title = "Connections"
        self._populate_sheet(ws_conn, CONNECTIONS_HEADERS, conn_rows, wrap_cols={"Previous Companies & Roles", "Top Skills / Tech Stack"})

        ws_drafts = wb.create_sheet(title="Email Drafts")
        self._populate_sheet(ws_drafts, EMAIL_DRAFTS_HEADERS, draft_rows, wrap_cols={"Subject", "Body"})

        tmp_path = self.excel_path.with_name(f"{self.excel_path.stem}.tmp{self.excel_path.suffix}")
        try:
            wb.save(tmp_path)
            os.replace(tmp_path, self.excel_path)
            return True
        except PermissionError:
            self.logger.warning(
                "Excel file '%s' is currently open/locked. SQLite state is saved safely; close Excel to allow sync.",
                self.excel_path,
            )
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            return False
        finally:
            wb.close()

    def _populate_sheet(
        self,
        ws: Any,
        headers: tuple[str, ...],
        rows: list[sqlite3.Row],
        wrap_cols: set[str] | None = None,
    ) -> None:
        wrap_cols = wrap_cols or set()
        ws.append(list(headers))
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, len(rows) + 1)}"

        for col_idx, header in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = _HEADER_FILL
            cell.font = _HEADER_FONT
            cell.alignment = Alignment(horizontal="left", vertical="center")
            ws.column_dimensions[get_column_letter(col_idx)].width = _COLUMN_WIDTHS.get(header, 20)

        for row_idx, db_row in enumerate(rows, start=2):
            values = [db_row[i] for i in range(len(headers))]
            ws.append(values)
            for col_idx, header in enumerate(headers, start=1):
                if header in wrap_cols:
                    ws.cell(row=row_idx, column=col_idx).alignment = Alignment(wrap_text=True, vertical="top")
                else:
                    ws.cell(row=row_idx, column=col_idx).alignment = Alignment(vertical="top")
