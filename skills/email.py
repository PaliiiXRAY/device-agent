"""Hybrid Email skill: Gmail (IMAP/SMTP TLS + Playwright) & Outlook (Desktop UIA + Playwright + optional Graph)."""

from email import message_from_bytes
from email.header import decode_header
from email.message import EmailMessage
from email.utils import parseaddr
import html as std_html
import imaplib
import json
import os
import platform
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

import cancellation
import guard
import skills
import vault
from skills import browser, contacts

_VAULT_KEY = "email_accounts"
_OUTLOOK_PROCESS_NAMES = ("outlook.exe", "olk.exe")
_DESKTOP_UI_WAIT_S = 0.4

_PROVIDER_DEFAULTS: dict[str, dict[str, object]] = {
    "gmail": {
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 587,
    },
    "outlook": {
        "imap_host": "outlook.office365.com",
        "imap_port": 993,
        "smtp_host": "smtp.office365.com",
        "smtp_port": 587,
    },
    "imap": {
        "imap_host": "",
        "imap_port": 993,
        "smtp_host": "",
        "smtp_port": 587,
    },
}

_PW_SELECTORS: dict[str, dict[str, str]] = {
    "gmail": {
        "inbox_url": "https://mail.google.com/mail/u/0/#inbox",
        "search_url": "https://mail.google.com/mail/u/0/#search/{query}",
        "row": "tr.zA",
        "unread_row": "tr.zA.zE",
        "body": "div.a3s, div[role='main']",
        "compose": "div[gh='cm'], div[role='button'][aria-label*='Compose']",
        "to": "input[aria-label*='To'], input[peoplekit-id], textarea[name='to']",
        "subject": "input[name='subjectbox']",
        "msg_body": "div[aria-label='Message Body'], div[role='textbox']",
        "send": "div[role='button'][aria-label*='Send']",
    },
    "outlook": {
        "inbox_url": "https://outlook.live.com/mail/0/",
        "office_url": "https://outlook.office.com/mail/",
        "row": "div[role='option'], div[role='listitem']",
        "unread_row": "div[role='option'][aria-label*='Unread'], div[role='listitem']",
        "body": "div[role='document'], div[aria-label*='Message body'], div[role='main']",
        "compose": "button[aria-label*='New mail'], button[aria-label*='New message']",
        "to": "div[aria-label='To'] input, input[aria-label='To'], div[aria-label='To']",
        "subject": "input[aria-label='Add a subject'], input[placeholder*='subject']",
        "msg_body": "div[aria-label='Message body'], div[role='textbox']",
        "send": "button[aria-label='Send']",
    },
}


class DesktopUIAError(RuntimeError):
    """Raised when Outlook Desktop window or UIA selectors are unavailable or degraded."""


def _check_cancelled() -> None:
    tok = cancellation.current_token()
    if tok is not None:
        tok.throw_if_cancelled()


def _wait_or_cancel(seconds: float) -> None:
    """Sleep up to `seconds`, waking immediately if the active CancellationToken cancels."""
    if seconds <= 0:
        _check_cancelled()
        return
    tok = cancellation.current_token()
    if tok is not None:
        if tok.wait(seconds):
            tok.throw_if_cancelled()
        tok.throw_if_cancelled()
    else:
        time.sleep(seconds)


def _sanitize_untrusted(text: str | None) -> tuple[str, bool]:
    raw = "" if text is None else str(text)
    return guard.filter_untrusted(guard.redact(raw))


def _collect_vault_secrets(accounts: dict[str, dict] | None = None) -> list[str]:
    if accounts is None:
        accounts, _ = _load_accounts_store()
    secrets: list[str] = []
    for prof in accounts.values():
        if not isinstance(prof, dict):
            continue
        for k in ("password", "access_token", "refresh_token"):
            val = str(prof.get(k) or "").strip()
            if val and val not in secrets:
                secrets.append(val)
    env_tok = os.getenv("OUTLOOK_ACCESS_TOKEN", "").strip()
    if env_tok and env_tok not in secrets:
        secrets.append(env_tok)
    return secrets


def _safe_error(msg_or_exc: Exception | str, secrets: list[str] | None = None) -> str:
    txt = str(msg_or_exc)
    for secret in secrets if secrets is not None else _collect_vault_secrets():
        if secret and secret in txt:
            txt = txt.replace(secret, "[REDACTED_SECRET]")
    return guard.redact(txt)


def _format_email_list(items: list[dict], empty_msg: str) -> str:
    if not items:
        return empty_msg
    suspicious = False
    lines: list[str] = []
    for idx, raw_item in enumerate(items, 1):
        item = raw_item if isinstance(raw_item, dict) else {"subject": str(raw_item)}
        msg_id, s_id = _sanitize_untrusted(item.get("id") or str(idx))
        sender, s_from = _sanitize_untrusted(item.get("from") or "(unknown sender)")
        subject, s_sub = _sanitize_untrusted(item.get("subject") or "(no subject)")
        snippet, s_snip = _sanitize_untrusted(item.get("snippet") or item.get("body") or "")
        date_str, s_date = _sanitize_untrusted(item.get("date") or "")
        suspicious = suspicious or s_id or s_from or s_sub or s_snip or s_date
        line = f"[{msg_id}] From: {sender} | Subject: {subject}"
        if date_str:
            line += f" | Date: {date_str}"
        if snippet:
            line += f"\n    {' '.join(snippet.split())[:220]}"
        lines.append(line)
    combined, s_all = _sanitize_untrusted("\n".join(lines))
    suspicious = suspicious or s_all
    return ("⚠ possible prompt-injection filtered\n" if suspicious else "") + combined


