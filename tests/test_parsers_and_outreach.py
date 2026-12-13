"""Unit tests for Stage 1/2 HTML parsers and Stage 3 matching & outreach rendering."""

import json
from datetime import date
from pathlib import Path

from src.enrich_profiles import parse_profile_html
from src.harvest_connections import parse_connection_cards
from src.outreach_agent import compute_match_score, render_email_template


def test_parse_connection_cards() -> None:
    html = """
    <main>
      <ul>
        <li class="mn-connection-card">
          <a href="/in/rahul-verma/?miniProfileUrn=123">
            <span class="mn-connection-card__name">Rahul Verma</span>
          </a>
          <span class="mn-connection-card__occupation">Engineering Manager at Microsoft</span>
        </li>
        <li class="mn-connection-card">
          <a href="https://www.linkedin.com/in/ananya-rao/">
            <span class="mn-connection-card__name">Ananya Rao</span>
          </a>
          <span class="mn-connection-card__occupation">Technical Recruiter | AI &amp; Cloud</span>
        </li>
      </ul>
    </main>
    """
    cards = parse_connection_cards(html)
    assert len(cards) == 2
    assert cards[0] == {
        "profile_url": "https://www.linkedin.com/in/rahul-verma",
        "full_name": "Rahul Verma",
        "headline": "Engineering Manager at Microsoft",
    }
    assert cards[1]["profile_url"] == "https://www.linkedin.com/in/ananya-rao"


def test_parse_connection_cards_react_layout() -> None:
    html = """
    <main id="workspace">
      <div data-testid="lazy-column">
        <div componentkey="ConnectionCard_0-puneeth-sai-kavuri-659957360">
          <a componentkey="ConnectionCardProfileImage_0-puneeth-sai-kavuri-659957360"
             href="https://www.linkedin.com/in/puneeth-sai-kavuri-659957360/">
            <figure><img alt="Puneeth's profile picture" /></figure>
          </a>
          <div>
            <a href="https://www.linkedin.com/in/puneeth-sai-kavuri-659957360/">
              <div>
                <p>Puneeth sai Kavuri</p>
                <div><p><span>Aspiring Data Scientist | Python | ML</span></p></div>
              </div>
            </a>
            <p>Connected on December 10, 2026</p>
          </div>
          <a href="https://www.linkedin.com/messaging/compose/"><span>Message</span></a>
        </div>
      </div>
    </main>
    """
    cards = parse_connection_cards(html)
    assert cards == [
        {
            "profile_url": "https://www.linkedin.com/in/puneeth-sai-kavuri-659957360",
            "full_name": "Puneeth sai Kavuri",
            "headline": "Aspiring Data Scientist | Python | ML",
        }
    ]


def test_parse_profile_html_with_grouped_and_single_roles() -> None:
    profile_html = """
    <main>
      <div class="pv-text-details__left-panel">
        <h1 class="text-heading-xlarge">Arjun Mehta</h1>
        <div class="text-body-medium break-words">Senior AI Agent Developer | LangGraph &amp; Copilot Studio</div>
        <span class="text-body-small inline t-black--light break-words">Bengaluru, Karnataka, India</span>
      </div>

      <section>
        <div id="experience"></div>
        <ul class="pvs-list">
          <li class="artdeco-list__item">
            <span aria-hidden="true">Contoso AI</span>
            <div class="pvs-entity__sub-components">
              <ul>
                <li>
                  <span aria-hidden="true">Senior AI Engineer</span>
                  <span aria-hidden="true">Jan 2024 - Present · 2 yrs 11 mos</span>
                </li>
                <li>
                  <span aria-hidden="true">AI Engineer</span>
                  <span aria-hidden="true">Jan 2022 - Dec 2023 · 2 yrs</span>
                </li>
              </ul>
            </div>
          </li>
          <li class="artdeco-list__item">
            <span aria-hidden="true">Full Stack Developer</span>
            <span aria-hidden="true">Fabrikam · Full-time</span>
            <span aria-hidden="true">Jun 2019 - Dec 2021 · 2 yrs 7 mos</span>
          </li>
        </ul>
      </section>

      <section>
        <div id="skills"></div>
        <ul>
          <li><span aria-hidden="true">Python</span></li>
          <li><span aria-hidden="true">LangGraph</span></li>
          <li><span aria-hidden="true">React</span></li>
        </ul>
      </section>
    </main>
    """
    contact_html = """
    <div>
      <section class="ci-email">
        <a href="mailto:arjun.mehta@example.com">arjun.mehta@example.com</a>
      </section>
      <section class="ci-phone">
        <span>+91 98765 43210</span>
      </section>
    </div>
    """

    parsed = parse_profile_html(profile_html, contact_html, today=date(2026, 12, 12))
    assert parsed["full_name"] == "Arjun Mehta"
    assert parsed["current_company"] == "Contoso AI"
    assert parsed["current_designation"] == "Senior AI Engineer"
    assert parsed["current_company_tenure_years"] == 2.9
    assert parsed["total_experience_years"] == 7.5
    assert "AI Engineer @ Contoso AI" in parsed["previous_companies_roles"]
    assert "Full Stack Developer @ Fabrikam" in parsed["previous_companies_roles"]
    assert parsed["location"] == "Bengaluru, Karnataka, India"
    assert parsed["email"] == "arjun.mehta@example.com"
    assert parsed["phone"] == "+91 98765 43210"
    assert "Python" in parsed["top_skills"]
    assert "LangGraph" in parsed["top_skills"]
    assert parsed["role_category"] == "IT Employee"


