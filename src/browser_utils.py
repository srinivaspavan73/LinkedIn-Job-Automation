"""Shared Playwright persistent-browser helpers and safety/challenge detection."""

from __future__ import annotations

import logging
import random
import time
from contextlib import contextmanager
from typing import Iterator

from playwright.sync_api import BrowserContext, Page, sync_playwright

from src.config import Settings

_AUTHWALL_URL_MARKERS = (
    "/login",
    "/uas/login",
    "/authwall",
    "/checkpoint",
    "/challenge",
)

_CHALLENGE_TEXT_MARKERS = (
    "let's do a quick security check",
    "security verification",
    "verify you're a human",
    "verify you are a human",
    "unusual activity",
    "you've reached the monthly limit",
    "commercial use limit",
    "too many requests",
    "temporarily restricted",
    "welcome to your professional community",
    "sign in to view",
)


class SecurityChallengeError(RuntimeError):
    """Raised when LinkedIn presents a CAPTCHA, checkpoint, authwall, or rate-limit warning."""


@contextmanager
def launch_persistent_browser(settings: Settings, logger: logging.Logger) -> Iterator[tuple[BrowserContext, Page]]:
    """Launch a headed persistent Chromium/Edge/Chrome context reusing session cookies."""
    settings.browser_profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        launch_kwargs: dict = {
            "user_data_dir": str(settings.browser_profile_dir),
            "headless": False,
            "viewport": {"width": 1366, "height": 900},
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        }
        if settings.browser_channel:
            launch_kwargs["channel"] = settings.browser_channel

        logger.info(
            "Launching persistent browser (profile: %s, channel: %s)...",
            settings.browser_profile_dir,
            settings.browser_channel or "chromium",
        )
        context = p.chromium.launch_persistent_context(**launch_kwargs)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(45000)
            yield context, page
        finally:
            context.close()


def detect_security_challenge(page: Page) -> str | None:
    """Return a human-readable reason if LinkedIn shows a CAPTCHA, authwall, or rate limit."""
    current_url = (page.url or "").lower()
    for marker in _AUTHWALL_URL_MARKERS:
        if marker in current_url:
            return f"Redirected to security/auth URL: {page.url}"

    try:
        body_text = (page.locator("body").inner_text(timeout=3000) or "").lower()
    except Exception:
        body_text = ""

    for phrase in _CHALLENGE_TEXT_MARKERS:
        if phrase in body_text:
            return f"Detected LinkedIn warning/challenge ('{phrase}')"

    try:
        if page.locator("iframe[src*='captcha'], iframe[src*='arkose'], #captcha-internal").count() > 0:
            return "Detected CAPTCHA verification iframe on page"
    except Exception:
        pass

    return None


def ensure_logged_in(page: Page, target_url: str, logger: logging.Logger, timeout_seconds: int = 300) -> None:
    """Ensure the user has an active LinkedIn session; pause for manual login if needed.

    Never automates username/password entry. Simply waits for the user to sign in manually
    in the headed browser window so session cookies persist in BROWSER_PROFILE_DIR.
    """
    logger.info("Navigating to %s ...", target_url)
    page.goto(target_url, wait_until="domcontentloaded")
    time.sleep(2.5)

    reason = detect_security_challenge(page)
    if not reason:
        return

    logger.warning("Manual LinkedIn login or check required (%s).", reason)
    print("\n" + "=" * 72, flush=True)
    print("ACTION REQUIRED: Please log in manually in the opened browser window.", flush=True)
    print("Your session cookies will persist automatically in your browser_profile folder.", flush=True)
    print(f"Waiting up to {timeout_seconds} seconds for you to reach LinkedIn...", flush=True)
    print("=" * 72 + "\n", flush=True)

    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        time.sleep(2.5)
        current_url = (page.url or "").lower()
        if "linkedin.com" in current_url and not any(m in current_url for m in _AUTHWALL_URL_MARKERS):
            # Confirm we don't still see a challenge banner
            if not detect_security_challenge(page):
                logger.info("Manual login detected! Navigating back to %s ...", target_url)
                page.goto(target_url, wait_until="domcontentloaded")
                time.sleep(2.5)
                return

    raise SecurityChallengeError("Timed out waiting for manual LinkedIn login/verification.")


def smooth_scroll_step(page: Page, total_delta: int = 700, steps: int = 4) -> None:
    """Scroll down in small human-like increments across window or inner LinkedIn containers."""
    try:
        page.mouse.move(680, 450)
    except Exception:
        pass

    per_step = max(80, total_delta // max(1, steps))
    for _ in range(steps):
        delta = per_step + random.randint(-40, 60)
        try:
            page.evaluate(
                """(dy) => {
                    const candidates = [
                        document.getElementById('workspace'),
                        document.querySelector('main'),
                        ...Array.from(document.querySelectorAll('*')).filter(el => {
                            const st = getComputedStyle(el);
                            return (st.overflowY === 'auto' || st.overflowY === 'scroll') && el.scrollHeight > el.clientHeight + 50;
                        })
                    ].filter(Boolean);

                    let scrolled = false;
                    for (const el of candidates) {
                        if (el.scrollHeight > el.clientHeight + 50) {
                            const before = el.scrollTop;
                            el.scrollBy({ top: dy, behavior: 'smooth' });
                            if (el.scrollTop !== before || el.scrollTop + el.clientHeight < el.scrollHeight) {
                                scrolled = true;
                                break;
                            }
                        }
                    }
                    if (!scrolled) {
                        window.scrollBy({ top: dy, behavior: 'smooth' });
                    }
                }""",
                delta,
            )
            page.mouse.wheel(0, delta)
        except Exception:
            page.mouse.wheel(0, delta)
        time.sleep(random.uniform(0.18, 0.45))
