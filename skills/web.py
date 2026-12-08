"""Web skill: open sites, search, weather, page fetching."""

import json
import urllib.parse
import urllib.request
import webbrowser

import skills

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _validate_http_url(url: str, block_private: bool = False) -> str:
    raw = (url or "").strip()
    if raw and "://" not in raw:
        head = raw.split("/", 1)[0]
        if ":" not in head and ("." in head or head.lower() == "localhost"):
            raw = f"https://{raw}"
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Only valid http:// or https:// URLs are allowed.")
    if block_private:
        import ipaddress
        import socket
        host = parsed.hostname or ""
        if host.lower() in ("localhost", "ip6-localhost"):
            raise ValueError("Refused private/loopback URL.")
        try:
            for info in socket.getaddrinfo(host, None):
                ip = ipaddress.ip_address(info[4][0].split("%")[0])
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                    raise ValueError(f"Refused non-public IP address ({ip}).")
        except socket.gaierror:
            pass
    return raw


def _open(url: str) -> str:
    clean_url = _validate_http_url(url, block_private=False)
    webbrowser.open(clean_url)
    return f"Opened {clean_url}"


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
    clean_url = _validate_http_url(url, block_private=True)
    req = urllib.request.Request(clean_url, headers=UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        html = r.read().decode("utf-8", errors="ignore")
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    clean = " ".join(text.split())[:max_chars]
    import guard
    filtered, suspicious = guard.filter_untrusted(guard.redact(clean))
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
