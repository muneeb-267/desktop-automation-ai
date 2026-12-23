# Automate AI — System Capabilities & Feature Inventory

**Project:** Automate AI (AI Desktop Automation) · **Group ID:** `S26CS089`  
**Version:** `0.4.0-fyp`

This document gives an honest, code-verified inventory of what **Automate AI** can do today, organized by category, distinguishing:
1. Features specified in the **Phase 1 SRS / Phase 2 SDS / Phase 3 SDS**,
2. Extra capabilities implemented beyond the specification documents, and
3. Current limitations / gaps that are not yet implemented.

---

## 1. Applications & Website Launching (`open` / `launch` / `start`)

Resolution priority for `"open <name>"` (`src/nlp/engine.py`, `src/automation/engine.py`, `config/default.yaml`):
1. **Known Websites Map (`config/default.yaml` → `websites`):** Maps friendly web app names directly to URLs (`open_url`) instead of searching local files.
2. **Installed Desktop Applications (`_APP_ALIASES` + `find_installed_app`):** Checks built-in app aliases, `PATH` executables (`shutil.which`), Windows App Paths registry, and Windows Start Menu `.lnk`/`.exe` shortcuts (`open_app`).
3. **Explicit Files / Folders (`open_file`):** Triggers **only** when the user includes an explicit file/folder keyword (`file`, `image`, `photo`, `picture`, `pic`, `document`, `folder`, `directory`) or a file extension (`.pdf`, `.docx`, `.png`, `.txt`, etc.).
4. **Clarify Instead of Guessing:** Unmatched plain `"open <name>"` commands return `unknown` (`unresolved_open`) with clarification options (`Search Google for <name>`, `Open <name> file`, `Open <name> image`, `Open <name> folder`).

**Example commands:**
- `"open chatgpt"` → opens `https://chatgpt.com`
- `"open gmail"`, `"open youtube"`, `"open github"`, `"open whatsapp web"`, `"open fiverr"`, `"open upwork"`
- `"open notepad"`, `"launch chrome"`, `"start calculator"`, `"open vscode"`
- `"close chrome"`, `"quit notepad"`, `"close this window"` (includes self-close guard for Automate AI), `"minimize window"`, `"restore window"`

---

## 2. Browser Navigation & Web Search

| Capability | Documented in Phase 1–3? | Status | Example Commands |
|---|---|---|---|
| Open explicit URLs / domains | Phase 1–3 (via browser) | Implemented | `"go to horizon.ucp.edu.pk"`, `"visit chatgpt.com"` |
| Google web search | Phase 1–3 | Implemented | `"search weather"`, `"search for python on google"`, `"google latest AI news"` |
| Site-targeted search *(extra)* | Beyond docs | Implemented | `"search youtube for python tutorials"`, `"search github for fastapi"` |
| Tab & history shortcuts | Partial (browser control) | Implemented | `"new tab"`, `"close tab"`, `"switch tab"`, `"previous tab"`, `"go back"`, `"go forward"`, `"refresh"` |
| Ranked Google result click *(extra)* | Beyond docs | Implemented | `"click the first result"`, `"open the second link"`, `"search ucp portal and click"` |
| Chrome Accessibility + DevTools attach *(extra)* | Beyond docs | Implemented | Launches Chrome with `--force-renderer-accessibility --remote-debugging-port=9222` |

---

## 3. File & Folder Management

| Capability | Documented in Phase 1–3? | Status | Example Commands |
|---|---|---|---|
| Open file or folder explicitly | Phase 1–3 | Implemented | `"open file phase2 doc"`, `"open chatgpt image"`, `"open folder Downloads"`, `"open report.pdf"` |
| Copy file / folder | Phase 1–3 (office/freelancer) | Implemented | `"copy file report to Desktop"`, `"copy file notes.txt and paste it to Documents"` |
| Move file / folder | Phase 1–3 | Implemented | `"move file notes.txt to Downloads"` |
| Direct file rename / export inside third-party apps (e.g. Adobe Premiere/Photoshop export) | Mentioned for Freelancers | **Not built-in** | Must be recorded/executed as UI clicks + keystrokes (`Ctrl+S` / `Ctrl+Shift+S`) |

---