def _format_email_detail(msg: dict | str) -> str:
    if isinstance(msg, str):
        clean, sus = _sanitize_untrusted(msg)
        return ("⚠ possible prompt-injection filtered\n" if sus else "") + clean
    msg_id, s_id = _sanitize_untrusted(msg.get("id") or "")
    sender, s_from = _sanitize_untrusted(msg.get("from") or "(unknown)")
    to_val, s_to = _sanitize_untrusted(msg.get("to") or "")
    date_val, s_date = _sanitize_untrusted(msg.get("date") or "")
    subject, s_sub = _sanitize_untrusted(msg.get("subject") or "(no subject)")
    body, s_body = _sanitize_untrusted(msg.get("body") or "")
    sus = s_id or s_from or s_to or s_date or s_sub or s_body
    parts = []
    if msg_id:
        parts.append(f"ID: {msg_id}")
    parts.append(f"From: {sender}")
    if to_val:
        parts.append(f"To: {to_val}")
    if date_val:
        parts.append(f"Date: {date_val}")
    parts.append(f"Subject: {subject}")
    parts.append(f"\n{body}")
    combined, s_all = _sanitize_untrusted("\n".join(parts))
    sus = sus or s_all
    return ("⚠ possible prompt-injection filtered\n" if sus else "") + combined


# ---------- Vault Multi-Account Store ----------

def _load_accounts_store() -> tuple[dict[str, dict], str]:
    raw = vault.get(_VAULT_KEY)
    if not raw:
        return {}, ""
    try:
        data = json.loads(raw)
    except Exception:
        return {}, ""
    if not isinstance(data, dict):
        return {}, ""
    if isinstance(data.get("accounts"), dict):
        accounts = {str(k): dict(v) for k, v in data["accounts"].items() if isinstance(v, dict)}
        default_key = str(data.get("default") or "")
        return accounts, default_key
    accounts = {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}
    default_key = next(iter(accounts), "")
    return accounts, default_key


def _save_accounts_store(accounts: dict[str, dict], default_key: str) -> None:
    payload = {"default": default_key, "accounts": accounts}
    vault.set(_VAULT_KEY, json.dumps(payload))


def _infer_provider(email_addr: str, explicit_provider: str = "", imap_host: str = "",
                    client_id: str = "", access_token: str = "") -> str:
    prov = (explicit_provider or "").strip().lower()
    if prov in ("gmail", "google"):
        return "gmail"
    if prov in ("outlook", "microsoft", "office365", "o365", "hotmail", "live"):
        return "outlook"
    if prov == "imap":
        return "imap"
    domain = email_addr.split("@", 1)[1].strip().lower() if "@" in email_addr else ""
    if domain in ("gmail.com", "googlemail.com"):
        return "gmail"
    if domain in ("outlook.com", "hotmail.com", "live.com", "msn.com", "office365.com"):
        return "outlook"
    if client_id or access_token:
        return "outlook"
    if imap_host:
        return "imap"
    return "gmail"


def _format_accounts_summary(accounts: dict[str, dict], default_key: str) -> str:
    if not accounts:
        return (
            "No email accounts configured in vault yet. "
            "Call email_configure with email/password for Gmail IMAP/SMTP, "
            "or use account='outlook' / account='gmail' for Desktop/browser fallback."
        )
    lines = ["Configured email accounts:"]
    for key, prof in accounts.items():
        prov = prof.get("provider", "gmail")
        addr = prof.get("email") or "(no address)"
        tags = []
        if key == default_key:
            tags.append("default")
        if prof.get("password"):
            tags.append("password:set")
        if prof.get("access_token"):
            tags.append("token:set")
        if prof.get("client_id"):
            tags.append("client_id:set")
        tag_str = f" [{', '.join(tags)}]" if tags else ""
        lines.append(f"- {key} ({prov}): {addr}{tag_str}")
    return guard.redact("\n".join(lines))


def _configure(account: str = "", provider: str = "", email: str = "", password: str = "",
               imap_host: str = "", imap_port: int = 0, smtp_host: str = "",
               smtp_port: int = 0, client_id: str = "", access_token: str = "",
               default: bool = False) -> str:
    """Configure an email account profile encrypted in Fernet vault (never returns secrets)."""
    accounts, default_key = _load_accounts_store()
    has_updates = any([
        provider, email, password, imap_host, imap_port,
        smtp_host, smtp_port, client_id, access_token, default,
    ])
    if not has_updates and not (account or "").strip():
        return _format_accounts_summary(accounts, default_key)

    key = (account or email or provider or "default").strip()
    if not has_updates and key in accounts:
        return _format_accounts_summary({key: accounts[key]}, default_key)

    existing = dict(accounts.get(key) or {})
    clean_email = (email or existing.get("email") or "").strip()
    resolved_provider = _infer_provider(
        clean_email,
        explicit_provider=(provider or existing.get("provider") or ""),
        imap_host=(imap_host or existing.get("imap_host") or ""),
        client_id=(client_id or existing.get("client_id") or ""),
        access_token=(access_token or existing.get("access_token") or ""),
    )
    defaults = _PROVIDER_DEFAULTS.get(resolved_provider, _PROVIDER_DEFAULTS["imap"])

    updated = dict(existing)
    updated["provider"] = resolved_provider
    if clean_email:
        updated["email"] = clean_email
    if password:
        updated["password"] = password
    updated["imap_host"] = (imap_host or existing.get("imap_host") or defaults["imap_host"])
    updated["imap_port"] = int(imap_port or existing.get("imap_port") or defaults["imap_port"])
    updated["smtp_host"] = (smtp_host or existing.get("smtp_host") or defaults["smtp_host"])
    updated["smtp_port"] = int(smtp_port or existing.get("smtp_port") or defaults["smtp_port"])
    if client_id:
        updated["client_id"] = client_id.strip()
    if access_token:
        updated["access_token"] = access_token.strip()

    accounts[key] = updated
    if default or not default_key or default_key not in accounts:
        default_key = key
    _save_accounts_store(accounts, default_key)

    addr_note = f", email: {clean_email}" if clean_email else ""
    def_note = " [default]" if default_key == key else ""
    return guard.redact(
        f"Configured email account '{key}' (provider: {resolved_provider}{addr_note}){def_note}. "
        f"Credentials stored encrypted in vault."
    )


