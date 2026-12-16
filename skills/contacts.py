"""Contacts skill: SQLite directory, +91 E.164 normalization, CSV import, and ADB sync."""

import csv
import difflib
import os
import re

import memory
import mobile_controller
import skills

_CONTACT_FIELDS = ("id", "name", "aliases", "phone", "email", "whatsapp_id", "notes")


def normalize_phone(raw: str, default_cc: str = "+91") -> str:
    """Normalize a phone string into E.164 format (defaulting 10-digit/0-prefixed numbers to +91)."""
    if not raw:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    cc = (default_cc or "+91").strip() or "+91"
    if not cc.startswith("+"):
        cc = f"+{cc}"
    cc_digits = re.sub(r"\D", "", cc)

    has_plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)
    if not digits:
        return ""
    if has_plus:
        return f"+{digits}"
    if digits.startswith("00") and len(digits) > 10:
        return f"+{digits[2:]}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"{cc}{digits[1:]}"
    if len(digits) == 10:
        return f"{cc}{digits}"
    if cc_digits and digits.startswith(cc_digits) and len(digits) == len(cc_digits) + 10:
        return f"+{digits}"
    return f"+{digits}" if len(digits) > 10 else digits


def _project_contact(row: dict) -> dict:
    return {k: row.get(k, "") for k in _CONTACT_FIELDS}


def _fuzzy_score(q_low: str, row: dict) -> float:
    candidates = [str(row.get("name") or "").strip().lower()]
    candidates.extend(candidates[0].split())
    for alias in str(row.get("aliases") or "").split(","):
        a = alias.strip().lower()
        if a:
            candidates.append(a)
    best = 0.0
    for cand in candidates:
        if not cand:
            continue
        score = difflib.SequenceMatcher(None, q_low, cand).ratio()
        if score > best:
            best = score
    return best


def lookup_struct(query: str = "", limit: int = 20) -> list[dict]:
    """Return structured contact dicts matching query (exact/substring, phone digits, or fuzzy)."""
    hits = memory.search_contacts(query, limit=limit)
    q_low = (query or "").strip().lower()
    if not hits and q_low:
        scored: list[tuple[float, dict]] = []
        for row in memory.list_contacts(limit=500):
            score = _fuzzy_score(q_low, row)
            if score >= 0.65:
                scored.append((score, row))
        scored.sort(key=lambda item: -item[0])
        hits = [row for _, row in scored[:limit]]
    return [_project_contact(r) for r in hits]


_lookup_struct = lookup_struct


def _format_contact(c: dict) -> str:
    parts = [f"#{c['id']} {c['name']}"]
    if c.get("aliases"):
        parts[0] += f" (aliases: {c['aliases']})"
    for label, key in (
        ("phone", "phone"),
        ("email", "email"),
        ("whatsapp", "whatsapp_id"),
        ("notes", "notes"),
    ):
        val = c.get(key)
        if val:
            parts.append(f"{label}: {val}")
    return " | ".join(parts)


def _lookup(query: str = "") -> str:
    rows = lookup_struct(query)
    if not rows:
        return f"No contacts found matching '{query}'." if query.strip() else "No contacts saved."
    return "\n".join(_format_contact(r) for r in rows)


def _add_or_update(name: str, aliases: str = "", phone: str = "",
                   email: str = "", whatsapp_id: str = "", notes: str = "") -> str:
    clean_name = (name or "").strip()
    if not clean_name:
        return "Contact name is required."
    norm_phone = normalize_phone(phone) if (phone or "").strip() else ""
    cid = memory.upsert_contact(
        name=clean_name,
        aliases=aliases,
        phone=norm_phone,
        email=email,
        whatsapp_id=whatsapp_id,
        notes=notes,
    )
    suffix = f" ({norm_phone})" if norm_phone else ""
    return f"Saved contact #{cid}: {clean_name}{suffix}"


def _pick(row: dict[str, str], *keys: str) -> str:
    for k in keys:
        val = row.get(k)
        if val and val.strip():
            return val.strip()
    return ""


def _import_csv(path: str) -> str:
    if not path or not os.path.isfile(path):
        return f"CSV file not found: {path}"
    imported = 0
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        for raw_row in reader:
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw_row.items()}
            name = _pick(row, "name", "full_name", "fullname", "display_name")
            if not name:
                given = _pick(row, "given name", "first name", "first_name")
                family = _pick(row, "family name", "last name", "last_name")
                name = f"{given} {family}".strip()
            if not name:
                continue
            phone = _pick(row, "phone", "mobile", "phone_number", "telephone", "phone 1 - value")
            email = _pick(row, "email", "e-mail", "email_address", "e-mail 1 - value")
            aliases = _pick(row, "aliases", "alias", "nickname")
            whatsapp_id = _pick(row, "whatsapp_id", "whatsapp")
            notes = _pick(row, "notes", "note")
            _add_or_update(
                name=name,
                aliases=aliases,
                phone=phone,
                email=email,
                whatsapp_id=whatsapp_id,
                notes=notes,
            )
            imported += 1
    return f"Imported {imported} contact(s) from {path}."


def _sync_phone() -> str:
    fn = getattr(mobile_controller, "sync_contacts", None)
    if fn is None:
        return "Phone sync bridge not ready (ADB sync arrives in S4)."
    items = fn() or []
    synced = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        phone = str(item.get("phone") or "").strip()
        if not name:
            continue
        _add_or_update(
            name=name,
            aliases=str(item.get("aliases") or ""),
            phone=phone,
            email=str(item.get("email") or ""),
            whatsapp_id=str(item.get("whatsapp_id") or ""),
            notes=str(item.get("notes") or ""),
        )
        synced += 1
    return f"Synced {synced} contact(s) from phone."


skills.register(
    "contacts_lookup",
    "Look up contacts by name, alias, phone, email, or WhatsApp ID.",
    {"query": {"type": "string", "required": False}},
    _lookup,
    risk="read",
)
skills.register(
    "contacts_add_or_update",
    "Add or update a contact (name, aliases, +91 phone, email, WhatsApp ID, notes).",
    {
        "name": {"type": "string", "required": True},
        "aliases": {"type": "string"},
        "phone": {"type": "string"},
        "email": {"type": "string"},
        "whatsapp_id": {"type": "string"},
        "notes": {"type": "string"},
    },
    _add_or_update,
    risk="low",
)
skills.register(
    "contacts_import_csv",
    "Bulk-import contacts from a CSV file (normalizing 10-digit phones to +91).",
    {"path": {"type": "string", "required": True}},
    _import_csv,
    risk="low",
)
skills.register(
    "contacts_sync_phone",
    "Sync contacts from the connected Android phone via ADB.",
    {},
    _sync_phone,
    risk="medium",
)

skills.register_manifest(
    "contacts",
    {
        "triggers": [
            "contact", "contacts", "phone number", "number of",
            "email of", "address book", "save contact", "add contact",
            "lookup contact", "sync contacts", "import contacts", "whatsapp",
        ],
        "tools": [
            "contacts_add_or_update",
            "contacts_import_csv",
            "contacts_sync_phone",
        ],
        "risk_defaults": {
            "contacts_lookup": "read",
            "contacts_add_or_update": "low",
            "contacts_import_csv": "low",
            "contacts_sync_phone": "medium",
        },
    },
)
