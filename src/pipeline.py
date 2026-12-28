"""End-to-end command execution: NLP → Vision → Automation → Audit."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.automation.engine import AutomationEngine
from src.automation.safety import SafetyLimitError, SafetyPolicy
from src.db.database import Database
from src.db.repositories import NLPCommandRepository, UserConfRepository
from src.logging_audit.service import AuditService
from src.nlp.engine import NLPEngine, ParsedCommand
from src.nlp.planner import ActionPlan, CommandPlanner, PlanStep
from src.agent.analyzer import ScreenAnalyzer
from src.agent.browser import apply_browser
from src.agent.logs import agent_log
from src.agent.resolver import resolve_click_target, visible_loginish
from src.agent.semantic import expand_click_query
from src.agent.sensitive import HIDDEN, hide_values, history_line_for_type, is_sensitive_request
from src.agent.verify import click_succeeded, page_snapshot
from src.vision.engine import VisionEngine
from src.vision.search_result import (
    FIRST_RESULT_ELEMENT,
    is_first_result_phrase,
    parse_result_index,
)
from src.workflows.service import WorkflowService


_FILE_NAME_RE = re.compile(r"\.\s?(?:pdf|docx?|pptx?|xlsx?|csv|zip|rar|txt|png|jpe?g|py|ipynb)\b", re.I)


def _bare_file_name(text: str, words: set) -> str:
    """'13 PDC project.pdf' -> 'pdc project pdf' (row numbers and stray letters removed)."""
    parts = re.findall(r"[a-z0-9]+", text.lower())
    while parts and parts[0] not in words and (parts[0].isdigit() or len(parts[0]) <= 3):
        parts.pop(0)
    return " ".join(parts)


def _downloads_now() -> set:
    """Files in the Downloads folder (name and time, so a repeated download counts too)."""
    folder = Path.home() / "Downloads"
    try:
        return {(f.name, f.stat().st_mtime) for f in folder.iterdir() if f.is_file()}
    except OSError:
        return set()


class AutomationPipeline:
    def __init__(
        self,
        config: Dict[str, Any],
        db: Database,
        *,
        nlp: Optional[NLPEngine] = None,
        vision: Optional[VisionEngine] = None,
        automation: Optional[AutomationEngine] = None,
        workflows: Optional[WorkflowService] = None,
        audit: Optional[AuditService] = None,
    ) -> None:
        self.config = config
        self.db = db
        nlp_cfg = config.get("nlp", {})
        self.nlp = nlp or NLPEngine(
            nlp_cfg.get("spacy_model", "en_core_web_sm"),
            min_confidence=float(nlp_cfg.get("min_confidence", 0.45)),
            websites=config.get("websites"),
        )
        self.vision = vision or VisionEngine(config)
        self.automation = automation or AutomationEngine(config)
        self.workflows = workflows or WorkflowService(db)
        self.audit = audit or AuditService(db)
        self.nlp_repo = NLPCommandRepository(db)
        self.conf_repo = UserConfRepository(db)
        self.planner = CommandPlanner(
            mode=str((config.get("nlp") or {}).get("mode", "local")),
            min_confidence=float(nlp_cfg.get("min_confidence", 0.45)),
        )
        self.safety = SafetyPolicy.from_config(config)
        self._stop_requested = False
        self._stop_reason = ""
        self.last_frame = None
        self.last_boxes: List[Dict[str, Any]] = []
        self.last_plan: Optional[Dict[str, Any]] = None
        self.last_capture_path = ""
        self.store_history = True
        self.automation.should_stop = lambda: self._stop_requested

    def request_stop(self, reason: str = "User requested emergency stop.") -> None:
        self._stop_requested = True
        self._stop_reason = reason

    def apply_user_settings(self, user_id: int) -> None:
        conf = self.conf_repo.get_map(user_id)
        if not conf:
            return
        self.automation.set_dry_run(str(conf.get("dry_run", "0")) in ("1", "true", "True"))
        self.automation.failsafe = str(conf.get("failsafe", "1")) in ("1", "true", "True")
        self.automation.pause_seconds = float(conf.get("pause_seconds", 0.04))
        if self.automation._pyautogui is not None:
            self.automation._pyautogui.PAUSE = self.automation.pause_seconds
            self.automation._pyautogui.FAILSAFE = self.automation.failsafe
        mode = str(conf.get("ai_mode") or self.config.get("nlp", {}).get("mode") or "local")
        self.planner.mode = "enhanced" if mode in ("enhanced", "cloud", "ai") else "local"
        self.planner.min_confidence = float(
            conf.get("min_confidence", self.config.get("nlp", {}).get("min_confidence", 0.45))
        )
        self.safety = SafetyPolicy.from_config(self.config, conf)
        self.store_history = str(conf.get("store_history", "1")) in ("1", "true", "True")
        self.vision.store_captures = str(conf.get("store_screenshots", "1")) in ("1", "true", "True")

    def _parse(self, text: str) -> ParsedCommand:
        parsed = self.nlp.parse(text)
        if parsed.intent == "unknown" and self.planner.mode == "enhanced":
            corrected = self.nlp.correct_spelling(text)
            if corrected:
                retry = self.nlp.parse(corrected)
                if retry.intent != "unknown":
                    return retry
        return parsed

    @staticmethod
    def _secrets(steps: List[Dict[str, Any]]) -> List[str]:
        """Values typed into password-like fields; these must never reach the database."""
        found = []
        for step in steps or []:
            ent = step.get("entities") or {}
            value = str(ent.get("text") or "").strip()
            if value and (
                is_sensitive_request(str(ent.get("field") or "")) or is_sensitive_request(value)
            ):
                found.append(value)
        return found

    def preview_plan(self, text: str, *, source: str = "text") -> ActionPlan:
        parsed = self._parse(text)
        return self.planner.plan(parsed, parsed.raw_text or text)

    def _ensure_live_automation(self, intents: Optional[List[str]] = None) -> None:
        """Require PyAutoGUI only for mouse/keyboard steps (not browser URL launches)."""
        if self.automation.dry_run:
            return
        needs_mouse = {
            "click_text",
            "click_button",
            "fill_form",
            "type_text",
            "press_key",
            "scroll",
            "wait",
            "download_file",
        }
        required = any(i in needs_mouse for i in (intents or []))
        if not required:
            return
        if not self.automation.mouse_ready:
            detail = getattr(self.automation, "_pyautogui_error", "") or "import failed"
            raise RuntimeError(
                "PyAutoGUI is unavailable for mouse/keyboard actions "
                f"({detail}). On Linux install: sudo apt-get install -y python3-tk. "
                "Or enable dry-run in Settings."
            )

    def run_text_command(
        self,
        text: str,
        *,
        user_id: Optional[int] = None,
        source: str = "text",
        status_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        self._stop_requested = False
        self._stop_reason = ""
        self._status_cb = status_cb or (lambda _m: None)
        started = time.perf_counter()
        emit = self._status_cb

        emit("AI planner: understanding your goal…")
        parsed = self._parse(text)
        unresolved = str((parsed.entities or {}).get("unresolved_open") or "").strip()
        plan = self.planner.plan(parsed, parsed.raw_text or text)
        self.last_plan = plan.to_dict()
        emit(
            f"Plan ready · {plan.summary} · confidence {int(plan.confidence * 100)}% · "
            f"~{plan.estimated_s:.0f}s"
        )

        secrets = self._secrets(parsed.steps)
        command_id = None
        if self.store_history:
            command_id = self.nlp_repo.create(
                raw_text=hide_values(text, secrets),
                parsed_intent=parsed.intent,
                entities=hide_values(
                    {**(parsed.entities or {}), "plan": [s.title for s in plan.steps]}, secrets
                ),
                confidence=parsed.confidence,
                source=source,
                user_id=user_id,
            )

        unclear = [
            str((s.get("entities") or {}).get("unrecognized") or "")
            for s in parsed.steps
            if s.get("intent") == "unknown"
        ]
        if HIDDEN in text:
            msg = "Passwords are not kept in the history. Please type the command again."
            emit(msg)
            return {"ok": False, "error": msg, "parsed": parsed.to_dict(), "plan": plan.to_dict(),
                    "command_id": command_id}
        if plan.needs_clarification and (parsed.intent == "unknown" or unclear):
            duration = int((time.perf_counter() - started) * 1000)
            hints = " · ".join(plan.suggestions[:4]) or "Open Chrome · Click Login"
            if unresolved:
                msg = (
                    f"Command not recognized. Please retry. "
                    f"I wasn't sure whether “{unresolved}” is a website, app, or file.\n"
                    f"Did you mean: {hints}"
                )
            elif parsed.intent != "unknown":
                msg = (
                    f"I did not understand “{', '.join(unclear)}”, so I did not start. "
                    "Please rephrase that part."
                )
            else:
                msg = (
                    "Command not recognized. Please retry.\n"
                    f"You said: “{text}”\n"
                    f"Maybe you meant: {hints}"
                )
            log_id = self.audit.log_execution(
                status="Failed",
                duration_ms=duration,
                error_message=msg,
                details=self._log_details({"parsed": parsed.to_dict(), "plan": plan.to_dict()}, secrets),
                user_id=user_id,
                command_id=command_id,
            )
            emit(msg)
            return {
                "ok": False,
                "needs_clarification": True,
                "parsed": parsed.to_dict(),
                "plan": plan.to_dict(),
                "suggestions": plan.suggestions,
                "command_id": command_id,
                "log_id": log_id,
                "error": msg,
            }

        # Special: run named workflow
        if parsed.intent == "run_workflow" and user_id is not None:
            return self.run_workflow_by_name(
                user_id,
                parsed.entities.get("workflow", ""),
                command_id=command_id,
                status_cb=status_cb,
            )

        actions_done: List[Dict[str, Any]] = []
        captures: List[str] = []
        error: Optional[str] = None
        completed = 0

        try:
            self._ensure_live_automation(plan.executable_intents())
            before = None
            action_count = 0
            for step in plan.steps:
                elapsed = time.perf_counter() - started
                self.safety.check_time(elapsed)
                if self._stop_requested:
                    error = self._stop_reason or "Stopped by user"
                    break
                emit(f"● {step.title}")
                step.status = "running"
                if step.kind == "inspect":
                    result = self._inspect_screen(str((step.entities or {}).get("element") or ""))
                    actions_done.append(result)
                    if result.get("capture_path"):
                        captures.append(result["capture_path"])
                    if result.get("boxes") is not None:
                        self.last_boxes = result.get("boxes") or []
                    step.status = "done"
                    emit(f"✓ {step.title}")
                    continue
                if step.kind == "verify":
                    after = self.vision.capture_screen()
                    check = self.vision.frame_changed(before, after)
                    result = {"intent": "verify_screen", "verification": check}
                    actions_done.append(result)
                    if self.safety.verify_change and not check.get("changed") and not self.automation.dry_run:
                        emit("⚠ Screen did not change — retrying last action is up to the next step")
                    step.status = "done" if check.get("changed") or self.automation.dry_run else "done"
                    emit(f"✓ {step.title}" if check.get("changed") or self.automation.dry_run else f"⚠ {step.title}")
                    before = after
                    continue

                action_count += 1
                self.safety.check_actions(action_count)
                before = self.vision.last_frame if step.intent in ("click_text", "click_button") else before
                result = self._execute_step_with_retry(
                    {"intent": step.intent, "entities": step.entities},
                    user_id=user_id,
                )
                actions_done.append(result)
                if result.get("needs_confirm") or result.get("needs_secret"):
                    emit(result.get("confirm_prompt") or "Need a confirmation before I continue.")
                    return {
                        "ok": False,
                        "needs_confirm": bool(result.get("needs_confirm")),
                        "needs_secret": bool(result.get("needs_secret")),
                        "confirm_prompt": result.get("confirm_prompt") or "",
                        "candidates": result.get("candidates") or [],
                        "parsed": parsed.to_dict(),
                        "plan": plan.to_dict(),
                        "actions": actions_done,
                        "command_id": command_id,
                        "error": result.get("confirm_prompt") or "Need confirmation",
                        "boxes": result.get("boxes") or self.last_boxes,
                    }
                completed += 1
                if result.get("capture_path"):
                    captures.append(result["capture_path"])
                    self.last_capture_path = result["capture_path"]
                if result.get("boxes") is not None:
                    self.last_boxes = result.get("boxes") or []
                if self.vision.last_frame is not None:
                    self.last_frame = self.vision.last_frame
                failed = self._step_failure(result)
                if failed:
                    completed -= 1
                    step.status = "failed"
                    error = failed
                    break
                step.status = "done"
                emit(f"✓ {step.title}")
                if self._stop_requested:
                    error = self._stop_reason or "Stopped by user"
                    break
        except SafetyLimitError as exc:
            error = str(exc)
        except Exception as exc:
            error = str(exc)

        duration = int((time.perf_counter() - started) * 1000)
        status = "Failed" if error else "Success"
        if error and ("Stopped" in error or "emergency" in error.lower()):
            status = "Exception"
        remaining = max(0, len(plan.steps) - completed)
        log_id = self.audit.log_execution(
            status=status,
            duration_ms=duration,
            error_message=error or "",
            details=self._log_details(
                {
                    "parsed": parsed.to_dict(),
                    "plan": plan.to_dict(),
                    "actions": actions_done,
                    "completed": completed,
                    "remaining": remaining,
                },
                secrets,
            ),
            user_id=user_id,
            command_id=command_id,
            capture_paths=captures,
        )
        if error:
            emit(f"Error: {error}")
        else:
            emit("✓ Completed successfully")
        return {
            "ok": error is None,
            "parsed": parsed.to_dict(),
            "plan": plan.to_dict(),
            "actions": actions_done,
            "command_id": command_id,
            "log_id": log_id,
            "error": error,
            "boxes": self.last_boxes,
            "dry_run": self.automation.dry_run,
            "completed": completed,
            "remaining": remaining,
            "suggestions": plan.suggestions,
        }

    def _log_details(self, details: Dict[str, Any], secrets: List[str]) -> Dict[str, Any]:
        if not self.store_history:
            return {k: v for k, v in details.items() if k in ("workflow_id", "completed", "remaining")}
        return hide_values(details, secrets)

    def run_workflow(
        self,
        workflow_id: int,
        *,
        user_id: Optional[int] = None,
        command_id: Optional[int] = None,
        status_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        self._stop_requested = False
        emit = status_cb or (lambda _m: None)
        started = time.perf_counter()
        wf = self.workflows.get_workflow(workflow_id)
        if not wf:
            log_id = self.audit.log_execution(
                status="Failed",
                duration_ms=0,
                error_message="Workflow not found",
                user_id=user_id,
                command_id=command_id,
                workflow_id=workflow_id,
            )
            return {"ok": False, "error": "Workflow not found", "log_id": log_id}
        if user_id is not None and int(wf.get("user_id") or 0) != int(user_id):
            return {"ok": False, "error": "Workflow not found for this user"}

        actions_done: List[Dict[str, Any]] = []
        captures: List[str] = []
        error: Optional[str] = None
        previous_done = True
        try:
            tasks = WorkflowService.fill_empty_clicks_after_search(list(wf.get("tasks") or []))
            self._ensure_live_automation(
                [str((WorkflowService.task_to_step(t) or {}).get("intent") or "") for t in tasks]
            )
            for count, task in enumerate(tasks, start=1):
                if self._stop_requested:
                    error = "Stopped by user"
                    break
                self.safety.check_time(time.perf_counter() - started)
                self.safety.check_actions(count)
                step = WorkflowService.task_to_step(task)
                entities = step.get("entities") or {}
                if entities.get("needs_previous") and not previous_done:
                    continue
                emit(f"Workflow step: {step['intent']}")
                result = self._run_workflow_step(step, user_id, started, emit)
                previous_done = not result.get("skipped")
                actions_done.append(result)
                if result.get("capture_path"):
                    captures.append(result["capture_path"])
                error = self._step_failure(result)
                if error:
                    break
                if self._stop_requested:
                    error = "Stopped by user"
                    break
        except Exception as exc:
            error = str(exc)

        duration = int((time.perf_counter() - started) * 1000)
        status = "Failed" if error else "Success"
        if error and "Stopped" in error:
            status = "Exception"
        log_id = self.audit.log_execution(
            status=status,
            duration_ms=duration,
            error_message=error or "",
            details=self._log_details(
                {"workflow_id": workflow_id, "actions": actions_done}, self._secrets(actions_done)
            ),
            user_id=user_id,
            workflow_id=workflow_id,
            command_id=command_id,
            capture_paths=captures,
        )
        return {
            "ok": error is None,
            "actions": actions_done,
            "log_id": log_id,
            "error": error,
            "dry_run": self.automation.dry_run,
            "workflow": wf,
        }

    def _run_workflow_step(self, step, user_id, started: float, emit) -> Dict[str, Any]:
        """Run one step. "wait_for" lets a slow page load; "optional" skips a missing button."""
        entities = step.get("entities") or {}
        deadline = time.perf_counter() + float(entities.get("wait_for") or 0)
        optional = bool(entities.get("optional")) and not self.automation.dry_run
        while True:
            result: Dict[str, Any] = {}
            missing: Optional[Exception] = None
            if entities.get("only_if") and not self.automation.dry_run:
                if not self._screen_shows(str(entities["only_if"])):
                    missing = RuntimeError(f"“{entities['only_if']}” is not on the screen.")
            if missing is None:
                try:
                    result = self._execute_step(step, user_id=user_id)
                except RuntimeError as exc:
                    if not str(exc).startswith("Element not found"):
                        raise
                    missing = exc
            if missing is None and not result.get("not_found"):
                return result
            if self._stop_requested:
                return result or {"intent": step["intent"], "skipped": True}
            if time.perf_counter() < deadline:
                self.safety.check_time(time.perf_counter() - started)
                emit(f"Waiting for “{entities.get('element') or entities.get('only_if')}”…")
                time.sleep(0.5)
                continue
            if optional and not (
                # Still on the login page: the button was missed, so do not report success
                entities.get("must_if") and self._screen_shows(str(entities["must_if"]))
            ):
                emit(f"“{entities.get('element')}” is not on this page — step skipped.")
                return {"intent": step["intent"], "skipped": True, "element": entities.get("element")}
            if missing is not None:
                raise missing
            return result

    def _screen_shows(self, text: str) -> bool:
        wanted = " ".join(text.lower().split())
        try:
            state = ScreenAnalyzer(self.vision).analyze(self.vision.capture_screen())
        except Exception:
            return False
        return any(wanted in " ".join((e.text or "").lower().split()) for e in state.elements)

    def run_workflow_by_name(
        self,
        user_id: int,
        name: str,
        *,
        command_id: Optional[int] = None,
        status_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        emit = status_cb or (lambda _m: None)
        wf = self.workflows.find_by_name(user_id, name)
        if not wf:
            names = [w.get("name", "") for w in self.workflows.list_workflows(user_id)]
            hint = (", ".join(names[:6]) if names else "create one on the Workflows page")
            started_error = (
                f"Workflow not found: “{name}”. "
                f"Say the workflow name after run. Available: {hint}"
            )
            emit(started_error)
            log_id = self.audit.log_execution(
                status="Failed",
                duration_ms=0,
                error_message=started_error,
                user_id=user_id,
                command_id=command_id,
            )
            return {"ok": False, "error": started_error, "log_id": log_id}
        emit(f"Running workflow “{wf.get('name')}”…")
        return self.run_workflow(
            wf["workflow_id"],
            user_id=user_id,
            command_id=command_id,
            status_cb=status_cb,
        )

    @staticmethod
    def _step_failure(result: Dict[str, Any]) -> Optional[str]:
        """A step that is unsure, or an app that stayed open, is not a success."""
        if result.get("needs_confirm") or result.get("needs_secret"):
            return str(result.get("confirm_prompt") or "I was not sure, so I stopped.")
        if result.get("intent") == "close_app":
            return str(result.get("error") or result.get("message") or "") or None
        return None

    def _inspect_screen(self, element: str = "") -> Dict[str, Any]:
        emit = getattr(self, "_status_cb", None) or (lambda _m: None)
        emit("Reading the screen (OCR)…")
        frame = self.vision.capture_screen()
        preview = self.vision.ocr_preview(frame)
        boxes = list(preview.boxes or [])
        hit = None
        if element.strip():
            hit = self.vision.locate(element, frame=frame)
            if hit.found:
                boxes = hit.boxes or boxes
        path = self.vision.save_capture(frame, label="inspect", boxes=boxes)
        self.last_frame = frame
        self.last_boxes = boxes
        self.last_capture_path = path
        return {
            "intent": "inspect_screen",
            "capture_path": path,
            "boxes": boxes,
            "detection": None
            if hit is None
            else {
                "found": hit.found,
                "label": hit.label,
                "confidence": hit.confidence,
                "method": hit.method,
                "x": hit.x,
                "y": hit.y,
            },
        }

    def _execute_step_with_retry(
        self, step: Dict[str, Any], *, user_id: Optional[int] = None
    ) -> Dict[str, Any]:
        last_exc: Optional[Exception] = None
        attempts = max(1, int(self.safety.max_retries))
        for attempt in range(1, attempts + 1):
            if self._stop_requested:
                raise RuntimeError(self._stop_reason or "Stopped by user")
            try:
                return self._execute_step(step, user_id=user_id)
            except Exception as exc:
                last_exc = exc
                emit = getattr(self, "_status_cb", None) or (lambda _m: None)
                if attempt >= attempts:
                    break
                emit(f"Not found / failed — retry {attempt}/{attempts - 1} after {self.safety.retry_delay:.1f}s")
                self.automation.wait(self.safety.retry_delay)
                self.vision.capture_screen()
        assert last_exc is not None
        raise last_exc

    def _click_ranked_result(self, index: int, frame, result: Dict[str, Any]) -> Dict[str, Any]:
        emit = getattr(self, "_status_cb", None) or (lambda _m: None)
        index = max(1, int(index or 1))
        detection = self.vision.find_ranked_search_result(index, frame)
        if not detection.found:
            emit(f"Reading the page again for result {index}…")
            time.sleep(0.35)
            frame = self.vision.capture_screen()
            self.automation.capture_region = dict(self.vision.last_region)
            detection = self.vision.find_ranked_search_result(index, frame)
        boxes = [b for b in (detection.boxes or []) if b.get("index")]
        if not detection.found and boxes:
            hit = next((b for b in boxes if int(b.get("index") or 0) == index), None)
            if hit is None and boxes:
                hit = boxes[min(index, len(boxes)) - 1]
            detection.found = True
            detection.x = int(hit["x"] + int(hit.get("w") or hit.get("width") or 8) // 2)
            detection.y = int(hit["y"] + int(hit.get("h") or hit.get("height") or 8) // 2)
            detection.width = int(hit.get("w") or hit.get("width") or 8)
            detection.height = int(hit.get("h") or hit.get("height") or 8)
            detection.label = str(hit.get("label") or f"result {index}")
            detection.confidence = 0.82
        result["detection"] = {
            "found": detection.found,
            "x": detection.x,
            "y": detection.y,
            "width": detection.width,
            "height": detection.height,
            "method": detection.method,
            "confidence": detection.confidence,
            "label": detection.label,
        }
        result["boxes"] = boxes
        if not detection.found:
            if self.automation.dry_run:
                h, w = frame.shape[:2]
                result["automation"] = self.automation.click(
                    w // 2, h // 2, label=f"result {index}"
                )
                result["note"] = "Search result not visible; dry-run simulated click"
                return result
            raise RuntimeError(
                f"I cannot see result {index} on the current Chrome page. "
                "Make sure Google results are visible, then say "
                "click the first link or click the second result."
            )
        emit(
            f"◆highlight {detection.x - detection.width // 2} "
            f"{detection.y - detection.height // 2} {detection.width} {detection.height}"
        )
        emit(f"Clicking result {index}: {detection.label}…")
        agent_log(f"Candidate: {detection.label}")
        agent_log(f"Confidence: {detection.confidence:.2f}")
        clicked = self.automation.click(
            detection.x, detection.y, label=detection.label or f"result {index}"
        )
        time.sleep(0.4)
        after = self.vision.capture_screen()
        check = self.vision.frame_changed(frame, after, threshold=0.01)
        result["automation"] = clicked
        result["verification"] = check
        result["capture_path"] = self.vision.save_capture(
            frame, label=f"result_{index}", boxes=boxes[-8:]
        )
        if not check.get("changed") and not self.automation.dry_run:
            result["needs_retry"] = True
            result["error"] = (
                f"Result {index} ({detection.label}) didn't appear to open. Should I try again?"
            )
        return result

    def _history_has_recent_search(self) -> bool:
        for item in reversed(self.automation.history[-16:]):
            action = item.get("action")
            if action in ("search_google", "address_bar_search"):
                return True
            if action in ("wait", "move_to", "open_app", "open_url"):
                continue
            return False
        return False

    def _click_element(self, element: str, entities: Dict[str, Any]) -> Dict[str, Any]:
        result: Dict[str, Any] = {"intent": "click_button", "entities": entities}
        element = (element or "").strip()
        result_index = int(entities.get("result_index") or 0) or parse_result_index(element or "")
        first = bool(entities.get("first_result")) or is_first_result_phrase(element) or result_index == 1
        if not element and not first and not result_index:
            if self._history_has_recent_search():
                first = True
                result_index = 1
                element = FIRST_RESULT_ELEMENT
            elif entities.get("x") is not None and entities.get("y") is not None:
                x, y = int(entities["x"]), int(entities["y"])
                result["automation"] = self.automation.click(x, y, label=str(entities.get("label") or ""))
                return result
            else:
                raise RuntimeError(
                    "Click has no target. Say the button or link name, for example “click login”."
                )
        if (
            entities.get("x") is not None
            and entities.get("y") is not None
            and not first
            and not result_index
            and (not element or self.automation.dry_run)
        ):
            x, y = int(entities["x"]), int(entities["y"])
            result["automation"] = self.automation.click(
                x, y, label=element or str(entities.get("label") or "")
            )
            return result
        emit = getattr(self, "_status_cb", None) or (lambda _m: None)
        if result_index:
            emit(f"Looking at the current screen for result {result_index}…")
        elif first:
            result_index = 1
            element = FIRST_RESULT_ELEMENT
            emit("Looking at the current screen for the first search result…")
        else:
            emit(f"Looking for “{element}” on screen…")
        time.sleep(0.55)
        frame = self.vision.capture_screen()
        self.automation.capture_region = dict(self.vision.last_region)
        if not self.vision.last_capture_ok and not self.automation.dry_run:
            raise RuntimeError(
                f"Screen capture failed: {self.vision.last_capture_error or 'unknown error'}"
            )
        if result_index:
            return self._click_ranked_result(result_index, frame, result)
        near = None
        if entities.get("x") is not None and entities.get("y") is not None:
            near = (int(entities["x"]), int(entities["y"]))
        prefer = "template" if entities.get("prefer") == "template" else "ocr"
        if entities.get("skip_match"):
            return self._click_via_locate(element, prefer, frame, result, emit)
        return self._click_via_resolver(
            element, frame, result, emit, near=near, for_input=bool(entities.get("for_input"))
        )

    def _click_via_resolver(
        self,
        element: str,
        frame,
        result: Dict[str, Any],
        emit,
        *,
        near: Optional[tuple] = None,
        for_input: bool = False,
    ) -> Dict[str, Any]:
        query = expand_click_query(element) or str(element or "")
        result["query"] = element
        result["expanded"] = query
        emit("Analyzing screen (accessibility → OCR → vision)…")
        agent_log("Hybrid resolver started")
        exclude: set = set()
        last_visible: List[Dict[str, Any]] = []
        guesses: List[Dict[str, Any]] = []
        capture_path = ""
        for attempt in range(1, 4):
            if attempt > 1:
                emit("Recovering — trying the next strategy…")
                agent_log(f"Recovery round {attempt}")
                time.sleep(0.55)
                frame = self.vision.capture_screen()
                self.automation.capture_region = dict(self.vision.last_region)
            before_sig = page_snapshot()
            result["page_before"] = before_sig
            resolved = resolve_click_target(
                query,
                self.vision,
                frame,
                exclude_ids=exclude,
                near=near,
                region=self.vision.last_region,
                for_input=for_input,
            )
            result["strategies"] = list(resolved.strategies)
            result["matches"] = [
                {
                    "text": m.element.text,
                    "score": m.score,
                    "type": m.element.type,
                    "source": m.element.source,
                }
                for m in resolved.matches[:4]
            ]
            if resolved.state is not None:
                capture_path = resolved.state.capture_path or capture_path
                result["screen"] = {
                    "count": len(resolved.state.elements),
                    "path": resolved.state.capture_path,
                }
                last_visible = visible_loginish(resolved.state.elements)
            if resolved.element:
                agent_log(f"Candidate: {resolved.element.text}")
                agent_log(f"Confidence: {resolved.score:.2f} ({resolved.method})")
            if resolved.ambiguous and resolved.candidates:
                result["needs_confirm"] = True
                result["confirm_prompt"] = resolved.message or (
                    f"I found “{resolved.element.text}”. Do you mean this?"
                    if resolved.element
                    else "I found more than one matching control."
                )
                result["candidates"] = [
                    {
                        "text": m.element.text,
                        "score": m.score,
                        "x": m.element.x,
                        "y": m.element.y,
                        "width": m.element.width,
                        "height": m.element.height,
                    }
                    for m in resolved.matches[:3]
                ] or [
                    {
                        "text": el.text,
                        "score": 0.8,
                        "x": el.x,
                        "y": el.y,
                        "width": el.width,
                        "height": el.height,
                    }
                    for el in resolved.candidates[:3]
                ]
                result["capture_path"] = capture_path
                return result
            candidates = []
            seen: set = set()
            for el in ([resolved.element] if resolved.element else []) + list(resolved.candidates):
                if el is None or el.id in exclude or el.id in seen:
                    continue
                seen.add(el.id)
                candidates.append(el)
            if not candidates:
                continue
            if resolved.weak:
                # Never click a guess: it can press the wrong button.
                emit("Low-confidence match — checking other strategies first…")
                guesses = [
                    {"text": c.text, "score": 0.5, "x": c.x, "y": c.y,
                     "width": c.width, "height": c.height}
                    for c in candidates[:3]
                ]
                continue
            el = candidates[0]
            if for_input and not (el.source == "ACCESSIBILITY" and el.type == "input"):
                box = self.vision.find_input_box(el.x, el.y, el.width, el.height, frame)
                if box:
                    el.x, el.y, el.width, el.height = box
            clicked, check, after_sig, ok = self._click_resolved(
                el, frame, before_sig, emit
            )
            result["detection"] = {
                "found": True,
                "x": el.center[0],
                "y": el.center[1],
                "width": el.width,
                "height": el.height,
                "method": el.source or resolved.method,
                "confidence": resolved.score or el.confidence,
                "label": el.text,
            }
            result["automation"] = clicked
            result["verification"] = check
            result["page_after"] = after_sig
            result["boxes"] = [el.to_dict()]
            result["capture_path"] = capture_path
            if not (self.automation.dry_run or ok):
                # Many buttons change little on screen. Clicking again would press twice.
                emit(f"Clicked “{el.text}” once — no large change seen on screen.")
                agent_log(f"No PAGE_CHANGED after {resolved.method} click")
            return result
        result["capture_path"] = capture_path
        if (last_visible or guesses) and not self.automation.dry_run:
            result["needs_confirm"] = True
            result["confirm_prompt"] = (
                f"I couldn't lock onto “{element}” after accessibility, OCR, and vision. "
                "Do you mean one of these?"
            )
            result["candidates"] = guesses or last_visible
            result["not_found"] = True
            return result
        if not (element or "").strip():
            raise RuntimeError(
                "Click has no target. Say the button or link name, for example “click login”."
            )
        if self.automation.dry_run:
            h, w = frame.shape[:2]
            result["automation"] = self.automation.click(w // 2, h // 2, label=element)
            result["note"] = "Element not on screen; dry-run simulated click"
            return result
        raise RuntimeError(
            f"Element not found: {element}. "
            "I tried accessibility, semantic text, OCR, and vision. "
            "If the button is visible, install Tesseract OCR and pywinauto, then try again."
        )

    def _click_resolved(self, el, frame, before_sig: Dict[str, Any], emit):
        emit(f"◆highlight {el.x} {el.y} {el.width} {el.height}")
        emit(f"Clicking {el.text}…")
        self.automation.capture_region = dict(self.vision.last_region)
        cx, cy = el.center
        self.automation.move_to(cx, cy)
        clicked = self.automation.click(cx, cy, label=el.text or "")
        time.sleep(0.7)
        after = self.vision.capture_screen()
        check = self.vision.frame_changed(frame, after, threshold=0.01)
        after_sig = page_snapshot()
        ok = click_succeeded(before_sig, after_sig, bool(check.get("changed")))
        if not ok:
            time.sleep(0.55)
            after = self.vision.capture_screen()
            check = self.vision.frame_changed(frame, after, threshold=0.01)
            after_sig = page_snapshot()
            ok = click_succeeded(before_sig, after_sig, bool(check.get("changed")))
        return clicked, check, after_sig, ok

    def _row_icons(self, el, frame) -> list:
        return self.vision.find_row_icons(el.x, el.y, el.width, el.height, frame)

    def _download_file(self, name: str, entities: Dict[str, Any]) -> Dict[str, Any]:
        """Find the file name on screen, click the download icon on its row, check Downloads."""
        emit = getattr(self, "_status_cb", None) or (lambda _m: None)
        result: Dict[str, Any] = {"intent": "download_file", "entities": entities}
        if not name.strip():
            raise RuntimeError("Which file? Say its name, for example “download PDC project.pdf”.")
        if self.automation.dry_run:
            result["automation"] = self.automation._record("download_file", file=name)
            return result
        emit(f"Looking for “{name}” on screen…")
        time.sleep(0.55)
        frame = self.vision.capture_screen()
        self.automation.capture_region = dict(self.vision.last_region)
        found = resolve_click_target(name, self.vision, frame, region=self.vision.last_region)
        row = None if found.ambiguous or found.weak else found.element
        same_name = []
        if row is None or not _FILE_NAME_RE.search(row.text):
            # "PDC project" without ".pdf": take the file names that contain all the words said
            words = set(re.findall(r"[a-z0-9]+", name.lower()))
            for m in found.matches:
                el = m.element
                if not _FILE_NAME_RE.search(el.text) or not words <= set(re.findall(r"[a-z0-9]+", el.text.lower())):
                    continue
                if all(abs(el.center[1] - other.center[1]) > 15 for other in same_name):
                    same_name.append(el)
            if len({_bare_file_name(e.text, words) for e in same_name}) == 1:
                # Chrome's download popup repeats the name at the top; the page row is lower
                same_name = [max(same_name, key=lambda e: e.center[1])]
            row = same_name[0] if len(same_name) == 1 else row
        if len(same_name) > 1 or (row is None and found.ambiguous):
            rows = [(e, self._row_icons(e, frame)) for e in same_name or [m.element for m in found.matches[:3]]]
            result["needs_confirm"] = True
            result["confirm_prompt"] = f"I see more than one file like “{name}”. Which one?"
            result["candidates"] = [
                {"text": e.text, "score": 0.8, "x": i[0][0], "y": i[0][1], "width": i[0][2], "height": i[0][3]}
                for e, i in rows if len(i) == 1
            ]
            return result
        if row is None:
            raise RuntimeError(f"I cannot see “{name}” on the screen. Scroll until it is visible, then try again.")
        icons = self._row_icons(row, frame)
        if len(icons) != 1:
            seen = "no download icon" if not icons else f"{len(icons)} icons, so I am not sure which one is download"
            raise RuntimeError(f"I found “{row.text}”, but its row has {seen}. I clicked nothing.")
        x, y, w, h = icons[0]
        result["boxes"] = [
            {"x": row.x, "y": row.y, "w": row.width, "h": row.height, "label": row.text},
            {"x": x, "y": y, "w": w, "h": h, "label": "download"},
        ]
        result["capture_path"] = self.vision.save_capture(frame, label=f"download_{name}", boxes=result["boxes"])
        before = _downloads_now()
        emit(f"◆highlight {x} {y} {w} {h}")
        emit(f"Clicking the download icon of “{row.text}”…")
        clicked = self.automation.click(x + w // 2, y + h // 2, label=row.text)
        clicked.update(action="download_file", file=row.text)
        result["automation"] = clicked
        for _ in range(20):
            new = sorted(_downloads_now() - before)
            if new or self._stop_requested:
                break
            time.sleep(0.4)
        result["downloaded"] = new
        emit("✓ New file in Downloads" if new else "Clicked download — no new file seen in Downloads yet.")
        return result

    def _click_via_locate(self, element: str, prefer: str, frame, result: Dict[str, Any], emit) -> Dict[str, Any]:
        detection = self.vision.locate(element, prefer=prefer, frame=frame)
        result["detection"] = {
            "found": detection.found,
            "x": detection.x,
            "y": detection.y,
            "width": detection.width,
            "height": detection.height,
            "method": detection.method,
            "confidence": detection.confidence,
            "label": detection.label,
        }
        result["boxes"] = detection.boxes
        if not detection.found:
            self.automation.wait(0.25)
            frame = self.vision.capture_screen()
            self.automation.capture_region = dict(self.vision.last_region)
            detection = self.vision.locate(element, prefer=prefer, frame=frame)
            result["detection_retry"] = {
                "found": detection.found,
                "x": detection.x,
                "y": detection.y,
                "method": detection.method,
                "confidence": detection.confidence,
                "label": detection.label,
            }
            result["boxes"] = detection.boxes
            if not detection.found:
                result["capture_path"] = self.vision.save_capture(
                    frame, label=f"click_miss_{element}", boxes=detection.boxes
                )
                if self.automation.dry_run:
                    h, w = frame.shape[:2]
                    result["automation"] = self.automation.click(w // 2, h // 2, label=element)
                    result["note"] = "Element not found; dry-run used screen center"
                    return result
                raise RuntimeError(
                    f"Element not found: {element}. "
                    "If the button is visible, install Tesseract OCR and try again."
                )
        result["capture_path"] = self.vision.save_capture(
            frame if frame is not None else self.vision.last_frame,
            label=f"click_hit_{element}",
            boxes=detection.boxes
            or [
                {
                    "x": detection.x - detection.width // 2,
                    "y": detection.y - detection.height // 2,
                    "w": detection.width or 8,
                    "h": detection.height or 8,
                    "label": detection.label or element,
                }
            ],
        )
        emit(f"Clicking “{detection.label or element}”")
        before_sig = page_snapshot()
        result["automation"] = self.automation.click(
            detection.x, detection.y, label=detection.label or element
        )
        if not self.automation.dry_run:
            time.sleep(0.45)
            after = self.vision.capture_screen()
            check = self.vision.frame_changed(frame, after, threshold=0.012)
            after_sig = page_snapshot()
            result["verification"] = check
            result["page_after"] = after_sig
            if not click_succeeded(before_sig, after_sig, bool(check.get("changed"))):
                emit("Clicked once — no large change seen on screen.")
        return result

    @staticmethod
    def _field_unclear(click_res: Dict[str, Any], field: str, result: Dict[str, Any]) -> bool:
        """Do not type when the right box was not selected."""
        if not click_res.get("needs_confirm"):
            return False
        result["needs_confirm"] = True
        result["confirm_prompt"] = f"I could not tell which box is “{field}”, so I typed nothing."
        result["candidates"] = click_res.get("candidates") or []
        return True

    def _execute_step(
        self, step: Dict[str, Any], *, user_id: Optional[int] = None
    ) -> Dict[str, Any]:
        intent = step.get("intent", "unknown")
        entities = step.get("entities") or {}
        result: Dict[str, Any] = {"intent": intent, "entities": entities}

        if intent == "open_app":
            app = entities.get("app", "") or entities.get("query", "")
            result["automation"] = self.automation.open_app(app)
            follow = entities.get("follow_up")
            if follow:
                follow_parsed = self.nlp.parse(follow)
                for sub in follow_parsed.steps:
                    sub_res = self._execute_step(sub, user_id=user_id)
                    result.setdefault("follow_ups", []).append(sub_res)
            return result

        if intent == "open_file":
            path = entities.get("path")
            query = entities.get("query") or ""
            kind = entities.get("kind") or "any"
            if path:
                result["automation"] = self.automation.open_path(str(path))
            else:
                result["automation"] = self.automation.find_and_open(str(query), kind=str(kind))
            return result

        if intent == "type_text":
            typed = str(entities.get("text") or "")
            if is_sensitive_request(typed) or is_sensitive_request(str(entities.get("field") or "")):
                looks_placeholder = bool(
                    re.search(r"\b(my|the)\s+(password|pin|otp|code)\b", typed, re.I)
                    or typed.lower() in ("password", "my password", "the password", "otp", "pin")
                )
                if looks_placeholder:
                    result["needs_secret"] = True
                    result["confirm_prompt"] = "Enter the secret in the secure prompt. I will not log it."
                    return result
                result["automation"] = self.automation.type_text(typed)
                result["history"] = history_line_for_type(sensitive=True, field=str(entities.get("field") or ""))
                return result
            field = entities.get("field")
            if field:
                # Focus named field first (form-friendly)
                click_res = self._click_element(str(field), {"element": field, "for_input": True})
                result["focus"] = click_res
                if self._field_unclear(click_res, str(field), result):
                    return result
                if click_res.get("capture_path"):
                    result["capture_path"] = click_res["capture_path"]
            result["automation"] = self.automation.type_text(entities.get("text", ""))
            return result

        if intent == "fill_form":
            field = str(entities.get("field") or "").strip()
            text = str(entities.get("text") or "")
            emit = getattr(self, "_status_cb", None) or (lambda _m: None)
            if field:
                emit(f"Filling form field “{field}”…")
                click_res = self._click_element(field, {"element": field, "for_input": True})
                result["focus"] = click_res
                if self._field_unclear(click_res, field, result):
                    return result
                if click_res.get("capture_path"):
                    result["capture_path"] = click_res["capture_path"]
                result["boxes"] = click_res.get("boxes")
            else:
                emit("Typing into focused form field…")
            result["automation"] = self.automation.type_text(text)
            return result

        if intent == "press_key":
            result["automation"] = self.automation.press(entities.get("key", "enter"))
            return result

        if intent == "scroll":
            result["automation"] = self.automation.scroll(
                entities.get("direction", "down"),
                int(entities.get("amount", 3)),
            )
            return result

        if intent == "wait":
            result["automation"] = self.automation.wait(float(entities.get("seconds", 1)))
            return result

        if intent == "close_app":
            app = str(entities.get("app") or "").strip()
            if not app or app in ("__focused__", "the window", "this window", "current window", "window"):
                res = self.automation.close_focused_window()
                if res.get("blocked") and res.get("needs_confirm"):
                    result["needs_confirm"] = True
                    result["confirm_prompt"] = res["confirm_prompt"]
                result["automation"] = res
            else:
                res = self.automation.close_app(app)
                result["automation"] = res
                if res.get("status") == "waiting_for_user":
                    result["waiting_for_user"] = True
                    result["message"] = res.get("message", "")
                elif not res.get("success", False) and not self.automation.dry_run:
                    result["error"] = res.get("error") or res.get("message")
            return result

        if intent == "close_tab":
            result["automation"] = self.automation.press("ctrl+w")
            return result

        if intent == "minimize_window":
            app = str(entities.get("app") or "").strip()
            result["automation"] = self.automation.minimize_window(
                app if app not in ("__focused__", "the window", "this window", "window") else None
            )
            return result

        if intent == "restore_window":
            app = str(entities.get("app") or "").strip()
            result["automation"] = self.automation.restore_window(
                app if app not in ("__focused__", "the window", "this window", "window") else None
            )
            return result

        if intent in ("inspect_screen", "verify_screen"):
            result["note"] = "vision meta-step"
            return result

        if intent == "search_web":
            query = entities.get("query", "")
            q = str(query or "").strip()
            if q and " " not in q and "." in q:
                result["automation"] = apply_browser(self.automation, "OPEN_URL", {"url": q})
            else:
                result["automation"] = self.automation.search_google(query)
            return result

        if intent in (
            "open_url",
            "browser_back",
            "browser_forward",
            "browser_refresh",
            "new_tab",
            "switch_tab",
        ):
            kind = {
                "open_url": "OPEN_URL",
                "browser_back": "BACK",
                "browser_forward": "FORWARD",
                "browser_refresh": "REFRESH",
                "new_tab": "NEW_TAB",
                "switch_tab": "SWITCH_TAB",
            }[intent]
            result["automation"] = apply_browser(self.automation, kind, entities)
            return result

        if intent in ("start_task", "end_task", "emergency_stop"):
            result["note"] = intent
            return result

        if intent == "copy_file":
            result["automation"] = self.automation.copy_file(
                str(entities.get("source") or ""),
                str(entities.get("destination") or ""),
            )
            return result

        if intent == "move_file":
            result["automation"] = self.automation.move_file(
                str(entities.get("source") or ""),
                str(entities.get("destination") or ""),
            )
            return result

        if intent == "download_file":
            return self._download_file(str(entities.get("file") or ""), entities)

        if intent in ("click_text", "click_button"):
            element = entities.get("element", "")
            clicked = self._click_element(str(element), entities)
            clicked["intent"] = intent
            return clicked

        if intent == "run_workflow":
            name = entities.get("workflow", "")
            if user_id is None:
                raise RuntimeError("Login required to run workflows")
            nested = self.run_workflow_by_name(user_id, name)
            result["nested"] = nested
            if not nested.get("ok"):
                raise RuntimeError(nested.get("error") or "Workflow failed")
            return result

        raise RuntimeError(
            f"Unsupported intent: {intent}. Try open / copy / click / fill / type / search / run."
        )

    def capture_preview(self) -> Dict[str, Any]:
        frame = self.vision.capture_screen()
        self.last_frame = frame
        path = self.vision.save_capture(frame, label="preview")
        return {"frame": frame, "path": path, "boxes": [], "ok": self.vision.last_capture_ok}
