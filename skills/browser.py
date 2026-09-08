"""Playwright browser controller: deterministic DOM automation instead of
screen coordinates. Runs a persistent, authenticated browser profile
(YouTube logins etc. survive restarts). All tools degrade to an error string
if Playwright/Chromium isn't installed (`pip install playwright && playwright install chromium`)."""

import skills

_pw = None          # playwright instance
_ctx = None         # persistent context
_page = None
_error = None
_lock = __import__("threading").Lock()


def _ensure():
    global _pw, _ctx, _page, _error
    if _error:
        raise RuntimeError(_error)
    if _page is not None:
        return _page
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        _error = ("playwright not installed. Run: pip install playwright "
                  "&& playwright install chromium")
        raise RuntimeError(_error)
    try:
        _pw = sync_playwright().start()
        profile = __import__("os").path.join(
            __import__("config").DATA_DIR, "browser-profile")
        _ctx = _pw.chromium.launch_persistent_context(
            profile, headless=__import__("os").getenv("BROWSER_HEADLESS", "0") != "1")
        _page = _ctx.pages[0] if _ctx.pages else _ctx.new_page()
        return _page
    except Exception as e:
        _error = f"Browser launch failed: {e}"
        raise RuntimeError(_error)


def _open_url(url: str) -> str:
    with _lock:
        p = _ensure()
        p.goto(url, wait_until="domcontentloaded", timeout=30000)
        return f"Opened {url} — title: {p.title()}"


def _click(text: str) -> str:
    with _lock:
        p = _ensure()
        try:
            el = p.get_by_text(text, exact=False).first
            el.click(timeout=8000)
            return f"Clicked element containing '{text}'."
        except Exception as e:
            return f"Click failed for '{text}': {type(e).__name__}"


def _click_selector(selector: str) -> str:
    with _lock:
        p = _ensure()
        try:
            p.locator(selector).first.click(timeout=8000)
            return f"Clicked selector {selector}."
        except Exception as e:
            return f"Click failed for {selector}: {type(e).__name__}"


def _fill(selector: str, value: str) -> str:
    with _lock:
        p = _ensure()
        try:
            f = p.locator(selector).first
            f.fill(value, timeout=8000)
            return f"Filled {selector}."
        except Exception as e:
            return f"Fill failed for {selector}: {type(e).__name__}"


def _scrape(max_chars: int = 4000) -> str:
    with _lock:
        p = _ensure()
        return (p.title() + "\n") + p.inner_text("body")[:max_chars]


def _screenshot() -> str:
    with _lock:
        p = _ensure()
        out = __import__("os").path.join(__import__("config").DATA_DIR, "browser.png")
        p.screenshot(path=out)
        return out


skills.register("browser_open", "Open a URL in the agent's own Chromium session "
                "(DOM automation, persistent login).",
                {"url": {"type": "string", "required": True}}, _open_url, risk="low")
skills.register("browser_click_text", "Click the first element containing this visible text "
                "in the agent's browser.",
                {"text": {"type": "string", "required": True}}, _click, risk="medium")
skills.register("browser_click_selector", "Click a CSS selector in the agent's browser.",
                {"selector": {"type": "string", "required": True}}, _click_selector, risk="medium")
skills.register("browser_fill", "Fill an input field (CSS selector) with text.",
                {"selector": {"type": "string", "required": True},
                 "value": {"type": "string", "required": True}}, _fill, risk="medium")
skills.register("browser_scrape", "Return the visible text of the current browser page.",
                {"max_chars": {"type": "integer", "required": False}}, _scrape, risk="read")
skills.register("browser_screenshot", "Screenshot the agent's browser; returns PNG path.",
                {}, _screenshot, risk="read")
