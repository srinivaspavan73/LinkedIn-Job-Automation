"""Unit tests for src/database.py."""

from pathlib import Path

from openpyxl import load_workbook

from src.database import CONNECTIONS_HEADERS, EMAIL_DRAFTS_HEADERS, PipelineDatabase


def test_deduplication_and_continuous_excel_sync(tmp_path: Path) -> None:
    db_path = tmp_path / "pipeline_state.db"
    excel_path = tmp_path / "linkedin_connections_enriched.xlsx"

    with PipelineDatabase(db_path, excel_path) as db:
        inserted_1 = db.upsert_harvested_connection(
            "https://www.linkedin.com/in/Priya-Sharma/?lipi=123",
            "Priya Sharma",
            "AI Engineer at Contoso",
        )
        inserted_2 = db.upsert_harvested_connection(
            "https://linkedin.com/in/priya-sharma/",
            "Priya Sharma",
            "AI Engineer at Contoso",
        )
        assert inserted_1 is True
        assert inserted_2 is False
        assert len(db.get_pending_connections()) == 1

        db.save_enrichment_result(
            "https://www.linkedin.com/in/priya-sharma",
            {
                "full_name": "Priya Sharma",
                "headline": "AI Engineer at Contoso",
                "current_company": "Contoso",
                "current_designation": "AI Engineer",
                "current_company_tenure_years": 2.4,
                "previous_companies_roles": "SWE @ Fabrikam (Jan 2020 - Jul 2024, 4.5 yrs)",
                "total_experience_years": 6.9,
                "location": "Hyderabad, India",
                "email": "priya@example.com",
                "phone": "+91 9876543210",
                "top_skills": "Python, LangGraph, RAG",
                "role_category": "IC / Engineer",
                "scrape_status": "Completed",
                "last_scraped_date": "2026-12-12",
            },
        )
        assert db.get_daily_enriched_count() == 1
        assert len(db.get_pending_connections()) == 0

        db.save_email_draft(
            profile_url="https://www.linkedin.com/in/priya-sharma",
            full_name="Priya Sharma",
            email="priya@example.com",
            company="Contoso",
            role_category="IC / Engineer",
            matched_target_role="AI Agent Developer",
            match_score=82,
            subject="Hello Priya",
            body="Test body",
        )

    assert excel_path.exists()
    wb = load_workbook(excel_path)
    assert wb.sheetnames == ["Connections", "Email Drafts"]

    ws_conn = wb["Connections"]
    headers = tuple(ws_conn.cell(1, i).value for i in range(1, len(CONNECTIONS_HEADERS) + 1))
    assert headers == CONNECTIONS_HEADERS
    assert ws_conn.cell(2, 1).value == "https://www.linkedin.com/in/priya-sharma"
    assert ws_conn.cell(2, 10).value == "priya@example.com"
    assert ws_conn.cell(2, 16).value == 82
    assert ws_conn.cell(2, 18).value == "Drafted"

    ws_drafts = wb["Email Drafts"]
    draft_headers = tuple(ws_drafts.cell(1, i).value for i in range(1, len(EMAIL_DRAFTS_HEADERS) + 1))
    assert draft_headers == EMAIL_DRAFTS_HEADERS
    assert ws_drafts.cell(2, 8).value == "Hello Priya"
    wb.close()