def _resolve_account(account: str = "") -> dict:
    accounts, default_key = _load_accounts_store()
    req = (account or "").strip()
    if req:
        if req in accounts:
            return {"account": req, **accounts[req]}
        req_low = req.lower()
        for k, prof in accounts.items():
            if k.lower() == req_low or str(prof.get("email") or "").lower() == req_low:
                return {"account": k, **prof}
        for k, prof in accounts.items():
            if str(prof.get("provider") or "").lower() == req_low:
                return {"account": k, **prof}
        if req_low in ("gmail", "outlook"):
            return {
                "account": req_low,
                "provider": req_low,
                "email": "",
                "client_id": os.getenv("OUTLOOK_CLIENT_ID", "").strip() if req_low == "outlook" else "",
                "access_token": os.getenv("OUTLOOK_ACCESS_TOKEN", "").strip() if req_low == "outlook" else "",
            }
        raise ValueError(f"Email account '{req}' is not configured.")

    if default_key and default_key in accounts:
        return {"account": default_key, **accounts[default_key]}
    if accounts:
        first = next(iter(accounts))
        return {"account": first, **accounts[first]}
    return {
        "account": "outlook",
        "provider": "outlook",
        "email": "",
        "client_id": os.getenv("OUTLOOK_CLIENT_ID", "").strip(),
        "access_token": os.getenv("OUTLOOK_ACCESS_TOKEN", "").strip(),
    }


# ---------- Recipient Resolution ----------

def _pick_best_contact(raw_query: str, hits: list[dict]) -> dict:
    q_low = raw_query.strip().lower()
    for hit in hits:
        name = str(hit.get("name") or "").strip().lower()
        aliases = [a.strip().lower() for a in str(hit.get("aliases") or "").split(",") if a.strip()]
        if q_low in (name, *aliases):
            return hit
    return hits[0]


def _is_valid_email_addr(addr: str) -> bool:
    return bool(re.fullmatch(r"[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+", (addr or "").strip()))


def _resolve_single_recipient(item: str) -> tuple[str, str]:
    raw = (item or "").strip()
    if not raw or "\r" in raw or "\n" in raw:
        raise ValueError("Invalid recipient address.")
    if "@" in raw:
        display, addr = parseaddr(raw)
        addr = addr.strip()
        if not _is_valid_email_addr(addr):
            raise ValueError(f"Invalid email address: '{raw}'.")
        return addr, (display or addr)

    hits = contacts._lookup_struct(raw)
    if not hits:
        raise ValueError(f"Could not resolve recipient '{raw}' in contacts.")
    hit = _pick_best_contact(raw, hits)
    addr = str(hit.get("email") or "").strip()
    if not addr or not _is_valid_email_addr(addr):
        cname = str(hit.get("name") or raw)
        raise ValueError(
            f"No email address saved for contact '{cname}'. "
            f"Add one via contacts_add_or_update or provide an email address."
        )
    return addr, str(hit.get("name") or addr)


def _resolve_recipients(to: str) -> tuple[list[str], str]:
    raw = (to or "").strip()
    if not raw or "\r" in raw or "\n" in raw:
        raise ValueError("Recipient address or contact name is required.")
    if "," in raw:
        if "@" not in raw:
            try:
                addr, _label = _resolve_single_recipient(raw)
                return [addr], addr
            except ValueError:
                pass
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        resolved = [_resolve_single_recipient(p) for p in parts]
        addrs = [a for a, _ in resolved]
        return addrs, ", ".join(addrs)
    addr, _label = _resolve_single_recipient(raw)
    return [addr], addr


# ---------- Gmail / Generic IMAP & SMTP ----------

def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(str(value)):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _strip_html(raw_html: str) -> str:
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw_html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(std_html.unescape(text).split())


def _extract_email_body(msg) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            ctype = (part.get_content_type() or "").lower()
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload is not None:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
        else:
            decoded = str(msg.get_payload() or "")
        if (msg.get_content_type() or "").lower() == "text/html":
            html_parts.append(decoded)
        else:
            plain_parts.append(decoded)
    if plain_parts:
        return "\n".join(p.strip() for p in plain_parts if p.strip())
    if html_parts:
        return _strip_html("\n".join(html_parts))
    return ""


def _parse_email_bytes(raw_bytes: bytes, msg_id: str) -> dict:
    msg = message_from_bytes(raw_bytes)
    body = _extract_email_body(msg)
    return {
        "id": msg_id,
        "from": _decode_mime_header(msg.get("From")),
        "to": _decode_mime_header(msg.get("To")),
        "subject": _decode_mime_header(msg.get("Subject")),
        "date": _decode_mime_header(msg.get("Date")),
        "snippet": " ".join(body.split())[:220],
        "body": body,
    }


def _xoauth2_string(email_addr: str, token: str) -> str:
    return f"user={email_addr}\x01auth=Bearer {token}\x01\x01"


def _has_imap_smtp_creds(profile: dict) -> bool:
    return bool(
        (profile.get("email") or "").strip()
        and ((profile.get("password") or "").strip() or (profile.get("access_token") or "").strip())
        and (profile.get("imap_host") or profile.get("smtp_host") or profile.get("provider") == "gmail")
    )


def _imap_connect(profile: dict):
    host = str(profile.get("imap_host") or "imap.gmail.com").strip()
    port = int(profile.get("imap_port") or 993)
    user = str(profile.get("email") or "").strip()
    pwd = str(profile.get("password") or "")
    token = str(profile.get("access_token") or "")
    if not user or (not pwd and not token):
        raise RuntimeError("IMAP credentials not configured in vault.")
    imap = imaplib.IMAP4_SSL(host, port)
    try:
        if pwd:
            imap.login(user, pwd)
        else:
            auth_bytes = _xoauth2_string(user, token).encode("utf-8")
            imap.authenticate("XOAUTH2", lambda _resp: auth_bytes)
        try:
            imap.select("INBOX", readonly=True)
        except TypeError:
            imap.select("INBOX")
        return imap
    except Exception:
        try:
            imap.logout()
        except Exception:
            pass
        raise