def test_match_score_and_template_rendering() -> None:
    cfg = json.loads((Path(__file__).resolve().parent.parent / "input" / "target_config.json").read_text(encoding="utf-8"))
    contact = {
        "full_name": "Arjun Mehta",
        "headline": "Senior AI Agent Developer | LangGraph & Python",
        "current_company": "Contoso AI",
        "current_designation": "Senior AI Agent Developer",
        "top_skills": "Python, LangGraph, RAG, AI Agents",
        "location": "Hyderabad, India",
        "role_category": "IT Employee",
    }
    score, role, shared = compute_match_score(contact, cfg)
    assert score >= 50
    assert role == "AI Agent Developer"
    assert "Python" in shared

    subject, body = render_email_template(contact, role, shared, cfg)
    assert "Contoso AI" in subject
    assert "Hi Arjun," in body
    assert "AI Agent Developer" in body


def test_parse_profile_html_sdui_layout() -> None:
    profile_html = """
    <main id="workspace">
      <section>
        <div>
          <a componentkey="ProfileVerificationTriggerRef-harshpatel0204" href="https://www.linkedin.com/in/harshpatel0204/">
            <h2>Harsh Patel</h2>
          </a>
          <p>He/Him</p>
          <p>· 1st</p>
        </div>
        <p>AI/ML Engineer at Logicwind | Agentic AI &amp; LLM</p>
        <p><a href="#">ZINQ + 1 more</a> · University</p>
        <div>
          <p>Surat, Gujarat, India</p>
          <p>·</p>
          <p><a href="https://www.linkedin.com/in/harshpatel0204/overlay/contact-info/">Contact info</a></p>
        </div>
      </section>

      <div id="com.linkedin.sdui.profile.card.ref123ExperienceTopLevelSection">
        <section>
          <h2>Experience</h2>
          <div data-testid="profile_ExperienceTopLevelSection_harshpatel0204">
            <div componentkey="entity-collection-item-1">
              <p>Product Development Engineer</p>
              <p>ZINQ · Full-time</p>
              <p>Jul 2026 - Present · 6 mos</p>
              <p>Surat, Gujarat, India · On-site</p>
            </div>
            <div componentkey="entity-collection-item-2">
              <p>LOGICWIND</p>
              <p>Full-time · 2 yrs 11 mos</p>
              <p>AI/ML Engineer</p>
              <p>Aug 2024 - Present · 2 yrs 5 mos</p>
              <p>AI/ML Intern</p>
              <p>Feb 2024 - Aug 2024 · 7 mos</p>
            </div>
          </div>
        </section>
      </div>

      <div id="com.linkedin.sdui.profile.card.ref123Skills">
        <section>
          <h2>Skills (19)</h2>
          <div data-testid="profile_Skills_harshpatel0204">
            <div componentkey="entity-collection-item-s1">
              <div id="com.linkedin.sdui.profile.skill(123, 8)">
                <p><span>Multi-agent Systems</span></p>
              </div>
            </div>
            <div componentkey="entity-collection-item-s2">
              <div id="com.linkedin.sdui.profile.skill(123, 9)">
                <p><span>LangChain</span></p>
              </div>
            </div>
          </div>
        </section>
      </div>
    </main>
    """
    parsed = parse_profile_html(profile_html, "", today=date(2026, 12, 12))
    assert parsed["full_name"] == "Harsh Patel"
    assert parsed["headline"] == "AI/ML Engineer at Logicwind | Agentic AI & LLM"
    assert parsed["location"] == "Surat, Gujarat, India"
    assert parsed["current_company"] == "ZINQ"
    assert parsed["current_designation"] == "Product Development Engineer"
    assert parsed["current_company_tenure_years"] == 0.4
    assert parsed["total_experience_years"] == 2.9
    assert "AI/ML Engineer @ LOGICWIND" in parsed["previous_companies_roles"]
    assert "AI/ML Intern @ LOGICWIND" in parsed["previous_companies_roles"]
    assert "Multi-agent Systems" in parsed["top_skills"]
    assert "LangChain" in parsed["top_skills"]
    assert parsed["role_category"] == "IT Employee"