## 4. Screen Understanding & Hybrid UI Clicking

| Capability | Documented in Phase 1–3? | Status | Example Commands |
|---|---|---|---|
| OpenCV template matching | Phase 2/3 SDS | Implemented (`assets/templates/*.png`) | `"click button Login"`, `"click Cancel"` |
| Tesseract OCR text detection | Phase 2/3 SDS | Implemented (multi-scale + preprocessing) | `"click Submit"`, `"click Login with Microsoft"` |
| Windows UI Automation (Accessibility tree) *(extra)* | Beyond docs | Implemented (`pywinauto`, soft-imported) | Automatically tried **before** OCR/Vision |
| Semantic click synonyms *(extra)* | Beyond docs | Implemented (`src/agent/semantic.py`) | `"click Microsoft"` matches `"login With Microsoft"` |
| Post-click `PAGE_CHANGED` verification + retry *(extra)* | Beyond docs | Implemented (`src/agent/verify.py`) | Checks pixel diff, window title, and Chrome URL |
| On-screen highlight overlay *(extra)* | Beyond docs | Implemented (`HighlightOverlay`) | Boxes matched candidate before clicking |

---

## 5. Typing, Dictation & Form Filling

| Capability | Documented in Phase 1–3? | Status | Example Commands |
|---|---|---|---|
| Type text (clipboard paste + char fallback) | Phase 1–3 | Implemented | `"type hello world"`, `"say good morning"` |
| Single-field form fill | Phase 1–3 | Implemented | `"fill username with alice"` |
| Multi-field form fill *(extra)* | Beyond docs | Implemented | `"fill form name Ali email ali@example.com"` |
| Key press & hotkeys | Phase 1–3 | Implemented | `"press enter"`, `"press escape"`, `"press ctrl+s"` |
| Scroll (up/down/left/right) | Phase 1–3 | Implemented | `"scroll down 5"`, `"scroll a little up"` |
| Wait / delay step | Phase 2/3 SDS | Implemented | `"wait 2 seconds"` |
| Secure secret prompt (`needs_secret`) *(extra)* | Beyond docs | Implemented (`src/agent/sensitive.py`) | `"type my password"` prompts masked input without logging |

---

## 6. Workflows & Multi-Step Automation

| Capability | Documented in Phase 1–3? | Status | Example Commands |
|---|---|---|---|
| Save, edit, delete, and replay workflows in SQLite | Phase 1–3 (`UC-07`, `TC-07`) | Implemented (`WorkflowService`) | `"run Morning Study Setup"`, `"run workflow Open Notepad Demo"` |
| Live action recording (`● Record steps`) | Phase 1–3 | Implemented (`AutomationEngine.start_recording`) | Record voice/typed steps → `Save as workflow` |
| 10+ pre-seeded sample workflows | Phase 3 SDS objective (`>= 10`) | Implemented (**12** starter workflows) | Seeded per user in `src/db/database.py` |
| Compound commands (`then` / `and`) *(extra)* | Beyond docs | Implemented | `"open chrome then search weather then click first result"` |
| `"Explain plan"` preview *(extra)* | Beyond docs | Implemented (`CommandPlanner`) | Preview steps, confidence, and estimated duration before running |
| Fuzzy workflow-name matching *(extra)* | Beyond docs | Implemented (`WorkflowService.find_by_name`) | `"run study setup"` matches `"Morning Study Setup"` |
| Roman-Urdu / mixed command phrasing *(extra)* | Beyond docs | Implemented (`_normalize_bilingual`) | `"chrome kholo"`, `"notepad band karo"`, `"login par click karo"`, `"neeche scroll karo"` |

---

## 7. Voice, Wake Word & Speech-to-Text (`src/speech/`)