def _imap_fetch_ids(imap, msg_ids: list[bytes], limit: int) -> list[dict]:
    selected = list(reversed(msg_ids[-limit:]))
    items: list[dict] = []
    for mid in selected:
        _check_cancelled()
        mid_str = mid.decode("ascii", errors="replace") if isinstance(mid, bytes) else str(mid)
        status, data = imap.fetch(mid, "(RFC822)")
        if status != "OK" or not data:
            continue
        raw_bytes = None
        for part in data:
            if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                raw_bytes = bytes(part[1])
                break
        if raw_bytes is not None:
            items.append(_parse_email_bytes(raw_bytes, mid_str))
    return items


def _imap_list_unread(profile: dict, limit: int) -> list[dict]:
    imap = _imap_connect(profile)
    try:
        status, data = imap.search(None, "UNSEEN")
        if status != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()
        return _imap_fetch_ids(imap, ids, limit)
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def _imap_read(profile: dict, msg_id: str) -> dict:
    clean_id = (msg_id or "").strip()
    if not clean_id or not re.fullmatch(r"[A-Za-z0-9._:=@\-]+", clean_id):
        raise ValueError("Valid message ID is required.")
    imap = _imap_connect(profile)
    try:
        items = _imap_fetch_ids(imap, [clean_id.encode("ascii", errors="ignore")], 1)
        if not items:
            raise RuntimeError(f"Email message '{clean_id}' not found.")
        return items[0]
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def _imap_search(profile: dict, query: str, limit: int) -> list[dict]:
    clean_q = re.sub(r'[\r\n"]+', " ", (query or "").strip()).strip()
    if not clean_q:
        raise ValueError("Search query is required.")
    imap = _imap_connect(profile)
    try:
        low = clean_q.lower()
        if low.startswith("from:") and clean_q[5:].strip():
            criteria = ("FROM", f'"{clean_q[5:].strip()}"')
        elif low.startswith("subject:") and clean_q[8:].strip():
            criteria = ("SUBJECT", f'"{clean_q[8:].strip()}"')
        else:
            criteria = ("TEXT", f'"{clean_q}"')
        status, data = imap.search(None, *criteria)
        if status != "OK" or not data or not data[0]:
            return []
        return _imap_fetch_ids(imap, data[0].split(), limit)
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def _smtp_send(profile: dict, to_addrs: list[str], subject: str, body: str) -> str:
    host = str(profile.get("smtp_host") or "smtp.gmail.com").strip()
    port = int(profile.get("smtp_port") or 587)
    user = str(profile.get("email") or "").strip()
    pwd = str(profile.get("password") or "")
    token = str(profile.get("access_token") or "")
    if not user or (not pwd and not token):
        raise RuntimeError("SMTP credentials not configured in vault.")

    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = ", ".join(to_addrs)
    msg["Subject"] = subject
    msg.set_content(body)

    _check_cancelled()
    smtp = smtplib.SMTP_SSL(host, port) if port == 465 else smtplib.SMTP(host, port)
    try:
        if hasattr(smtp, "ehlo"):
            smtp.ehlo()
        if port != 465 and hasattr(smtp, "starttls"):
            try:
                smtp.starttls(context=ssl.create_default_context())
            except TypeError:
                smtp.starttls()
            if hasattr(smtp, "ehlo"):
                smtp.ehlo()
        if pwd:
            smtp.login(user, pwd)
        else:
            import base64
            auth_b64 = base64.b64encode(_xoauth2_string(user, token).encode("utf-8")).decode("ascii")
            code, resp = smtp.docmd("AUTH", f"XOAUTH2 {auth_b64}")
            if code != 235:
                raise smtplib.SMTPAuthenticationError(code, resp)
        _check_cancelled()
        smtp.send_message(msg)
    finally:
        try:
            smtp.quit()
        except Exception:
            pass
    return f"Sent email to {', '.join(to_addrs)} via SMTP ({host})."


# ---------- Outlook Desktop UIA (pywinauto + psutil) ----------

def _ctrl_text(ctrl) -> str:
    try:
        name = (getattr(ctrl.element_info, "name", "") or "").strip()
        if name:
            return name
    except Exception:
        pass
    try:
        return (ctrl.window_text() or "").strip()
    except Exception:
        return ""


def _ctrl_auto_id(ctrl) -> str:
    try:
        return (getattr(ctrl.element_info, "automation_id", "") or "").strip().lower()
    except Exception:
        return ""


def _ctrl_type(ctrl) -> str:
    try:
        return (getattr(ctrl.element_info, "control_type", "") or "").strip()
    except Exception:
        return ""


def _window_process_name(cand, psutil_mod) -> str:
    if psutil_mod is None:
        return ""
    try:
        pid = getattr(cand.element_info, "process_id", None)
        if not pid:
            return ""
        return (psutil_mod.Process(int(pid)).name() or "").strip().lower()
    except Exception:
        return ""


def _get_outlook_window():
    """Locate and return the pywinauto UIA window wrapper for Classic/New Outlook (outlook.exe / olk.exe)."""
    if platform.system() != "Windows":
        raise DesktopUIAError("Outlook Desktop UIA is only supported on Windows.")
    import warnings
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            from pywinauto import Application, Desktop
    except Exception as exc:
        raise DesktopUIAError(f"pywinauto unavailable: {exc}") from exc

    try:
        import psutil
    except Exception:
        psutil = None

    win = None
    if psutil is not None:
        try:
            procs = list(psutil.process_iter(["pid", "name"]))
        except Exception:
            procs = []
        for proc in procs:
            try:
                pname = (proc.info.get("name") or "").lower()
                if pname not in _OUTLOOK_PROCESS_NAMES:
                    continue
                app = Application(backend="uia").connect(process=proc.info["pid"])
                cand = app.top_window()
                if cand is not None:
                    win = cand
                    break
            except Exception:
                continue

    if win is None:
        desk = Desktop(backend="uia")
        for cand in desk.windows():
            pname = _window_process_name(cand, psutil)
            norm_title = " ".join(_ctrl_text(cand).lower().split())
            if pname in _OUTLOOK_PROCESS_NAMES:
                win = cand
                break
            if pname in ("applicationframehost.exe", "") and (
                norm_title == "outlook" or norm_title.endswith("- outlook")
            ):
                win = cand
                break

    if win is None:
        raise DesktopUIAError("Outlook window (outlook.exe / olk.exe) not found. Is Outlook Desktop open?")

    try:
        win.set_focus()
    except Exception:
        pass
    return win