def test_student_profile_with_education_no_experience() -> None:
    profile_html = """
    <main id="workspace">
      <section>
        <h2>Puneeth sai Kavuri</h2>
        <p>Aspiring Data Scientist | Python | ML</p>
        <div>
          <p>Guntur, Andhra Pradesh, India</p>
          <p><a href="https://www.linkedin.com/in/puneeth/overlay/contact-info/">Contact info</a></p>
        </div>
      </section>
      <div id="profileCardsBelowActivityPart1WithoutExppuneeth">
        <section>
          <h2>Education</h2>
          <div componentkey="entity-collection-item-edu1">
            <p>Kallam Haranadhareddy Institute of Technology</p>
            <p>Bachelor of Technology - BTech, Computer Science</p>
            <p>Jan 2023 - May 2027</p>
          </div>
        </section>
      </div>
    </main>
    """
    parsed = parse_profile_html(profile_html, "", today=date(2026, 12, 13))
    assert parsed["current_company"] == ""
    assert parsed["current_designation"] == ""
    assert parsed["current_company_tenure_years"] is None
    assert parsed["total_experience_years"] is None
    assert parsed["previous_companies_roles"] == ""
    assert parsed["role_category"] == "Student"


def test_sdui_standalone_fulltime_and_grouped_roles() -> None:
    profile_html = """
    <main id="workspace">
      <section>
        <h2>Ravali Ravipati</h2>
        <p>Data Engineer</p>
      </section>
      <section>
        <h2>Experience</h2>
        <div data-testid="profile_ExperienceTopLevelSection_ravali">
          <div componentkey="entity-collection-item-1">
            <p>Cognizant</p>
            <p>7 mos</p>
            <p>Programmer Analyst</p>
            <p>Full-time</p>
            <p>Jun 2026 - Present · 7 mos</p>
          </div>
          <div componentkey="entity-collection-item-2">
            <p>Tech Mahindra</p>
            <p>1 yr 6 mos</p>
            <p>Senior Software Engineer</p>
            <p>Full-time</p>
            <p>Feb 2025 - Jul 2026 · 1 yr 6 mos</p>
            <p>Python (Programming Language)</p>
            <p>Data Engineer</p>
            <p>Feb 2025 - Jul 2026 · 1 yr 6 mos</p>
          </div>
        </div>
      </section>
    </main>
    """
    parsed = parse_profile_html(profile_html, "", today=date(2026, 12, 13))
    assert parsed["current_company"] == "Cognizant"
    assert parsed["current_designation"] == "Programmer Analyst"
    assert "Full-time" not in parsed["current_designation"]
    assert "Senior Software Engineer @ Tech Mahindra" in parsed["previous_companies_roles"]
    assert "Data Engineer @ Tech Mahindra" in parsed["previous_companies_roles"]
    assert "Full-time @" not in parsed["previous_companies_roles"]
    assert parsed["role_category"] == "IT Employee"

