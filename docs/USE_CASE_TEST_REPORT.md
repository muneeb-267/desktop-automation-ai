# Automate AI — Use-Case, Scenario & Requirement Audit Report

**Project:** Automate AI (AI Desktop Automation) · **Group ID:** `S26CS089`  
**Audit Baseline Documents:** Phase 1 SRS (`v1.0`), Phase 2 SDS (`v1`), Phase 3 SDS (`v0.4`)

---

## 1. Use Cases, Test Cases & Scenario Matrix

| ID | Scenario | Command used | Result PASS/PARTIAL/FAIL | Auto or Manual | Notes |
|---|---|---|---|---|---|
| UC-01 | Access System Interface | App launch (`MainWindow`) | PASS | Auto | Verified 7 pages (`dashboard`, `agent`, `voice`, `history`, `workflows`, `diagnostics`, `settings`) and `● Idle/Ready` label in `test_uc01_tc01_access_system_interface_idle_ready`. |
| UC-02 | Capture Voice Command (Push-to-Talk & Hands-Free) | `Ctrl+Space` / Speak button vs `"DAI open notepad"` | PASS (Auto) / Needs manual test (live mic) | Both | Auto verified wake-word enforcement vs push-to-talk routing in `test_uc02_capture_voice_command_push_to_talk_vs_handsfree`; real Chrome/Vosk mic capture requires manual check. |
| UC-03 | Process Voice Logic (STT → NLP) | `"Open Chrome"` | PASS (NLP) / Needs manual test (live STT) | Both | `NLPEngine` + `CommandPlanner` verified in `test_uc03_tc03_process_voice_logic_open_chrome`; live audio transcription needs manual check. |
| UC-04 | Detect UI Elements | `"click submit order"` / `"click NonExistentPhantomButton"` | PASS (Auto) / Needs manual test (live OCR) | Both | Accessibility → OCR → Vision priority & `"Element not found"` graceful failure verified in `test_uc04_tc04_detect_ui_elements_and_missing_element_logs_error`; live screen OCR requires manual check. |
| UC-05 | Execute Automation (Cursor, Click, Type, Scroll, Keys) | `move_to(200,400)`, `click`, `type_text`, `press`, `scroll` | PASS (Mocked) / Needs manual test (live OS) | Both | DPI-mapped cursor move + click + keyboard + scroll verified with mocked `pyautogui` in `test_uc05_tc05_execute_automation_moves_and_clicks_mapped_coords`. |
| UC-06 | Run Multi-Step Workflow | `"open chrome then search weather then click first result"` | PASS | Auto | Verified sequential execution (`open_app` → `search_web` → `click_text`) in dry-run (`test_uc06_run_multi_step_workflow_sequence`). |
| UC-07 | Manage Saved Workflows | Record + create + rename + replay + delete + ownership | PASS | Auto | 12 starter workflows seeded (`>= 10`), SQLite persistence and `PermissionError` ownership checks verified in `test_uc07_tc07_manage_saved_workflows_and_seeded_count`. |
| UC-08 | Review Task Logs & Dashboard Metrics | `"open notepad"`, `"click Login"`, `"asdfghjkl"` | PASS | Auto | Verified `Execution_log`, `Screen_capture`, and `DashboardPage` KPIs (`total`, `success_rate`, `failed`, `today`, `avg_ms`) in `test_uc08_review_task_logs_and_dashboard_metrics`. |
| TC-01 | App launch → Dashboard `"Idle/Ready"` status | Launch `MainWindow` | PASS | Auto | `DashboardPage.status_label` and sidebar `ready_chip` show `● Idle/Ready`. |
| TC-02 | Ambiguous/unclear command warning + suggestions | `"qwerty zxcvb blarg"` | PASS | Auto | Returns `"Command not recognized. Please retry."` + suggestions (`test_tc02_ambiguous_unclear_command_warns_and_suggests`). |
| TC-03 | `"Open Chrome"` → `open_app` intent | `"Open Chrome"` | PASS | Auto | Extracts `intent="open_app"`, `app="chrome"` (`test_uc03_tc03_process_voice_logic_open_chrome`). |
| TC-04 | Missing UI button → graceful fail & log `"Element not found."` | `"click NonExistentPhantomButton"` | PASS | Auto | Fails gracefully and records `"Element not found"` in `Execution_log` (`test_uc04_tc04_detect_ui_elements_and_missing_element_logs_error`). |
| TC-05 | Click step moves cursor to mapped coords and clicks | `auto.click(200, 400)` | PASS | Auto | Verified 2x DPI scaling `(200,400) → (100,200)` click in `test_uc05_tc05_execute_automation_moves_and_clicks_mapped_coords`. |
| TC-06 | Failure / timeout caught & shown in red without crash | `"Safety limit reached: timeout"` | PASS | Auto | Verified red `#ff8f8a` formatting in `LogsWidget` with no crash (`test_tc06_failure_logged_in_red_without_crash`). |
| TC-07 | `"Save Workflow"` writes steps to SQLite | `create_workflow` + `get_workflow` | PASS | Auto | Verified SQLite persistence and task roundtrip (`test_uc07_tc07_manage_saved_workflows_and_seeded_count`). |
| STU-01 | Student: open portal URL in Chrome | `"open chrome and go to horizon.ucp.edu.pk"` | PASS (Plan/Dry-run) / Needs manual test (live) | Both | Splits into `open_app("chrome")` + `open_url("https://horizon.ucp.edu.pk")`. |
| STU-02 | Student: portal login with secret prompt | `"type my password"` + `"University Portal Login"` | PASS (Secret gate) / Needs manual test (live portal) | Both | Placeholder password triggers `needs_secret=True` masked prompt without logging; portal login flow relies on live UIA/OCR or recorded workflow. |
| STU-03 | Student: attendance / slides / assignment upload | Recorded workflow + UI clicks + `open_file` | PARTIAL | Manual | No built-in university portal scraper; requires recording/running generic clicks and file selection on the live portal. |
| FRL-01 | Freelancer: open web platforms | `"open fiverr"`, `"open upwork"`, `"open gmail"`, `"open youtube"`, `"open github"`, `"open whatsapp web"`, `"open chatgpt"` | PASS | Auto | All resolve via `config/default.yaml` `websites` map to `open_url` (`test_real_world_scenarios_and_variations`). |
| FRL-02 | Freelancer: record once & replay + copy/move files | `start_recording`, `"copy file report to Desktop"`, `"move file notes.txt to Downloads"` | PASS (Auto) / Needs manual test (Adobe export) | Both | Recording, replay, copy, and move work; app-specific export/rename dialogs require recorded clicks/hotkeys. |
| OFF-01 | Office staff: multi-field spoken form fill | `"fill form name Ali email ali@example.com"` | PASS | Auto | Parsed into 2 sequential `fill_form` steps (`test_real_world_scenarios_and_variations`). |
| OFF-02 | Office staff: Excel/Word/Notepad + file/folder open + HITL confirm | `"open notepad"`, `"open folder Downloads"`, `"submit this form"`, `"delete report.pdf"`, `"pay $50 now"` | PASS | Auto | Apps, explicit files/folders, and `must_confirm` safety gate verified. |
| GEN-01 | General commands & Roman-Urdu/mixed variations | `"launch chrome"`, `"chrome kholo"`, `"notepad band karo"`, `"weather search karo"`, `"login par click karo"`, `"neeche scroll karo"` | PASS | Auto | Verified in `test_real_world_scenarios_and_variations` and `test_nfr_stress_latency_and_20_command_benchmark`. |