def _find_uia_control(
    win,
    control_types: tuple[str, ...],
    exact_names: tuple[str, ...] = (),
    keywords: tuple[str, ...] = (),
    exclude: tuple[str, ...] = ("search",),
):
    """Find a UIA control by exact name/automation_id first, then word/keyword match."""
    candidates = [c for c in win.descendants() if _ctrl_type(c) in control_types]
    for ctrl in candidates:
        name = " ".join(_ctrl_text(ctrl).lower().split())
        aid = _ctrl_auto_id(ctrl)
        if any(ex in name or ex in aid for ex in exclude):
            continue
        if name in exact_names or aid in exact_names:
            return ctrl
    for ctrl in candidates:
        name = " ".join(_ctrl_text(ctrl).lower().split())
        aid = _ctrl_auto_id(ctrl)
        if any(ex in name or ex in aid for ex in exclude):
            continue
        if any(re.search(rf"\b{re.escape(k)}\b", name) or k in aid for k in keywords):
            return ctrl
    return None


def _invoke_uia_control(ctrl) -> None:
    try:
        ctrl.click_input()
    except Exception:
        ctrl.invoke()


def _enter_uia_text(ctrl, text: str) -> None:
    try:
        ctrl.click_input()
    except Exception:
        try:
            ctrl.set_focus()
        except Exception:
            pass
    if not text.isascii():
        try:
            import pyperclip
            prev_clip = None
            try:
                prev_clip = pyperclip.paste()
            except Exception:
                prev_clip = None
            try:
                pyperclip.copy(text)
                ctrl.type_keys("^a{BACKSPACE}^v")
                return
            finally:
                if prev_clip is not None:
                    try:
                        pyperclip.copy(prev_clip)
                    except Exception:
                        pass
        except Exception:
            pass
    escaped = re.sub(r"([+^%~(){}])", r"{\1}", text)
    if "\n" in text or "\r" in text:
        lines = text.replace("\r\n", "\n").split("\n")
        escaped = "{ENTER}".join(re.sub(r"([+^%~(){}])", r"{\1}", ln) for ln in lines)
    ctrl.type_keys("^a{BACKSPACE}" + escaped, with_spaces=True, with_newlines=False)


def _outlook_uia_collect_rows(win, limit: int, unread_only: bool = False) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()
    for ctrl in win.descendants():
        if _ctrl_type(ctrl) not in ("ListItem", "DataItem"):
            continue
        txt = " ".join(_ctrl_text(ctrl).split())
        if not txt or txt in seen:
            continue
        if unread_only and "unread" not in txt.lower():
            continue
        seen.add(txt)
        items.append({"id": str(len(items) + 1), "from": "", "subject": txt, "snippet": ""})
        if len(items) >= limit:
            break
    if not items and unread_only:
        return _outlook_uia_collect_rows(win, limit, unread_only=False)
    return items


def _outlook_uia_list_unread(limit: int) -> list[dict]:
    _check_cancelled()
    win = _get_outlook_window()
    rows = _outlook_uia_collect_rows(win, limit, unread_only=True)
    if not rows:
        raise DesktopUIAError("No visible message rows found in Outlook Desktop.")
    return rows


def _outlook_uia_search(query: str, limit: int) -> list[dict]:
    _check_cancelled()
    win = _get_outlook_window()
    search_box = _find_uia_control(
        win, ("Edit",), exact_names=("search", "searchbox"), keywords=("search",), exclude=()
    )
    if search_box is None:
        raise DesktopUIAError("Outlook Desktop search box not found (UI degraded).")
    _enter_uia_text(search_box, query)
    search_box.type_keys("{ENTER}")
    _wait_or_cancel(_DESKTOP_UI_WAIT_S)
    rows = _outlook_uia_collect_rows(win, limit, unread_only=False)
    q_low = query.strip().lower()
    filtered = [r for r in rows if q_low in (r.get("subject") or "").lower()]
    return filtered or rows


def _outlook_uia_read(msg_id: str) -> dict:
    _check_cancelled()
    win = _get_outlook_window()
    rows = [c for c in win.descendants() if _ctrl_type(c) in ("ListItem", "DataItem")]
    target_ctrl = None
    if msg_id.isdigit():
        idx = int(msg_id) - 1
        if 0 <= idx < len(rows):
            target_ctrl = rows[idx]
    else:
        needle = msg_id.strip().lower()
        for c in rows:
            if needle and needle in _ctrl_text(c).lower():
                target_ctrl = c
                break
    if target_ctrl is not None:
        _invoke_uia_control(target_ctrl)
        _wait_or_cancel(_DESKTOP_UI_WAIT_S)

    pane_texts: list[str] = []
    for ctrl in win.descendants():
        if _ctrl_type(ctrl) in ("Document", "Edit", "Text"):
            txt = _ctrl_text(ctrl)
            if txt and len(txt) > 15:
                pane_texts.append(txt)
    if not pane_texts:
        raise DesktopUIAError("Outlook Desktop reading pane unavailable.")
    return {
        "id": msg_id,
        "from": _ctrl_text(target_ctrl) if target_ctrl is not None else "",
        "subject": _ctrl_text(target_ctrl) if target_ctrl is not None else "Outlook Message",
        "body": "\n".join(pane_texts[:20]),
    }


