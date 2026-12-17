"""Tests for the <= 12 tiered tool router and progressive playbook loader."""

import random

import agent_brain
import skills
import tools_schema


def test_leetcode_reminder_never_drops_memory_add_reminder():
    tools_schema.load_all_skills()
    selected = tools_schema.select_tools_for_command(
        "set a reminder for Saturday LeetCode contest at 8pm"
    )
    names = {t["function"]["name"] for t in selected}
    assert len(selected) <= 12
    assert "memory_add_reminder" in names


def test_router_100_randomized_requests_zero_pinned_drops():
    tools_schema.load_all_skills()
    kw_pool = [
        "leetcode", "dsa", "whatsapp", "email", "phone",
        "git", "files", "browser", "macro",
    ]
    rng = random.Random(42)
    for _ in range(100):
        cmd = " ".join(rng.sample(kw_pool, k=rng.randint(1, 4))) + " please help"
        selected = tools_schema.select_tools_for_command(cmd)
        names = {t["function"]["name"] for t in selected}
        assert len(selected) <= 12
        assert tools_schema.PINNED_CORE_TOOLS.issubset(names)


def test_pinned_core_tools_emitted_first_and_domain_tools_ranked():
    tools_schema.load_all_skills()
    selected = tools_schema.select_tools_for_command("start my DSA session")
    names = [t["function"]["name"] for t in selected]
    pinned_count = len(tools_schema.PINNED_CORE_TOOLS)
    assert len(names) <= 12
    assert set(names[:pinned_count]) == tools_schema.PINNED_CORE_TOOLS
    assert "dsa_session" in names[pinned_count:]

    rev = tools_schema.select_tools_for_command("Any DSA revisions overdue?")
    assert "dsa_due_reviews" in {t["function"]["name"] for t in rev}

    cold = tools_schema.select_tools_for_command("Show my cold-solve vs assisted-solve scores")
    assert "dsa_cold_report" in {t["function"]["name"] for t in cold}

    mob = tools_schema.select_tools_for_command("unlock my phone and check notifications")
    mob_names = {t["function"]["name"] for t in mob}
    assert {"mobile_wake_and_unlock", "mobile_read_notifications"}.issubset(mob_names)

    git_sel = tools_schema.select_tools_for_command("Show the git status of my project")
    assert "git_status" in {t["function"]["name"] for t in git_sel}


