"""Tests for path-jailed files/PDF skill and Windows media/brightness/lock skill."""

import os
import pathlib
import sys
import types

import pytest

import guard
import permissions
import skills
import tools_schema
from skills import files, media


def _make_minimal_pdf_bytes(text: str) -> bytes:
    """Build a minimal valid single-page PDF containing `text` without extra deps."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def test_files_path_jail_blocks_traversal_system_and_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "ALLOWED_ROOTS", [tmp_path])

    assert "Refused" in files._read(str(tmp_path / ".." / "secret.txt"))
    assert "Refused" in files._read(r"C:\Windows\System32\drivers\etc\hosts")
    assert "Refused" in files._read(r"\\?\C:\Windows\System32\drivers\etc\hosts")
    assert "Refused" in files._read(r"C:\Program Files\Common Files\secret.txt")
    assert "Refused" in files._write(str(tmp_path / ".." / "pwn.txt"), "x")
    assert "Refused" in files._trash(str(tmp_path / ".." / "pwn.txt"))

    gsk_dummy = "gsk_" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    sensitive_paths = [
        tmp_path / ".env",
        tmp_path / "subdir" / ".env" / "nested.txt",
        tmp_path / ".env.local",
        tmp_path / ".master.key",
        tmp_path / "vault.json",
        tmp_path / "cert.pem",
        tmp_path / "private.key",
        tmp_path / "app.keystore",
        tmp_path / "app.jks",
        tmp_path / ".git" / "config",
    ]
    for sp in sensitive_paths:
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(f"GROQ_API_KEY={gsk_dummy}", encoding="utf-8")
        assert "Refused" in files._read(str(sp)), f"Expected read refusal for {sp}"
        assert "Refused" in files._write(str(sp), "overwrite"), f"Expected write refusal for {sp}"
        assert "Refused" in files._trash(str(sp)), f"Expected trash refusal for {sp}"

    good_file = tmp_path / "notes.txt"
    good_file.write_text("ok", encoding="utf-8")
    assert "Refused" in files._move(str(good_file), str(tmp_path / ".env"))
    assert "Refused" in files._move(str(tmp_path / ".env"), str(tmp_path / "copy.txt"))

    # Even if a broad root were misconfigured, Windows / Program Files stay blocked
    monkeypatch.setattr(files, "ALLOWED_ROOTS", [pathlib.Path("C:/")])
    assert "Refused" in files._read(r"C:\Windows\System32\drivers\etc\hosts")
    assert "Refused" in files._read(r"C:\Program Files\SomeApp\config.ini")
    assert "Refused" in files._read(r"C:\Program Files (x86)\SomeApp\config.ini")


def test_files_path_jail_blocks_symlink_and_junction_escape(tmp_path, monkeypatch):
    jail = tmp_path / "jail"
    outside = tmp_path / "outside"
    jail.mkdir()
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")

    monkeypatch.setattr(files, "ALLOWED_ROOTS", [jail])

    escape_dir = jail / "escape_dir"
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(outside), str(escape_dir))
    else:
        os.symlink(outside, escape_dir)

    escaped_file = escape_dir / "secret.txt"
    assert "Refused" in files._read(str(escaped_file))
    assert "Refused" in files._write(str(escaped_file), "hijack")
    assert "Refused" in files._write(str(escape_dir / "new_nonexistent.txt"), "hijack")
    assert "Refused" in files._trash(str(escaped_file))

    (jail / "normal.txt").write_text("safe", encoding="utf-8")
    search_out = files._search(query="secret", root=str(jail))
    assert "secret.txt" not in search_out
    assert "TOP_SECRET_OUTSIDE" not in search_out

    # Also verify symlink file resolution check (even when OS symlink creation is restricted)
    fake_link = jail / "link.txt"
    fake_link.write_text("placeholder", encoding="utf-8")
    orig_resolve = pathlib.Path.resolve

    def fake_resolve(self, strict=False):
        if self == fake_link:
            return secret
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(pathlib.Path, "resolve", fake_resolve)
    assert "Refused" in files._read(str(fake_link))


def test_files_read_redacts_secrets_and_reads_pdf(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "ALLOWED_ROOTS", [tmp_path])

    gsk_dummy = "gsk_" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    note = tmp_path / "meeting_notes.txt"
    note.write_text(
        f"Agenda: review architecture\nGROQ_API_KEY={gsk_dummy}\nBearer abcdef1234567890\n",
        encoding="utf-8",
    )
    out = files._read(str(note))
    assert "Agenda: review architecture" in out
    assert gsk_dummy not in out
    assert "abcdef1234567890" not in out
    assert "REDACTED" in out

    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(_make_minimal_pdf_bytes("Aarvi PDF Reader Works"))
    pdf_out = files._read(str(pdf_path))
    assert "Aarvi PDF Reader Works" in pdf_out


def test_files_write_move_search_trash_and_organize_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "ALLOWED_ROOTS", [tmp_path])

    target = tmp_path / "sub" / "hello.md"
    write_res = files._write(str(target), "# Title\nhello world")
    assert "Wrote" in write_res or "hello.md" in write_res
    assert target.read_text(encoding="utf-8") == "# Title\nhello world"

    # Search finds normal file, ignores sensitive files
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    (tmp_path / "vault.json").write_text("{}", encoding="utf-8")
    found = files._search(query="hello", root=str(tmp_path))
    assert "hello.md" in found
    assert ".env" not in files._search(query="", root=str(tmp_path))
    assert "vault.json" not in files._search(query="", root=str(tmp_path))

    moved_path = tmp_path / "renamed.md"
    move_res = files._move(str(target), str(moved_path))
    assert "Moved" in move_res
    assert moved_path.exists() and not target.exists()

    # Trash uses send2trash and has high risk
    assert permissions.risk_of("files_trash") == "high"
    trashed = []
    monkeypatch.setattr(files.send2trash, "send2trash", lambda p: trashed.append(p))
    trash_res = files._trash(str(moved_path))
    assert "Recycle Bin" in trash_res or "Trashed" in trash_res
    assert len(trashed) == 1 and pathlib.Path(trashed[0]) == moved_path.resolve()
    assert "Refused" in files._trash(str(tmp_path))

    # Organize downloads dry-run vs move
    dl = tmp_path / "Downloads"
    dl.mkdir()
    (dl / "invoice.pdf").write_bytes(_make_minimal_pdf_bytes("inv"))
    (dl / "photo.png").write_bytes(b"png")
    (dl / "movie.mp4").write_bytes(b"mp4")
    (dl / "track.mp3").write_bytes(b"mp3")
    (dl / "archive.zip").write_bytes(b"zip")
    (dl / "installer.exe").write_bytes(b"exe")
    (dl / ".env").write_text("KEEP=safe", encoding="utf-8")

    dry = files._organize_downloads(directory=str(dl), dry_run=True)
    assert "Dry run" in dry or "dry" in dry.lower()
    assert "Documents" in dry and "Images" in dry
    assert (dl / "invoice.pdf").exists()
    assert not (dl / "Documents").exists()

    real = files._organize_downloads(directory=str(dl), dry_run=False)
    assert "Organized" in real or "Moved" in real
    assert (dl / "Documents" / "invoice.pdf").exists()
    assert (dl / "Images" / "photo.png").exists()
    assert (dl / "Videos" / "movie.mp4").exists()
    assert (dl / "Audio" / "track.mp3").exists()
    assert (dl / "Archives" / "archive.zip").exists()
    assert (dl / "Installers" / "installer.exe").exists()
    assert (dl / ".env").exists()  # sensitive file untouched

    # Collision safety: another invoice.pdf should become invoice_1.pdf instead of overwriting
    (dl / "invoice.pdf").write_bytes(_make_minimal_pdf_bytes("inv2"))
    files._organize_downloads(directory=str(dl), dry_run=False)
    assert (dl / "Documents" / "invoice.pdf").exists()
    assert (dl / "Documents" / "invoice_1.pdf").exists()


def test_media_control_brightness_and_lock_screen(monkeypatch):
    sent_vks = []

    class FakeUser32:
        def keybd_event(self, vk, scan, flags, extra):
            sent_vks.append((vk, flags))

        def LockWorkStation(self):
            sent_vks.append(("LOCK", 1))
            return 1

    fake_windll = types.SimpleNamespace(user32=FakeUser32())
    monkeypatch.setattr(media.platform, "system", lambda: "Windows")
    monkeypatch.setattr(media.ctypes, "windll", fake_windll, raising=False)

    assert "play_pause" in media._media_control("play_pause").lower()
    assert (0xB3, 0) in sent_vks and (0xB3, 2) in sent_vks
    sent_vks.clear()

    media._media_control("next")
    assert (0xB0, 0) in sent_vks
    sent_vks.clear()

    media._media_control("prev")
    assert (0xB1, 0) in sent_vks
    sent_vks.clear()

    media._media_control("stop")
    assert (0xB2, 0) in sent_vks
    sent_vks.clear()

    assert "Unsupported" in media._media_control("teleport")
    assert sent_vks == []

    # Brightness get & set via mocked WMI runner
    ps_calls = []

    def fake_wmi(script: str):
        ps_calls.append(script)
        if "WmiSetBrightness" in script:
            return ""
        return "65"

    monkeypatch.setattr(media, "_run_powershell", fake_wmi)
    assert "65%" in media._system_brightness()
    res_set = media._system_brightness(140)  # clamped to 100
    assert "100%" in res_set
    assert "WmiSetBrightness" in ps_calls[-1] and "Brightness = 100" in ps_calls[-1]

    res_lock = media._system_lock_screen()
    assert "locked" in res_lock.lower()
    assert ("LOCK", 1) in sent_vks


def test_system_brightness_unavailable_returns_error(monkeypatch):
    monkeypatch.setattr(media.platform, "system", lambda: "Windows")
    recorded_cmds = []

    def fake_ps_stderr_rc0(cmd, **kwargs):
        recorded_cmds.append(cmd)
        return types.SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="You cannot call a method on a null-valued expression.",
        )

    monkeypatch.setattr(media.subprocess, "run", fake_ps_stderr_rc0)
    res_stderr = media._system_brightness(50)
    assert "set to 50%" not in res_stderr.lower()
    assert "unavailable" in res_stderr.lower()
    assert "$ErrorActionPreference = 'Stop'" in recorded_cmds[-1][3]
    assert "if (-not $m)" in recorded_cmds[-1][3]

    def fake_ps_rc1(cmd, **kwargs):
        return types.SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="No WMI monitor brightness interface",
        )

    monkeypatch.setattr(media.subprocess, "run", fake_ps_rc1)
    res_rc1 = media._system_brightness(50)
    assert "set to 50%" not in res_rc1.lower()
    assert "unavailable" in res_rc1.lower()


def test_skills_registration_playbook_and_tool_router():
    tools_schema.load_all_skills()

    expected_tools = {
        "files_search",
        "files_read",
        "files_write",
        "files_move",
        "files_trash",
        "files_organize_downloads",
        "media_control",
        "system_brightness",
        "system_lock_screen",
    }
    assert expected_tools.issubset(set(tools_schema._REGISTRY.keys()))
    assert permissions.risk_of("files_trash") == "high"

    pb_path = pathlib.Path(__file__).resolve().parent.parent / "skills" / "files.md"
    assert pb_path.is_file()
    assert len(pb_path.read_text(encoding="utf-8").splitlines()) < 30
    assert "files" in skills.get_manifests()

    for cmd, expected_tool in [
        ("read the pdf file in downloads", "files_read"),
        ("organize my downloads folder", "files_organize_downloads"),
        ("pause the music", "media_control"),
        ("set screen brightness to 60", "system_brightness"),
        ("lock my screen", "system_lock_screen"),
    ]:
        selected = tools_schema.select_tools_for_command(cmd)
        names = {t["function"]["name"] for t in selected}
        assert len(selected) <= 12
        assert tools_schema.PINNED_CORE_TOOLS.issubset(names)
        assert expected_tool in names, f"Expected {expected_tool} in {names} for {cmd!r}"

    unlock_sel = {t["function"]["name"] for t in tools_schema.select_tools_for_command("unlock my phone")}
    assert "system_lock_screen" not in unlock_sel