def _outlook_uia_send(to_addr: str, subject: str, body: str) -> str:
    _check_cancelled()
    win = _get_outlook_window()
    new_btn = _find_uia_control(
        win,
        ("Button",),
        exact_names=("new mail", "new email", "newmailbutton"),
        keywords=("new mail", "new email", "new message"),
    )
    if new_btn is None:
        raise DesktopUIAError("Outlook Desktop 'New mail' button not found (UI degraded).")
    _invoke_uia_control(new_btn)
    _wait_or_cancel(_DESKTOP_UI_WAIT_S)

    to_ctrl = _find_uia_control(
        win,
        ("Edit",),
        exact_names=("to", "tofield", "to_field"),
        keywords=("to", "recipient", "recipients"),
    )
    subj_ctrl = _find_uia_control(
        win,
        ("Edit",),
        exact_names=("subject", "add a subject", "subjectfield"),
        keywords=("subject",),
    )
    body_ctrl = _find_uia_control(
        win,
        ("Edit", "Document"),
        exact_names=("message body", "bodyeditor"),
        keywords=("message body", "body", "editor"),
    )
    send_ctrl = _find_uia_control(
        win,
        ("Button",),
        exact_names=("send", "sendbutton", "send_button"),
        keywords=("send",),
        exclude=("search", "send/receive", "resend"),
    )
    if not all((to_ctrl, subj_ctrl, body_ctrl, send_ctrl)):
        raise DesktopUIAError("Outlook Desktop compose fields/Send button not found (UI degraded).")

    _enter_uia_text(to_ctrl, to_addr)
    _enter_uia_text(subj_ctrl, subject)
    _enter_uia_text(body_ctrl, body)
    _check_cancelled()
    _invoke_uia_control(send_ctrl)
    _wait_or_cancel(_DESKTOP_UI_WAIT_S)
    return f"Sent email to {to_addr} via Outlook Desktop UIA."


# ---------- Optional Microsoft Graph API ----------

def _has_outlook_graph(profile: dict) -> bool:
    if profile.get("provider") != "outlook":
        return False
    token = str(profile.get("access_token") or os.getenv("OUTLOOK_ACCESS_TOKEN") or "").strip()
    return bool(token)


def _graph_token(profile: dict) -> str:
    tok = str(profile.get("access_token") or os.getenv("OUTLOOK_ACCESS_TOKEN") or "").strip()
    if not tok:
        raise RuntimeError("Microsoft Graph access_token not configured.")
    return tok


def _graph_request(method: str, path: str, token: str, payload: dict | None = None) -> dict:
    url = f"https://graph.microsoft.com/v1.0{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    _check_cancelled()
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8")) if raw else {}


def _graph_msg_to_dict(item: dict) -> dict:
    sender_info = ((item.get("from") or {}).get("emailAddress") or {})
    sender_addr = str(sender_info.get("address") or "")
    sender_name = str(sender_info.get("name") or "")
    sender = f"{sender_name} <{sender_addr}>".strip() if sender_name and sender_addr else (sender_addr or sender_name)
    body_obj = item.get("body") or {}
    body_txt = str(body_obj.get("content") or item.get("bodyPreview") or "")
    if (body_obj.get("contentType") or "").lower() == "html":
        body_txt = _strip_html(body_txt)
    return {
        "id": str(item.get("id") or ""),
        "from": sender,
        "subject": str(item.get("subject") or ""),
        "date": str(item.get("receivedDateTime") or ""),
        "snippet": str(item.get("bodyPreview") or body_txt[:220]),
        "body": body_txt,
    }


def _outlook_graph_list_unread(profile: dict, limit: int) -> list[dict]:
    token = _graph_token(profile)
    path = (
        f"/me/mailFolders/Inbox/messages?$filter=isRead%20eq%20false"
        f"&$top={limit}&$select=id,subject,from,receivedDateTime,bodyPreview"
    )
    data = _graph_request("GET", path, token)
    return [_graph_msg_to_dict(it) for it in (data.get("value") or [])]


def _outlook_graph_read(profile: dict, msg_id: str) -> dict:
    token = _graph_token(profile)
    safe_id = urllib.parse.quote(msg_id.strip(), safe="")
    data = _graph_request("GET", f"/me/messages/{safe_id}?$select=id,subject,from,receivedDateTime,body", token)
    return _graph_msg_to_dict(data)


def _outlook_graph_search(profile: dict, query: str, limit: int) -> list[dict]:
    token = _graph_token(profile)
    q = urllib.parse.quote(f'"{query.strip()}"')
    path = f"/me/messages?$search={q}&$top={limit}&$select=id,subject,from,receivedDateTime,bodyPreview"
    data = _graph_request("GET", path, token)
    return [_graph_msg_to_dict(it) for it in (data.get("value") or [])]


def _outlook_graph_send(profile: dict, to_addrs: list[str], subject: str, body: str) -> str:
    token = _graph_token(profile)
    payload = {
        "message": {
            "subject": subject,
            "body": {"contentType": "Text", "content": body},
            "toRecipients": [{"emailAddress": {"address": addr}} for addr in to_addrs],
        }
    }
    _check_cancelled()
    _graph_request("POST", "/me/sendMail", token, payload=payload)
    return f"Sent email to {', '.join(to_addrs)} via Outlook Graph API."


# ---------- Playwright Browser Fallback (skills.browser._run_on_pw_thread) ----------

def _pw_start_url(provider: str, profile: dict) -> str:
    if provider == "gmail":
        return _PW_SELECTORS["gmail"]["inbox_url"]
    email_addr = str(profile.get("email") or "").lower()
    domain = email_addr.split("@", 1)[1] if "@" in email_addr else ""
    if domain and domain not in ("outlook.com", "hotmail.com", "live.com", "msn.com"):
        return _PW_SELECTORS["outlook"]["office_url"]
    return _PW_SELECTORS["outlook"]["inbox_url"]


def _pw_check_logged_in(page, provider: str) -> None:
    cur_url = str(getattr(page, "url", "") or "").lower()
    if any(h in cur_url for h in ("accounts.google.com", "login.microsoftonline.com", "login.live.com")):
        raise RuntimeError(
            f"Not signed into {provider} in the agent browser; sign in via browser_open or configure vault credentials."
        )


def _pw_run(fn):
    _check_cancelled()
    tok = cancellation.current_token()

    def _on_pw():
        with cancellation.bind_token(tok):
            _check_cancelled()
            page = browser._ensure()
            return fn(page)

    return browser._run_on_pw_thread(_on_pw)


