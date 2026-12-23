"""Comprehensive FYP audit tests covering UC-01..UC-08, TC-01..TC-07, NFRs, and 20-command benchmark."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from main import build_context
from src.agent.elements import ScreenElement
from src.agent.resolver import resolve_click_target
from src.agent.safety_gate import must_confirm
from src.config import load_config, load_websites_map
from src.db.database import Database, reset_database_singleton
from src.db.repositories import (
    ExecutionLogRepository,
    UserConfRepository,
    UserRepository,
    WorkflowRepository,
)
from src.nlp.engine import NLPEngine
from src.nlp.planner import CommandPlanner
from src.pipeline import AutomationPipeline
from src.speech.wake import classify_utterance
from src.vision.engine import DetectionResult
from src.workflows.service import WorkflowService


def _make_test_db(tmp_path: Path, *, seed_user: bool = True):
    reset_database_singleton()
    cfg = load_config()
    cfg = {**cfg, "paths": dict(cfg["paths"]), "automation": dict(cfg["automation"])}
    cfg["paths"]["db_file"] = str(tmp_path / "audit.db")
    cfg["paths"]["captures_dir"] = str(tmp_path / "captures")
    cfg["paths"]["templates_dir"] = str(tmp_path / "templates")
    cfg["automation"]["dry_run"] = True

    db = Database(Path(cfg["paths"]["db_file"]))
    db.initialize_schema()
    db.seed_defaults(cfg)
    uid = None
    if seed_user:
        users = UserRepository(db)
        uid = users.create("auditor", "auditor@example.com", "secret123")
        db.seed_user_workspace(uid, cfg)
        UserConfRepository(db).set(uid, "setup_complete", "1")
        UserConfRepository(db).set(uid, "dry_run", "1")
    return cfg, db, uid


_QAPP = None


def _ensure_qapp():
    global _QAPP
    if sys.platform != "win32" and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _QAPP = app
    return app


# =====================================================================
# PART A: USE CASES UC-01 .. UC-08 & PART C: TEST CASES TC-01 .. TC-07
# =====================================================================


def test_uc01_tc01_access_system_interface_idle_ready(tmp_path: Path, monkeypatch):
    """UC-01 & TC-01: GUI loads, all 7 pages exist, dashboard shows Idle/Ready."""
    from src.gui.main_window import MainWindow

    _ensure_qapp()
    cfg, db, uid = _make_test_db(tmp_path)
    user = UserRepository(db).get_by_id(uid)
    monkeypatch.setattr(MainWindow, "_start_dai_listener", lambda self: None)
    monkeypatch.setattr(MainWindow, "_maybe_setup_wizard", lambda self: None)

    ctx = build_context(user, config=cfg, db=db)
    win = MainWindow(ctx)
    try:
        assert win.stack.count() == 7
        expected_pages = {
            "dashboard",
            "agent",
            "voice",
            "history",
            "workflows",
            "diagnostics",
            "settings",
        }
        assert set(win._nav_buttons.keys()) == expected_pages
        assert "idle/ready" in win.page_dashboard.status_label.text().lower()
        assert "idle/ready" in win.ready_chip.text().lower()
    finally:
        win.shutdown()
        win.close()
        db.close()
        reset_database_singleton()


def test_uc02_capture_voice_command_push_to_talk_vs_handsfree(tmp_path: Path, monkeypatch):
    """UC-02: Push-to-talk does not require wake word; hands-free idle requires wake word."""
    from src.gui.main_window import MainWindow

    _ensure_qapp()
    cfg, db, uid = _make_test_db(tmp_path)
    user = UserRepository(db).get_by_id(uid)
    monkeypatch.setattr(MainWindow, "_start_dai_listener", lambda self: None)
    monkeypatch.setattr(MainWindow, "_maybe_setup_wizard", lambda self: None)

    ctx = build_context(user, config=cfg, db=db)
    win = MainWindow(ctx)
    try:
        # Hands-free idle ignores speech without wake word
        dispatched = []
        monkeypatch.setattr(win, "_handle_dai_command", lambda t, alts=None: dispatched.append(t))
        win._dai_active = False
        win._dispatch_dai_final("open notepad")
        assert dispatched == []

        # Hands-free with wake word accepts command
        win._dispatch_dai_final("DAI open notepad")
        assert dispatched == ["open notepad"]
        assert win._dai_active is True

        # Push-to-talk transcription runs command directly without wake word
        ran = []
        monkeypatch.setattr(win, "_run_command", lambda t, **kw: ran.append((t, kw)))
        win._on_transcribed("open notepad")
        assert ran and ran[0][0] == "open notepad"
        assert ran[0][1].get("source") == "voice"
    finally:
        win.shutdown()
        win.close()
        db.close()
        reset_database_singleton()


def test_uc03_tc03_process_voice_logic_open_chrome():
    """UC-03 & TC-03: 'Open Chrome' -> open_app intent + plan extracted."""
    engine = NLPEngine()
    parsed = engine.parse("Open Chrome")
    assert parsed.intent == "open_app"
    assert parsed.entities.get("app") == "chrome"
    plan = CommandPlanner().plan(parsed, "Open Chrome")
    assert any(s.intent == "open_app" for s in plan.steps)


def test_tc02_ambiguous_unclear_command_warns_and_suggests(tmp_path: Path):
    """TC-02 & NFR-03: Ambiguous command returns 'Command not recognized. Please retry.' + suggestions."""
    cfg, db, uid = _make_test_db(tmp_path)
    pipeline = AutomationPipeline(cfg, db)
    res = pipeline.run_text_command("qwerty zxcvb blarg", user_id=uid)
    assert res["ok"] is False
    assert "Command not recognized. Please retry." in res["error"]
    assert res.get("suggestions")
    db.close()
    reset_database_singleton()


def test_uc04_tc04_detect_ui_elements_and_missing_element_logs_error(tmp_path: Path, monkeypatch):
    """UC-04 & TC-04: Hybrid Accessibility->OCR->Vision detects elements; missing button logs 'Element not found.'."""
    cfg, db, uid = _make_test_db(tmp_path)
    pipeline = AutomationPipeline(cfg, db)
    pipeline.automation.set_dry_run(False)

    # 1. Verify Accessibility priority over OCR when element is present
    fake_frame = np.zeros((200, 300, 3), dtype=np.uint8)
    monkeypatch.setattr(pipeline.vision, "capture_screen", lambda: fake_frame)
    monkeypatch.setattr(
        "src.agent.resolver.collect_a11y",
        lambda _r=None: [
            ScreenElement(
                id="a11y-1",
                type="button",
                text="Submit Order",
                x=40,
                y=50,
                width=120,
                height=32,
                confidence=0.95,
                source="ACCESSIBILITY",
            )
        ],
    )
    resolved = resolve_click_target("click submit order", pipeline.vision, fake_frame)
    assert resolved.element is not None
    assert resolved.method == "accessibility"

    # 2. Missing UI button -> graceful failure + Execution_log contains "Element not found"
    monkeypatch.setattr("src.agent.resolver.collect_a11y", lambda _r=None: [])
    monkeypatch.setattr(
        pipeline.vision,
        "ocr_preview",
        lambda _f=None: type("P", (), {"boxes": []})(),
    )
    monkeypatch.setattr(
        pipeline.vision,
        "locate",
        lambda *_a, **_k: DetectionResult(found=False),
    )
    pipeline.safety.max_retries = 1
    res = pipeline.run_text_command("click NonExistentPhantomButton", user_id=uid)
    assert res["ok"] is False
    assert "element not found" in (res.get("error") or "").lower()
    logs = ExecutionLogRepository(db).recent(user_id=uid, limit=5)
    assert logs and logs[0]["status"] == "Failed"
    assert "element not found" in (logs[0]["error_message"] or "").lower()

    db.close()
    reset_database_singleton()


def test_uc05_tc05_execute_automation_moves_and_clicks_mapped_coords(tmp_path: Path):
    """UC-05 & TC-05: AutomationEngine moves cursor to DPI-mapped coords and clicks."""
    cfg, db, _uid = _make_test_db(tmp_path)
    pipeline = AutomationPipeline(cfg, db)
    auto = pipeline.automation

    calls = []

    class FakePyAutoGUI:
        FAILSAFE = True
        PAUSE = 0.04

        @staticmethod
        def size():
            return (1920, 1080)

        @staticmethod
        def moveTo(x, y, duration=0.0):
            calls.append(("moveTo", x, y))

        @staticmethod
        def click(x=None, y=None, clicks=1, button="left", interval=0.0):
            calls.append(("click", x, y, clicks, button))

        @staticmethod
        def write(text, interval=0.0):
            calls.append(("write", text))

        @staticmethod
        def press(key):
            calls.append(("press", key))

        @staticmethod
        def scroll(units):
            calls.append(("scroll", units))

    auto._pyautogui = FakePyAutoGUI()
    auto.set_dry_run(False)
    auto.capture_region = {"left": 0, "top": 0, "width": 3840, "height": 2160}

    auto.move_to(200, 400)
    clicked = auto.click(200, 400, label="Login")
    assert ("moveTo", 200, 400) in calls
    # 2x DPI scale maps (200, 400) -> (100, 200)
    assert ("click", 100, 200, 1, "left") in calls
    assert clicked["x"] == 100 and clicked["y"] == 200

    auto.type_text("hello", paste=False)
    auto.press("enter")
    auto.scroll("down", 2)
    assert ("write", "hello") in calls
    assert ("press", "enter") in calls
    assert any(c[0] == "scroll" for c in calls)

    db.close()
    reset_database_singleton()


def test_uc06_run_multi_step_workflow_sequence(tmp_path: Path):
    """UC-06: Multi-step command executes steps in exact sequence."""
    cfg, db, uid = _make_test_db(tmp_path)
    pipeline = AutomationPipeline(cfg, db)
    pipeline.automation.set_dry_run(True)

    cmd = "open chrome then search weather then click first result"
    plan = pipeline.preview_plan(cmd)
    intents = [s.intent for s in plan.steps]
    assert intents.index("open_app") < intents.index("search_web") < intents.index("click_text")

    res = pipeline.run_text_command(cmd, user_id=uid)
    assert res["ok"] is True
    exec_intents = [a["intent"] for a in res["actions"] if "intent" in a]
    assert "open_app" in exec_intents
    assert "search_web" in exec_intents
    assert "click_text" in exec_intents

    db.close()
    reset_database_singleton()


def test_uc07_tc07_manage_saved_workflows_and_seeded_count(tmp_path: Path):
    """UC-07 & TC-07 & NFR-13/15: Save/record/edit/delete/run in SQLite, 10+ sample workflows, ownership enforced."""
    cfg, db, uid = _make_test_db(tmp_path)
    svc = WorkflowService(db)

    # Objective check: at least 10 seeded sample workflows
    seeded = svc.list_workflows(uid)
    assert len(seeded) >= 10, f"Expected >= 10 sample workflows, got {len(seeded)}"

    # Record live actions -> convert -> save to SQLite
    pipeline = AutomationPipeline(cfg, db)
    pipeline.automation.set_dry_run(True)
    pipeline.automation.start_recording()
    pipeline.run_text_command("open chatgpt", user_id=uid)
    pipeline.run_text_command("wait 1 second", user_id=uid)
    recorded = pipeline.automation.stop_recording()
    tasks = svc.tasks_from_action_history(recorded)
    assert tasks and tasks[0]["intent"] == "open_url"

    wid = svc.create_workflow(uid, "AI Chat Shortcut", tasks=tasks)
    loaded = svc.get_workflow(wid, user_id=uid)
    assert loaded is not None and loaded["name"] == "AI Chat Shortcut"

    # Ownership check (NFR-15)
    other_uid = UserRepository(db).create("intruder", "intruder@example.com", "secret123")
    with pytest.raises(PermissionError):
        svc.rename_workflow(wid, "Hacked", user_id=other_uid)
    with pytest.raises(PermissionError):
        svc.delete_workflow(wid, user_id=other_uid)

    # Rename, replay, delete as owner
    svc.rename_workflow(wid, "ChatGPT Quick Open", user_id=uid)
    replay = pipeline.run_workflow_by_name(uid, "ChatGPT Quick Open")
    assert replay["ok"] is True
    svc.delete_workflow(wid, user_id=uid)
    assert svc.get_workflow(wid, user_id=uid) is None

    db.close()
    reset_database_singleton()


def test_uc08_review_task_logs_and_dashboard_metrics(tmp_path: Path):
    """UC-08: Execution_log + Screen_capture and Dashboard metrics accuracy."""
    from src.gui.pages.dashboard_page import DashboardPage

    _ensure_qapp()
    cfg, db, uid = _make_test_db(tmp_path)
    pipeline = AutomationPipeline(cfg, db)
    pipeline.automation.set_dry_run(True)

    # 2 successes + 1 failure
    pipeline.run_text_command("open notepad", user_id=uid)
    pipeline.run_text_command("click Login", user_id=uid)
    pipeline.run_text_command("asdfghjkl", user_id=uid)

    stats = ExecutionLogRepository(db).stats(uid)
    assert stats["total"] == 3
    assert stats["success"] == 2
    assert stats["failed"] == 1
    assert stats["today"] == 3
    assert stats["success_rate"] == 66.7

    dash = DashboardPage()
    dash.update_stats(stats, dry_run=True)
    assert dash.m_total.value_label.text() == "3"
    assert dash.m_failed.value_label.text() == "1"
    assert dash.m_today.value_label.text() == "3"
    assert "66.7%" in dash.m_rate.value_label.text()

    logs = ExecutionLogRepository(db).recent(user_id=uid, limit=10)
    assert any(l["status"] == "Success" for l in logs)
    assert any(l["status"] == "Failed" for l in logs)
    # Click step saved a Screen_capture record
    captures = []
    for l in logs:
        captures.extend(pipeline.audit.captures.list_for_log(l["log_id"]))
    assert len(captures) >= 1

    db.close()
    reset_database_singleton()


def test_tc06_failure_logged_in_red_without_crash(tmp_path: Path, monkeypatch):
    """TC-06: Failed/timed-out command logs error in RED in LogsWidget without crashing."""
    from src.gui.main_window import MainWindow

    _ensure_qapp()
    cfg, db, uid = _make_test_db(tmp_path)
    user = UserRepository(db).get_by_id(uid)
    monkeypatch.setattr(MainWindow, "_start_dai_listener", lambda self: None)
    monkeypatch.setattr(MainWindow, "_maybe_setup_wizard", lambda self: None)

    ctx = build_context(user, config=cfg, db=db)
    win = MainWindow(ctx)
    try:
        win._on_command_done({"ok": False, "error": "Safety limit reached: timeout", "dry_run": True})
        doc = win.page_voice.console.console.document()
        last_block = doc.lastBlock().previous()
        assert "Safety limit reached" in last_block.text()
        it = last_block.begin()
        fmt = it.fragment().charFormat()
        color = fmt.foreground().color()
        # LogsWidget error color is #ff8f8a (strong red channel > green/blue)
        assert color.red() > 200 and color.red() > color.green()
    finally:
        win.shutdown()
        win.close()
        db.close()
        reset_database_singleton()


# =====================================================================
# PART B & E: REAL-WORLD SCENARIOS, VARIATIONS & BILINGUAL PHRASING
# =====================================================================


def test_real_world_scenarios_and_variations(tmp_path: Path):
    """Part B & E: Students, Freelancers, Office Staff, General commands, and Roman-Urdu."""
    engine = NLPEngine()

    # Students
    portal = engine.parse("open chrome and go to horizon.ucp.edu.pk")
    assert [s["intent"] for s in portal.steps] == ["open_app", "open_url"]
    assert "horizon.ucp.edu.pk" in portal.steps[1]["entities"]["url"]

    # Freelancers: known platforms from config/default.yaml
    sites = load_websites_map()
    for name in ("fiverr", "upwork", "gmail", "youtube", "github", "whatsapp web", "chatgpt"):
        assert name in sites
        p = engine.parse(f"open {name}")
        assert p.intent == "open_url", name
        assert p.entities.get("url") == sites[name]

    # Office staff: multi-field spoken form fill
    form = engine.parse("fill form name Ali email ali@example.com")
    assert form.intent == "fill_form"
    assert len(form.steps) == 2
    assert form.steps[0]["entities"]["field"] == "name"
    assert form.steps[0]["entities"]["text"].lower() == "ali"
    assert form.steps[1]["entities"]["field"] == "email"
    assert form.steps[1]["entities"]["text"].lower() == "ali@example.com"

    # Human-in-the-loop safety confirmation gate
    for risky in ("submit this form", "delete report.pdf", "pay $50 now"):
        confirm, prompt = must_confirm(risky)
        assert confirm is True and prompt

    # Command variations + site search + Roman-Urdu mixed phrasing
    assert engine.parse("launch chrome").intent == "open_app"
    assert engine.parse("start notepad").intent == "open_app"
    assert engine.parse("please open gmail").intent == "open_url"
    assert engine.parse("go to youtube").entities.get("url") == "https://www.youtube.com"
    gsearch = engine.parse("search for python on google")
    assert gsearch.intent == "search_web"
    assert gsearch.entities.get("query") == "python"
    yt = engine.parse("search youtube for python tutorials")
    assert yt.intent == "open_url"
    assert "youtube.com/results" in yt.entities.get("url", "")

    assert engine.parse("chrome kholo").intent == "open_app"
    assert engine.parse("notepad band karo").intent == "close_app"
    assert engine.parse("weather search karo").intent == "search_web"
    assert engine.parse("login par click karo").intent == "click_text"
    assert engine.parse("neeche scroll karo").entities.get("direction") == "down"


# =====================================================================
# PART D: NFR BENCHMARK (20 REALISTIC COMMANDS + 30-CMD STRESS + LATENCY)
# =====================================================================


def test_nfr_stress_latency_and_20_command_benchmark(tmp_path: Path):
    """NFR-01 (>=80% accuracy), NFR-02 (no crashes on 30 cmds), NFR-05 (parse+plan < 2s)."""
    cfg, db, uid = _make_test_db(tmp_path)
    pipeline = AutomationPipeline(cfg, db)
    pipeline.automation.set_dry_run(True)

    benchmark = [
        ("open chrome", "open_app"),
        ("launch notepad", "open_app"),
        ("open chatgpt", "open_url"),
        ("open gmail", "open_url"),
        ("open youtube", "open_url"),
        ("open github", "open_url"),
        ("open whatsapp web", "open_url"),
        ("open chatgpt image", "open_file"),
        ("open report.pdf", "open_file"),
        ("open folder Downloads", "open_file"),
        ("go to horizon.ucp.edu.pk", "open_url"),
        ("search for python automation", "search_web"),
        ("click Login", "click_text"),
        ("click button Submit", "click_button"),
        ("fill username with alice", "fill_form"),
        ("type hello world", "type_text"),
        ("scroll down 3", "scroll"),
        ("wait 1 second", "wait"),
        ("close chrome", "close_app"),
        ("run Morning Study Setup", "run_workflow"),
    ]
    assert len(benchmark) == 20

    hits = 0
    max_plan_s = 0.0
    for cmd, expected_intent in benchmark:
        t0 = time.perf_counter()
        plan = pipeline.preview_plan(cmd)
        dt = time.perf_counter() - t0
        max_plan_s = max(max_plan_s, dt)
        if plan.intent == expected_intent and not plan.needs_clarification:
            hits += 1

    accuracy = hits / len(benchmark)
    assert accuracy >= 0.80, f"Benchmark accuracy {accuracy:.0%} below 80%"
    assert max_plan_s < 2.0, f"NFR-05 violated: max parse+plan {max_plan_s:.2f}s >= 2.0s"

    # NFR-02: 30-command dry-run stress sequence without crashes
    stress_cmds = [cmd for cmd, _ in benchmark] + [
        "new tab",
        "switch tab",
        "close tab",
        "go back",
        "go forward",
        "refresh",
        "minimize window",
        "restore window",
        "press enter",
        "invalid unknown gibberish",
    ]
    assert len(stress_cmds) == 30
    for cmd in stress_cmds:
        res = pipeline.run_text_command(cmd, user_id=uid)
        assert isinstance(res, dict) and "ok" in res

    db.close()
    reset_database_singleton()