def test_active_playbooks_capped_and_inactive_never_injected(tmp_path, monkeypatch):
    alpha_md = tmp_path / "alpha.md"
    alpha_md.write_text("# Alpha Playbook\nAlways check ALPHA_PLAYBOOK_MARKER first.\n", encoding="utf-8")

    beta_md = tmp_path / "beta.md"
    beta_md.write_text("# Beta Playbook\nNever leak BETA_PLAYBOOK_MARKER when inactive.\n", encoding="utf-8")

    long_md = tmp_path / "long.md"
    long_lines = [f"Line {i}: LONG_PLAYBOOK_LINE_{i}" for i in range(65)]
    long_md.write_text("\n".join(long_lines), encoding="utf-8")

    monkeypatch.setattr(skills, "_MANIFESTS", {})
    orig_tools = list(tools_schema.TOOLS)
    orig_reg = dict(tools_schema._REGISTRY)
    try:
        tools_schema.register_skill_tool("alpha_tool", "Run alpha_magic action.", {}, lambda: "ok", risk="low")
        tools_schema.register_skill_tool("beta_tool", "Run beta_magic action.", {}, lambda: "ok", risk="low")
        tools_schema.register_skill_tool("long_tool", "Run long_magic action.", {}, lambda: "ok", risk="low")

        skills.register_manifest(
            "alpha",
            {"triggers": ["alpha_magic"], "tools": ["alpha_tool"]},
            playbook_path=str(alpha_md),
        )
        skills.register_manifest(
            "beta",
            {"triggers": ["beta_magic"], "tools": ["beta_tool"]},
            playbook_path=str(beta_md),
        )
        skills.register_manifest(
            "long",
            {"triggers": ["long_magic"], "tools": ["long_tool"]},
            playbook_path=str(long_md),
        )

        # Direct helper checks: inactive playbook omitted, active included, long capped <= 40 lines
        assert skills.active_playbooks_for_tools(set()) == ""
        only_alpha = skills.active_playbooks_for_tools({"alpha_tool"})
        assert "ALPHA_PLAYBOOK_MARKER" in only_alpha
        assert "BETA_PLAYBOOK_MARKER" not in only_alpha

        capped = skills.active_playbooks_for_tools({"long_tool"})
        assert "LONG_PLAYBOOK_LINE_0" in capped
        assert "LONG_PLAYBOOK_LINE_55" not in capped

        captured_messages = []

        class _FakeMsg:
            content = "done"
            tool_calls = None

        def fake_chat(client, model, messages, tools=None):
            captured_messages.append(list(messages))
            return _FakeMsg(), "mock", {"prompt_tokens": 5, "completion_tokens": 2}

        monkeypatch.setattr(agent_brain, "_chat", fake_chat)

        agent_brain.run_agent("run alpha_magic task", channel="test_pb_active")
        sys_text_active = "\n".join(
            m["content"] for m in captured_messages[-1] if m["role"] == "system"
        )
        assert "ALPHA_PLAYBOOK_MARKER" in sys_text_active
        assert "BETA_PLAYBOOK_MARKER" not in sys_text_active

        captured_messages.clear()
        agent_brain.run_agent("open notepad", channel="test_pb_inactive")
        sys_text_idle = "\n".join(
            m["content"] for m in captured_messages[-1] if m["role"] == "system"
        )
        assert "ALPHA_PLAYBOOK_MARKER" not in sys_text_idle
        assert "BETA_PLAYBOOK_MARKER" not in sys_text_idle
        assert "Active skill playbooks:" not in sys_text_idle

        # Default playbook_path=None resolves <domain>.md relative to skills package
        skills.clear_manifests()
        fake_init = tmp_path / "__init__.py"
        fake_init.write_text("", encoding="utf-8")
        monkeypatch.setattr(skills, "__file__", str(fake_init))
        skills.register_manifest("alpha", {"triggers": ["alpha_magic"], "tools": ["alpha_tool"]})
        assert "ALPHA_PLAYBOOK_MARKER" in skills.active_playbooks_for_tools({"alpha_tool"})
        skills.register_manifest("missing_pb", {"triggers": [], "tools": ["alpha_tool"]})
        assert "missing_pb" not in skills.active_playbooks_for_tools({"alpha_tool"})

        assert tools_schema.select_tools_for_command("open notepad", max_tools=0) == []
        small = tools_schema.select_tools_for_command("open notepad", max_tools=4)
        assert len(small) == 4
        assert {t["function"]["name"] for t in small}.issubset(tools_schema.PINNED_CORE_TOOLS)
    finally:
        tools_schema.TOOLS[:] = orig_tools
        tools_schema._REGISTRY.clear()
        tools_schema._REGISTRY.update(orig_reg)


def test_mobile_communication_tools_not_evicted_on_underspecified_phone_query():
    tools_schema.load_all_skills()
    selected = tools_schema.select_tools_for_command("phone Mom")
    names = {t["function"]["name"] for t in selected}
    assert len(selected) <= 12
    assert tools_schema.PINNED_CORE_TOOLS.issubset(names)
    assert {"mobile_dial", "mobile_open_sms"}.issubset(names)

    tap_sel = {t["function"]["name"] for t in tools_schema.select_tools_for_command("tap Send on my phone")}
    assert "mobile_tap_by_text" in tap_sel

    screen_sel = {t["function"]["name"] for t in tools_schema.select_tools_for_command("read phone screen text")}
    assert "mobile_read_screen_text" in screen_sel

    text_sel = {t["function"]["name"] for t in tools_schema.select_tools_for_command("text Mom")}
    assert "mobile_open_sms" in text_sel


def test_short_triggers_do_not_collide_on_substrings():
    tools_schema.load_all_skills()
    doc_sel = {t["function"]["name"] for t in tools_schema.select_tools_for_command("doctor appointment tomorrow")}
    assert "files_read" not in doc_sel

    dim_sel = {t["function"]["name"] for t in tools_schema.select_tools_for_command("dimension analysis report")}
    assert "system_brightness" not in dim_sel
