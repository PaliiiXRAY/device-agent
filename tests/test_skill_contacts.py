"""Tests for Task 7 (S3a): Contacts Skill & +91 Phone Normalization."""

import csv
import pytest

import memory
import mobile_controller
import skills
import tools_schema
from skills import contacts


def test_normalize_indian_10_digit_and_fuzzy_lookup():
    assert contacts.normalize_phone("98765 43210") == "+919876543210"
    assert contacts.normalize_phone("+1 415 555 0100") == "+14155550100"
    contacts._add_or_update(
        name="Rahul Sharma",
        aliases="Rahul,Bro",
        phone="9876543210",
        email="rahul@example.com",
    )
    res = contacts._lookup("rahul")
    assert "+919876543210" in res
    assert "rahul@example.com" in res


def test_normalize_phone_variants():
    assert contacts.normalize_phone("") == ""
    assert contacts.normalize_phone("   ") == ""
    assert contacts.normalize_phone("09876543210") == "+919876543210"
    assert contacts.normalize_phone("919876543210") == "+919876543210"
    assert contacts.normalize_phone("+91-98765-43210") == "+919876543210"
    assert contacts.normalize_phone("0091 98765 43210") == "+919876543210"
    assert contacts.normalize_phone("(415) 555-0100", default_cc="+1") == "+14155550100"
    assert contacts.normalize_phone("100") == "100"


def test_upsert_and_lookup_struct_fuzzy_and_partial():
    contacts._add_or_update(
        name="Priya Verma",
        aliases="Pri,Didi",
        phone="9123456789",
        email="priya@example.com",
        whatsapp_id="+919123456789",
        notes="Sister",
    )
    # Update existing by name without wiping email/aliases
    contacts._add_or_update(name="Priya Verma", notes="Lives in Bengaluru")

    rows = contacts.lookup_struct("Priya")
    assert len(rows) >= 1
    hit = rows[0]
    for key in ("id", "name", "aliases", "phone", "email", "whatsapp_id", "notes"):
        assert key in hit
    assert hit["phone"] == "+919123456789"
    assert hit["email"] == "priya@example.com"
    assert hit["aliases"] == "Pri,Didi"
    assert hit["notes"] == "Lives in Bengaluru"

    # Alias and fuzzy lookup + _lookup_struct alias
    assert contacts._lookup_struct("Didi")[0]["name"] == "Priya Verma"
    assert contacts.lookup_struct("91234 56789")[0]["name"] == "Priya Verma"
    assert contacts.lookup_struct("Priyaa")[0]["name"] == "Priya Verma"


def test_import_csv(tmp_path):
    csv_path = tmp_path / "contacts.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["name", "phone", "email", "aliases", "notes"])
        writer.writeheader()
        writer.writerow({
            "name": "Ananya Iyer",
            "phone": "99887 76655",
            "email": "ananya@example.com",
            "aliases": "Anu",
            "notes": "College friend",
        })
        writer.writerow({
            "name": "David Lee",
            "phone": "+1 650 555 0199",
            "email": "david@example.com",
            "aliases": "",
            "notes": "",
        })
        writer.writerow({
            "name": "",
            "phone": "9000000000",
            "email": "",
            "aliases": "",
            "notes": "",
        })

    out = contacts._import_csv(str(csv_path))
    assert "2" in out
    anu = contacts.lookup_struct("Anu")
    assert len(anu) == 1
    assert anu[0]["phone"] == "+919988776655"
    david = contacts.lookup_struct("David")
    assert len(david) == 1
    assert david[0]["phone"] == "+16505550199"


def test_sync_phone_missing_bridge_and_mocked_bridge(monkeypatch):
    monkeypatch.delattr(mobile_controller, "sync_contacts", raising=False)
    msg = contacts._sync_phone()
    assert msg == "Phone sync bridge not ready (ADB sync arrives in S4)."

    monkeypatch.setattr(
        mobile_controller,
        "sync_contacts",
        lambda: [
            {"name": "Vikram Rao", "phone": "98111 22334"},
            {"name": "Meera Nair", "phone": "+44 20 7946 0958"},
        ],
        raising=False,
    )
    out = contacts._sync_phone()
    assert "2" in out
    assert contacts.lookup_struct("Vikram")[0]["phone"] == "+919811122334"
    assert contacts.lookup_struct("Meera")[0]["phone"] == "+442079460958"


def test_contacts_tools_registered_pinned_and_playbook():
    tools_schema.load_all_skills()
    assert "contacts_lookup" in tools_schema.PINNED_CORE_TOOLS
    assert len(tools_schema.PINNED_CORE_TOOLS) == 7

    for name in (
        "contacts_lookup",
        "contacts_add_or_update",
        "contacts_import_csv",
        "contacts_sync_phone",
    ):
        assert name in tools_schema._REGISTRY

    selected = tools_schema.select_tools_for_command("save contact for Rahul")
    names = {t["function"]["name"] for t in selected}
    assert len(selected) <= 12
    assert "contacts_lookup" in names
    assert "contacts_add_or_update" in names

    manifests = skills.get_manifests()
    assert "contacts" in manifests
    pb = skills.active_playbooks_for_tools({"contacts_add_or_update"})
    assert "contacts_lookup" in pb