---

## 2. Non-Functional Requirements & Benchmark Results

| Requirement | Verification Method | Observed Result | Status |
|---|---|---|---|
| **NFR-01** (`>= 80%` accuracy) | 20-command realistic benchmark (`CommandPlanner` + `NLPEngine`) | **20/20 (100.0%)** correct intent + non-clarification plan | PASS |
| **NFR-02** (No crashes under normal use) | 30 mixed commands in dry-run stress loop | **30/30** completed cleanly in **65.07 s** with zero crashes | PASS |
| **NFR-03** (Graceful error on invalid command) | `"qwerty zxcvb blarg"` + `test_pipeline.py::test_unknown_command` | Returns `"Command not recognized. Please retry."` + suggestions | PASS |
| **NFR-05** (Processing starts within 2–3s) | Parse + plan timing across 20 commands | **avg = 0.71 ms**, **max = 6.67 ms** (well under 2000 ms) | PASS |
| **NFR-09..12** (Simple GUI, no-code, voice) | 7-page PyQt5 UI + `Explain plan` + Push-to-Talk & Wake Word | Verified GUI pages and voice dispatch | PASS (Auto) / Manual check for live UX |
| **NFR-13** (Local SQLite storage) | 8 ERD tables in `src/db/schema.sql` | Verified CRUD across `User`, `Workflow`, `Task`, `NLP_Command`, `Execution_log`, `Screen_capture` | PASS |
| **NFR-15** (Data protection & ownership) | Salted `bcrypt` hashing + `user_id` ownership checks in `WorkflowService` | `PermissionError` raised on cross-user rename/delete/save | PASS |
| **NFR-16** (Modularity) | Separated `speech/`, `nlp/`, `agent/`, `vision/`, `automation/`, `workflows/`, `db/`, `gui/` | Documented 5-step intent addition guide in `docs/CAPABILITIES.md` | PASS |
| **Safety Design** | `SafetyPolicy`, `failsafe`, `Ctrl+Shift+Esc`, `must_confirm` | `max_actions=30`, `max_seconds=60`, `max_retries=3`, payment/delete/submit confirmation gate | PASS |
| **30% Time Reduction** | Not measured with live human user study in automated tests | Cannot be claimed via `pytest`; requires timed manual comparison | NEEDS MANUAL TEST |

---

## 3. Automated Suite Summary

- **Baseline before audit:** `147 passed` (after wake-word + `"open chatgpt"` fixes; `126 passed` prior to those fixes)
- **After full audit & fixes (`.\.venv\Scripts\python.exe -m pytest -q`):** **`159 passed, 26 warnings in 155.17s`**
- **Audit test module:** `tests/test_audit_use_cases.py` (covers `UC-01..UC-08`, `TC-01..TC-07`, real-world user scenarios, command variations, bilingual phrasing, NFRs, and 20-command benchmark)
