"""Web skill: open sites, search, weather, page fetching."""

import json
import urllib.parse
import urllib.request
import webbrowser

import skills

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _open(url: str) -> str:
    webbrowser.open(url)
    return f"Opened {url}"


def _search(query: str) -> str:
    webbrowser.open(f"https://duckduckgo.com/?q={urllib.parse.quote(query)}")
    return f"Searched the web for: {query}"


def _weather(city: str = "") -> str:
    url = f"https://wttr.in/{urllib.parse.quote(city)}?format=j1"
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read())
    cur = data["current_condition"][0]
    return (f"{city or 'local'}: {cur['temp_C']}°C (feels {cur['FeelsLikeC']}°C), "
            f"{cur['weatherDesc'][0]['value']}, humidity {cur['humidity']}%")


def _fetch(url: str, max_chars: int = 3000) -> str:
    import re
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        html = r.read().decode("utf-8", errors="ignore")
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    clean = " ".join(text.split())[:max_chars]
    import guard
    filtered, suspicious = guard.filter_untrusted(clean)
    return ("⚠ possible prompt-injection filtered\n" if suspicious else "") + filtered


skills.register("web_open", "Open a URL in the default browser.",
                {"url": {"type": "string", "required": True}}, _open, risk="low")
skills.register("web_search", "Search the web and show results in the browser.",
                {"query": {"type": "string", "required": True}}, _search, risk="low")
skills.register("web_weather", "Current weather for a city (empty = local).",
                {"city": {"type": "string", "required": False}}, _weather, risk="read")
skills.register("web_fetch", "Fetch a web page and return its visible text.",
                {"url": {"type": "string", "required": True},
                 "max_chars": {"type": "integer", "required": False}}, _fetch, risk="read")