| Capability | Documented in Phase 1–3? | Status | Notes |
|---|---|---|---|
| Push-to-talk (`Ctrl+Space` or **Speak** button) | Phase 1–3 (`UC-02`) | Implemented | Single-utterance capture; **wake word not required** |
| Hands-free continuous overlay (`DAI` / `AI`) *(extra)* | Beyond docs | Implemented (`DaiChromeThread` / `DaiMicThread`) | Requires wake word when idle (`wake_word_required: true`), returns to idle after `6.0s` (`active_timeout_seconds`) |
| Custom agent/wake name *(extra)* | Beyond docs | Implemented (`SettingsPage`) | Configurable (default `"AI"`, `"DAI"` always accepted as backup) |
| Multiple STT backends *(extra)* | Docs specify Microphone API + SpeechRecognition | Implemented | 1) Chrome Web Speech bridge, 2) Offline Vosk, 3) Microphone + OpenAI Whisper / Gemini / Google Web Speech |
| Multi-turn speech finalizer *(extra)* | Beyond docs | Implemented (`SpeechFinalizer`) | Joins split final phrases before executing |

---

## 8. Safety, Security & Logging (`src/automation/safety.py`, `src/db/`, `src/logging_audit/`)

- **Dry-run mode** (`dry_run` toggle in Settings): simulates actions without moving the mouse or typing.
- **PyAutoGUI Fail-safe corner** (`failsafe: true`) and **Emergency Stop** (`Ctrl+Shift+Esc` / **STOP** button / `"AI stop"`).
- **Execution bounds (`SafetyPolicy`):** `max_actions` (30), `max_seconds` (60s), `max_retries` (3), and forced inter-action delays.
- **Human-in-the-loop confirmation (`safety_gate.must_confirm`):** Requires confirmation before `submit`, `delete`/`format`/`wipe`, or `payment` actions.
- **Data protection (`NFR-13`, `NFR-15`):** Local SQLite storage (`8` ERD tables), salted `bcrypt` password hashing, and per-user ownership checks on workflow read/rename/edit/delete/run.
- **Audit & Diagnostics (`UC-08`):** `Execution_log` + annotated `Screen_capture` images, Dashboard KPI metrics + 7-day trend chart, red error logs in `LogsWidget`, and a **Diagnostics** page (`probe_all` + live hardware test buttons).

---

## 9. What It Cannot Do Yet (Known Gaps)

1. **Pre-configured university/freelance credentials or portal-specific scraping:** Portal tasks (checking attendance, downloading slides, uploading assignments, Fiverr/Upwork actions) rely on generic Chrome + UIA/OCR clicks and manual/recorded workflows rather than dedicated site APIs or hardcoded selectors.
2. **True multi-monitor / background-window clicking:** `VisionEngine` captures a single configured monitor (`capture_monitor`) and PyAutoGUI acts on the active foreground desktop.
3. **CAPTCHA / MFA / biometric gates:** Cannot bypass CAPTCHAs, 2FA prompts, or OS UAC elevation dialogs.
4. **Native in-app file export/rename wizards:** Complex editing workflows (e.g., Adobe Suite export dialogs) require user-recorded step sequences or explicit mouse/keyboard steps.
5. **Real-time audio noise cancellation beyond ambient calibration:** Relies on STT engine thresholds and `SpeechRecognition.adjust_for_ambient_noise` (no custom DSP denoiser).
6. **Headless / non-Windows UIA:** Windows UI Automation (`pywinauto`) is Windows-only; Linux/macOS fall back to OCR + OpenCV template matching.
7. **HTTP REST API server:** Phase 2 SDS Section 6 sketches conceptual `/api/...` endpoints, whereas the implemented 3-tier desktop app executes all layers locally in-process via `AutomationPipeline` (no local REST server is exposed).

---

## 10. Modularity Guide — Adding a New Intent in 5 Steps (`NFR-16`)

1. **Classify the intent** in `NLPEngine._classify_intent` (`src/nlp/engine.py`) and return `(intent_name, confidence)`.
2. **Extract entities** for `intent_name` in `NLPEngine._extract_entities` (`src/nlp/engine.py`).
3. **Add plan formatting & duration** in `_title_for` and `_estimate` (`src/nlp/planner.py`, and optionally `intent_to_action` in `src/agent/actions.py`).
4. **Implement execution** in `AutomationEngine` (`src/automation/engine.py`) and dispatch `if intent == "<intent_name>":` in `AutomationPipeline._execute_step` (`src/pipeline.py`) + `WorkflowService.task_to_step` (`src/workflows/service.py`) if replayable in workflows.
5. **Add unit & pipeline tests** in `tests/test_nlp.py` and `tests/test_pipeline.py` (using dry-run mode) and run `pytest -q`.