def _pw_row_to_dict(text: str, idx: int) -> dict:
    parts = [p.strip() for p in (text or "").splitlines() if p.strip()]
    sender = parts[0] if parts else ""
    subject = parts[1] if len(parts) > 1 else (parts[0] if parts else "(no subject)")
    snippet = " ".join(parts[2:])[:220] if len(parts) > 2 else ""
    return {"id": str(idx), "from": sender, "subject": subject, "snippet": snippet}


def _pw_list_messages(provider: str, profile: dict, limit: int, query: str = "") -> list[dict]:
    cfg = _PW_SELECTORS["gmail" if provider == "gmail" else "outlook"]
    if query and provider == "gmail":
        target_url = cfg["search_url"].format(query=urllib.parse.quote(query))
    else:
        target_url = _pw_start_url(provider, profile)

    def _do(page) -> list[dict]:
        _check_cancelled()
        page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        _pw_check_logged_in(page, provider)
        if query and provider != "gmail":
            s_loc = page.locator("input[aria-label*='Search'], input[type='search']").first
            s_loc.fill(query, timeout=5000)
            if hasattr(s_loc, "press"):
                s_loc.press("Enter")
        row_sel = cfg["row"] if query else cfg["unread_row"]
        loc = page.locator(row_sel)
        count = min(int(loc.count()), limit)
        items: list[dict] = []
        for i in range(count):
            _check_cancelled()
            txt = loc.nth(i).inner_text(timeout=5000)
            items.append(_pw_row_to_dict(txt, i + 1))
        return items

    return _pw_run(_do)


def _pw_read_message(provider: str, profile: dict, msg_id: str) -> dict:
    cfg = _PW_SELECTORS["gmail" if provider == "gmail" else "outlook"]
    target_url = _pw_start_url(provider, profile)

    def _do(page) -> dict:
        _check_cancelled()
        page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        _pw_check_logged_in(page, provider)
        loc = page.locator(cfg["row"])
        if loc.count() > 0:
            idx = max(0, int(msg_id) - 1) if msg_id.isdigit() else 0
            if idx < loc.count():
                loc.nth(idx).click(timeout=5000)
        body_text = page.inner_text(cfg["body"])
        return {"id": msg_id, "from": "", "subject": f"{provider.title()} message #{msg_id}", "body": body_text}

    return _pw_run(_do)


def _pw_send_message(provider: str, profile: dict, to_addrs: list[str], subject: str, body: str) -> str:
    cfg = _PW_SELECTORS["gmail" if provider == "gmail" else "outlook"]
    target_url = _pw_start_url(provider, profile)
    to_str = ", ".join(to_addrs)

    def _do(page) -> str:
        _check_cancelled()
        page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        _pw_check_logged_in(page, provider)
        page.locator(cfg["compose"]).first.click(timeout=8000)
        page.locator(cfg["to"]).first.fill(to_str, timeout=8000)
        page.locator(cfg["subject"]).first.fill(subject, timeout=8000)
        page.locator(cfg["msg_body"]).first.fill(body, timeout=8000)
        send_loc = page.locator(cfg["send"]).first
        _check_cancelled()
        send_loc.click(timeout=8000)
        return f"Sent email to {to_str} via {provider.title()} Playwright browser."

    return _pw_run(_do)


# ---------- Hybrid Provider Routing ----------

def _run_provider_read(op: str, profile: dict, *, limit: int = 10, msg_id: str = "", query: str = ""):
    provider = str(profile.get("provider") or "gmail").lower()
    errors: list[str] = []

    if provider in ("gmail", "imap") and _has_imap_smtp_creds(profile):
        try:
            if op == "unread":
                return _imap_list_unread(profile, limit)
            if op == "read":
                return _imap_read(profile, msg_id)
            return _imap_search(profile, query, limit)
        except cancellation.CancelledError:
            raise
        except Exception as exc:
            errors.append(f"IMAP: {type(exc).__name__}: {exc}")

    if provider == "outlook" and _has_outlook_graph(profile):
        try:
            if op == "unread":
                return _outlook_graph_list_unread(profile, limit)
            if op == "read":
                return _outlook_graph_read(profile, msg_id)
            return _outlook_graph_search(profile, query, limit)
        except cancellation.CancelledError:
            raise
        except Exception as exc:
            errors.append(f"Graph: {type(exc).__name__}: {exc}")

    if provider == "outlook":
        try:
            if op == "unread":
                return _outlook_uia_list_unread(limit)
            if op == "read":
                return _outlook_uia_read(msg_id)
            return _outlook_uia_search(query, limit)
        except cancellation.CancelledError:
            raise
        except Exception as exc:
            errors.append(f"Desktop UIA: {type(exc).__name__}: {exc}")

    if provider in ("gmail", "outlook"):
        try:
            if op == "unread":
                return _pw_list_messages(provider, profile, limit)
            if op == "read":
                return _pw_read_message(provider, profile, msg_id)
            return _pw_list_messages(provider, profile, limit, query=query)
        except cancellation.CancelledError:
            raise
        except Exception as exc:
            errors.append(f"Playwright: {type(exc).__name__}: {exc}")

    raise RuntimeError("; ".join(errors) or f"No usable email backend for provider '{provider}'.")


def _dispatch_send(profile: dict, to_addrs: list[str], subject: str, body: str) -> str:
    provider = str(profile.get("provider") or "gmail").lower()
    errors: list[str] = []

    if provider in ("gmail", "imap") and _has_imap_smtp_creds(profile):
        try:
            return _smtp_send(profile, to_addrs, subject, body)
        except cancellation.CancelledError:
            raise
        except Exception as exc:
            errors.append(f"SMTP: {type(exc).__name__}: {exc}")

    if provider == "outlook" and _has_outlook_graph(profile):
        try:
            return _outlook_graph_send(profile, to_addrs, subject, body)
        except cancellation.CancelledError:
            raise
        except Exception as exc:
            errors.append(f"Graph: {type(exc).__name__}: {exc}")

    if provider == "outlook":
        try:
            return _outlook_uia_send(", ".join(to_addrs), subject, body)
        except cancellation.CancelledError:
            raise
        except Exception as exc:
            errors.append(f"Desktop UIA: {type(exc).__name__}: {exc}")

    if provider in ("gmail", "outlook"):
        try:
            return _pw_send_message(provider, profile, to_addrs, subject, body)
        except cancellation.CancelledError:
            raise
        except Exception as exc:
            errors.append(f"Playwright: {type(exc).__name__}: {exc}")

    raise RuntimeError("; ".join(errors) or f"No usable email send backend for provider '{provider}'.")


def _list_unread_raw(limit: int = 10, account: str = "") -> list[dict]:
    _check_cancelled()
    safe_limit = max(1, min(int(limit or 10), 50))
    profile = _resolve_account(account)
    return _run_provider_read("unread", profile, limit=safe_limit)


def _fetch_email_raw(msg_id: str, account: str = "") -> dict:
    _check_cancelled()
    profile = _resolve_account(account)
    return _run_provider_read("read", profile, msg_id=msg_id)


def _search_emails_raw(query: str, limit: int = 10, account: str = "") -> list[dict]:
    _check_cancelled()
    safe_limit = max(1, min(int(limit or 10), 50))
    profile = _resolve_account(account)
    return _run_provider_read("search", profile, limit=safe_limit, query=query)


# ---------- Tool Handlers ----------

def _list_unread(limit: int = 10, account: str = "") -> str:
    """List unread emails (sanitized and secret-redacted)."""
    _check_cancelled()
    try:
        safe_limit = max(1, min(int(limit or 10), 50))
        items = _list_unread_raw(limit=safe_limit, account=account)
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return _safe_error(f"Could not list unread emails: {exc}")
    return _format_email_list(items, "No unread emails found.")


def _read(msg_id: str, account: str = "") -> str:
    """Read an email by ID (sanitized against prompt injection and secret-redacted)."""
    _check_cancelled()
    if not str(msg_id or "").strip():
        return "Email message ID is required."
    try:
        raw = _fetch_email_raw(str(msg_id).strip(), account=account)
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return _safe_error(f"Could not read email '{msg_id}': {exc}")
    return _format_email_detail(raw)


def _search(query: str, limit: int = 10, account: str = "") -> str:
    """Search emails by query (sanitized and secret-redacted)."""
    _check_cancelled()
    clean_query = str(query or "").strip()
    if not clean_query:
        return "Search query is required."
    try:
        safe_limit = max(1, min(int(limit or 10), 50))
        items = _search_emails_raw(clean_query, limit=safe_limit, account=account)
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return _safe_error(f"Email search failed: {exc}")
    return _format_email_list(items, f"No emails matched '{clean_query}'.")


def _send(to: str, subject: str, body: str, account: str = "") -> str:
    """Send an email via Gmail (SMTP/Playwright) or Outlook (Desktop UIA/Playwright/Graph)."""
    _check_cancelled()
    clean_subj = str(subject or "").strip()
    if not clean_subj or "\r" in clean_subj or "\n" in clean_subj:
        return "A single-line email subject is required."
    if not str(body or "").strip():
        return "Email body is required."

    try:
        to_addrs, _label = _resolve_recipients(to)
        profile = _resolve_account(account)
        return _safe_error(_dispatch_send(profile, to_addrs, clean_subj, body))
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return _safe_error(f"Could not send email: {exc}")


# ---------- Skill Registration ----------

skills.register(
    "email_configure",
    "Configure or inspect encrypted Gmail/Outlook email account profiles in vault (never returns secrets).",
    {
        "account": {"type": "string", "required": False},
        "provider": {"type": "string", "required": False},
        "email": {"type": "string", "required": False},
        "password": {"type": "string", "required": False},
        "imap_host": {"type": "string", "required": False},
        "imap_port": {"type": "integer", "required": False},
        "smtp_host": {"type": "string", "required": False},
        "smtp_port": {"type": "integer", "required": False},
        "client_id": {"type": "string", "required": False},
        "access_token": {"type": "string", "required": False},
        "default": {"type": "boolean", "required": False},
    },
    _configure,
    risk="medium",
)

skills.register(
    "email_list_unread",
    "List unread emails from Gmail or Outlook (redacted and sanitized against prompt injection).",
    {
        "limit": {"type": "integer", "required": False},
        "account": {"type": "string", "required": False},
    },
    _list_unread,
    risk="read",
)

skills.register(
    "email_read",
    "Read a specific email by message ID (redacted and sanitized against prompt injection).",
    {
        "msg_id": {"type": "string", "required": True},
        "account": {"type": "string", "required": False},
    },
    _read,
    risk="read",
)

skills.register(
    "email_search",
    "Search emails by query or sender/subject filter (redacted and sanitized against prompt injection).",
    {
        "query": {"type": "string", "required": True},
        "limit": {"type": "integer", "required": False},
        "account": {"type": "string", "required": False},
    },
    _search,
    risk="read",
)

skills.register(
    "email_send",
    "Send an email via Gmail (SMTP TLS / Playwright) or Outlook (Desktop UIA / Playwright / Graph). Resolves contact names.",
    {
        "to": {"type": "string", "required": True},
        "subject": {"type": "string", "required": True},
        "body": {"type": "string", "required": True},
        "account": {"type": "string", "required": False},
    },
    _send,
    risk="high",
)

skills.register_manifest(
    "email",
    {
        "triggers": [
            "email",
            "gmail",
            "outlook",
            "mail",
            "inbox",
            "unread",
        ],
        "tools": [
            "email_configure",
            "email_list_unread",
            "email_read",
            "email_search",
            "email_send",
        ],
        "risk_defaults": {
            "email_configure": "medium",
            "email_list_unread": "read",
            "email_read": "read",
            "email_search": "read",
            "email_send": "high",
        },
        "verification": "required",
        "fallback_path": "playwright",
    },
)
