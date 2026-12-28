"""NLP Engine: fast rule path + optional spaCy/NLTK enrichment."""

from __future__ import annotations

import difflib
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

from src.automation.engine import find_installed_app
from src.config import load_websites_map
from src.speech.wake import clean_spoken_command
from src.vision.search_result import (
    first_result_entities,
    is_bare_click_phrase,
    parse_result_index,
    ranked_result_entities,
)

# Shared lazy handles so the app doesn't reload models repeatedly
_SPACY_NLP = None
_SPACY_TRIED = False
_NLTK_READY = False
_NLTK_TRIED = False


@dataclass
class ParsedCommand:
    raw_text: str
    intent: str
    entities: Dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    steps: List[Dict[str, Any]] = field(default_factory=list)
    tokens: List[str] = field(default_factory=list)
    lemmas: List[str] = field(default_factory=list)
    pos_tags: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


_APP_ALIASES = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "browser": "chrome",
    "firefox": "firefox",
    "edge": "msedge",
    "msedge": "msedge",
    "microsoft edge": "msedge",
    "notepad": "notepad",
    "calculator": "calculator",
    "calc": "calculator",
    "terminal": "terminal",
    "cmd": "cmd",
    "explorer": "explorer",
    "file explorer": "explorer",
    "vscode": "code",
    "vs code": "code",
    "code": "code",
    "powershell": "powershell",
    "paint": "mspaint",
    "mspaint": "mspaint",
    "word": "word",
    "winword": "word",
    "excel": "excel",
    "powerpoint": "powerpoint",
    "task manager": "task manager",
}

_FILE_EXT_RE = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|txt|png|jpg|jpeg|gif|webp|bmp|svg|csv|zip|rar|7z|mp4|mp3|wav|json|py|md|log)\b",
    re.I,
)
_EXPLICIT_FILE_WORD_RE = re.compile(
    r"\b(?:file|image|photo|picture|pic|document|folder|directory)\b",
    re.I,
)
_DOMAIN_TARGET_RE = re.compile(
    r"^(?:https?://)?[\w.-]+\.(?:com|org|net|edu|io|ai|co|pk|uk|dev|app|gov|me)(?:/\S*)?$",
    re.I,
)
_SEARCH_SITE_URLS = {
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "github": "https://github.com/search?q={q}",
    "wikipedia": "https://en.wikipedia.org/wiki/Special:Search?search={q}",
    "reddit": "https://www.reddit.com/search/?q={q}",
    "stackoverflow": "https://stackoverflow.com/search?q={q}",
    "stack overflow": "https://stackoverflow.com/search?q={q}",
}
_FORM_FIELD_NAMES = (
    "username",
    "password",
    "email",
    "name",
    "phone",
    "mobile",
    "address",
    "city",
    "country",
    "subject",
    "message",
    "title",
    "company",
)


# Words that can start a new command after "and" / "then" / ","
_COMMAND_START_RE = re.compile(
    r"^(?:open|launch|start|close|quit|exit|search|google|click|tap|type|write|fill|download|"
    r"press|hit|scroll|wait|run|copy|move|go to|go back|go forward|visit|minimi[sz]e|"
    r"maximi[sz]e|restore|refresh|reload|new tab|switch tab|select all|save this|paste here)\b",
    re.I,
)
# Commands that carry free text, where "and" / "," usually belong to that text
_FREE_TEXT_RE = re.compile(
    r"^(?:type|write|say|dictate|enter|search|google|click|tap|fill|copy|move|paste|run|download)\b", re.I
)
# "download PDC project.pdf" / "click the download icon of PDC project.pdf"
_DOWNLOAD_RE = re.compile(
    r"^(?:(?:click|tap)\s+(?:on\s+)?(?:the\s+)?download\s+(?:button\s+|icon\s+)?"
    r"(?:of|for|next\s+to|in\s+front\s+of)|download)\s+"
    r"(?:(?:the|this|my)\s+)?(?:file\s+)?(?:(?:called|named)\s+)?[\"']?(?P<file>.+?)[\"']?\s*$",
    re.I,
)
_JOINER_RE = re.compile(r"\s*,?\s+(?:and\s+then|then|and)\s+|\s*,\s*", re.I)

_PHRASE_KEYS = {
    "select all": "ctrl+a",
    "save this": "ctrl+s",
    "paste here": "ctrl+v",
}
_KEY_WORDS = {
    "esc": "escape",
    "del": "delete",
    "return": "enter",
    "control": "ctrl",
    "ctl": "ctrl",
    "windows": "win",
    "command": "cmd",
    "spacebar": "space",
    "pageup": "pageup",
    "pagedown": "pagedown",
}
_MODIFIERS = {"ctrl", "alt", "shift", "cmd", "win"}
_PLAIN_KEYS = {
    "enter", "tab", "escape", "space", "backspace", "delete", "insert", "home", "end",
    "pageup", "pagedown", "up", "down", "left", "right", "capslock", "printscreen",
} | {f"f{i}" for i in range(1, 13)}
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "fifteen": 15, "twenty": 20, "thirty": 30, "a": 1, "an": 1,
}


def parse_key_combo(text: str) -> str:
    """'press ctrl s' / 'press the down arrow' -> a PyAutoGUI key name, or ""."""
    low = " ".join((text or "").lower().split()).strip(" .!?")
    if low in _PHRASE_KEYS:
        return _PHRASE_KEYS[low]
    m = re.match(r"^(?:press|hit)\s+(?:the\s+)?(?:key\s+)?(?P<k>.+?)(?:\s+(?:key|button))?$", low)
    if not m:
        return ""
    body = re.sub(r"\bpage\s+(up|down)\b", r"page\1", m.group("k"))
    body = re.sub(r"\b(?:arrow\s+(up|down|left|right)|(up|down|left|right)\s+arrow)\b",
                  lambda a: a.group(1) or a.group(2), body)
    body = re.sub(r"\bplus\b", "+", body)
    parts = [_KEY_WORDS.get(p, p) for p in re.split(r"[\s+]+", body) if p]
    if not parts:
        return ""
    *mods, last = parts
    if any(p not in _MODIFIERS for p in mods):
        return ""
    if last in _PLAIN_KEYS or (mods and re.fullmatch(r"[a-z0-9]", last)):
        return "+".join(parts)
    return ""


def parse_wait_seconds(text: str) -> float:
    low = (text or "").lower()
    if re.search(r"\bhalf\s+(?:a\s+)?minute\b", low):
        return 30.0
    m = re.search(r"\d+(?:\.\d+)?", low)
    if m:
        value = float(m.group(0))
    else:
        w = re.search(rf"\b({'|'.join(_NUMBER_WORDS)})\s+(?:sec|min)", low)
        value = float(_NUMBER_WORDS[w.group(1)]) if w else 1.0
    return value * 60 if re.search(r"\bmin(?:ute)?s?\b", low) else value


def split_commands(raw: str) -> List[str]:
    """Split a sentence into commands without cutting text the user wants typed or searched."""
    parts: List[str] = []
    start = 0
    for m in _JOINER_RE.finditer(raw):
        current, rest = raw[start:m.start()].strip(), raw[m.end():]
        if not current or not rest or m.start() < start:
            continue
        if current.count('"') % 2:
            continue
        if re.match(r"^(?:copy|move)\b", current, re.I) and re.match(r"^paste\b", rest, re.I):
            continue
        if not _COMMAND_START_RE.match(rest):
            if re.match(r"^fill\b", current, re.I) and re.match(r"^\w+(?:\s\w+)?\s+with\s", rest, re.I):
                parts.append(current)
                start = m.end()
                continue
            if _FREE_TEXT_RE.match(current) or m.group(0).strip() == ",":
                continue
        parts.append(current)
        start = m.end()
    parts.append(raw[start:].strip())
    fixed: List[str] = []
    for part in parts:
        if fixed and re.match(r"^fill\b", fixed[-1], re.I) and not _COMMAND_START_RE.match(part):
            part = f"fill {part}"
        fixed.append(part)
    return [p for p in fixed if p.strip(" ,.")]


def _normalize_bilingual(text: str) -> str:
    """Normalize Roman-Urdu / postpositional command phrasings into standard verb-first form."""
    t = " ".join((text or "").split()).strip()
    if not t:
        return ""
    low = t.lower()
    if re.match(r"^(?:neeche|niche)\s+scroll\s+karo$", low) or re.match(
        r"^scroll\s+(?:neeche|niche)$", low
    ):
        return "scroll down"
    if re.match(r"^(?:upar|ooper)\s+scroll\s+karo$", low) or re.match(
        r"^scroll\s+(?:upar|ooper)$", low
    ):
        return "scroll up"
    m_wait = re.match(r"^(?:(?P<n>\d+)\s*(?:sec|seconds?)\s+)?ruko$", low)
    if m_wait:
        n = m_wait.group("n") or "1"
        return f"wait {n} seconds"
    patterns = (
        (r"^(?P<x>.+?)\s+(?:kholo|open\s+karo)$", lambda m: f"open {m.group('x').strip()}"),
        (r"^(?P<x>.+?)\s+(?:band\s+karo|close\s+karo)$", lambda m: f"close {m.group('x').strip()}"),
        (r"^(?P<x>.+?)\s+(?:search\s+karo|dhoondo)$", lambda m: f"search {m.group('x').strip()}"),
        (
            r"^(?P<x>.+?)\s+(?:(?:par|pe)\s+)?click\s+karo$",
            lambda m: f"click {m.group('x').strip()}",
        ),
        (r"^(?P<x>.+?)\s+(?:likho|type\s+karo)$", lambda m: f"type {m.group('x').strip()}"),
    )
    for pat, repl in patterns:
        m = re.match(pat, t, flags=re.I)
        if m and m.group("x").strip():
            return repl(m)
    return t


def _fill_empty_clicks_after_search(steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Bare 'click' after a Google search means the first result."""
    out: List[Dict[str, Any]] = []
    seen_search = False
    for step in steps:
        intent = str(step.get("intent") or "")
        entities = dict(step.get("entities") or {})
        if intent == "search_web":
            seen_search = True
        if intent in ("click_text", "click_button"):
            element = str(entities.get("element") or "").strip()
            if not element:
                if seen_search and not entities.get("first_result"):
                    entities.update(first_result_entities())
                    step = {
                        **step,
                        "intent": "click_text",
                        "entities": entities,
                        "confidence": max(float(step.get("confidence") or 0), 0.9),
                    }
                    seen_search = False
                else:
                    continue
            else:
                seen_search = False
        out.append(step)
    return out


class NLPEngine:
    """Intent classification & entity extraction (fast-first, spaCy/NLTK optional)."""

    def __init__(
        self,
        spacy_model: str = "en_core_web_sm",
        lazy: bool = True,
        min_confidence: float = 0.45,
        websites: Optional[Dict[str, str]] = None,
    ) -> None:
        self._spacy_model = spacy_model
        self._lazy = lazy
        self.min_confidence = float(min_confidence)
        if websites is not None:
            self.websites: Dict[str, str] = {
                " ".join(str(k or "").strip().lower().split()): str(v or "").strip()
                for k, v in websites.items()
                if k and v
            }
        else:
            self.websites = load_websites_map()
        if not lazy:
            self._ensure_spacy()
            self._ensure_nltk()

    def _ensure_spacy(self):
        global _SPACY_NLP, _SPACY_TRIED
        if _SPACY_TRIED:
            return _SPACY_NLP
        _SPACY_TRIED = True
        try:
            import spacy

            try:
                _SPACY_NLP = spacy.load(self._spacy_model)
            except OSError:
                _SPACY_NLP = spacy.blank("en")
        except Exception:
            _SPACY_NLP = None
        return _SPACY_NLP

    def _ensure_nltk(self) -> bool:
        global _NLTK_READY, _NLTK_TRIED
        if _NLTK_TRIED:
            return _NLTK_READY
        _NLTK_TRIED = True
        try:
            import nltk

            for pkg in ("punkt", "punkt_tab"):
                try:
                    nltk.data.find(f"tokenizers/{pkg}")
                except LookupError:
                    nltk.download(pkg, quiet=True)
                    nltk.data.find(f"tokenizers/{pkg}")  # offline: carry on without NLTK
            _NLTK_READY = True
        except Exception:
            _NLTK_READY = False
        return _NLTK_READY

    def tokenize(self, text: str) -> List[str]:
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            return []
        # Fast path — avoid model load for common commands
        return re.findall(r"[A-Za-z0-9_']+|[^\s\w]", cleaned)

    def analyze(self, text: str, *, enrich: bool = False) -> Dict[str, Any]:
        cleaned = " ".join(text.strip().split())
        tokens = self.tokenize(cleaned)
        lemmas = [t.lower() for t in tokens]
        pos_tags: List[str] = []
        noun_chunks: List[str] = []
        spacy_ents: List[Dict[str, str]] = []

        if enrich:
            nlp = self._ensure_spacy()
            if nlp is not None and cleaned:
                doc = nlp(cleaned)
                tokens = [t.text for t in doc] or tokens
                if any(getattr(t, "pos_", "") for t in doc):
                    lemmas = [t.lemma_.lower() for t in doc]
                    pos_tags = [t.pos_ for t in doc]
                try:
                    noun_chunks = [c.text for c in doc.noun_chunks]
                except Exception:
                    noun_chunks = []
                spacy_ents = [
                    {"text": e.text, "label": e.label_} for e in getattr(doc, "ents", [])
                ]
            elif self._ensure_nltk() and cleaned:
                from nltk.tokenize import word_tokenize

                tokens = word_tokenize(cleaned)
                lemmas = [t.lower() for t in tokens]

        return {
            "tokens": tokens,
            "lemmas": lemmas or [t.lower() for t in tokens],
            "pos_tags": pos_tags,
            "noun_chunks": noun_chunks,
            "spacy_ents": spacy_ents,
        }

    def parse(self, text: str) -> ParsedCommand:
        if re.search(r"\s(?:likho|type\s+karo)\s*$", text or "", re.I):
            text = _normalize_bilingual(text)
        raw = _normalize_bilingual(clean_spoken_command(text))
        raw = " ".join(raw.split())
        if not raw:
            return ParsedCommand(raw_text=text, intent="unknown", confidence=0.0)

        sites = self._many_websites(raw)
        if sites:
            step = {"intent": "open_url", "entities": {"url": ", ".join(sites)}, "confidence": 0.95}
            return ParsedCommand(raw_text=raw, intent="open_url", entities=step["entities"],
                                 confidence=0.95, steps=[step])

        parts = split_commands(raw)
        for i in range(1, len(parts)):
            # "open notepad and calculator" means open both
            if (
                re.match(r"^(?:open|launch|start)\b", parts[i - 1], re.I)
                and not _COMMAND_START_RE.match(parts[i])
                and (self._match_website(parts[i]) or self._match_app(parts[i]))
            ):
                parts[i] = f"open {parts[i]}"
        if len(parts) > 1:
            steps: List[Dict[str, Any]] = []
            confidences: List[float] = []
            for part in parts:
                part = _normalize_bilingual(part.strip(" ,"))
                if not part:
                    continue
                parsed = self._parse_single(part)
                intent = parsed.intent
                entities = dict(parsed.entities or {})
                confidence = parsed.confidence
                # "search X and click" — leftover "click" is unknown until we see search_web
                if intent == "unknown" and is_bare_click_phrase(part):
                    intent = "click_text"
                    entities = {"element": ""}
                    confidence = 0.72
                elif intent == "unknown":
                    entities["unrecognized"] = part
                steps.append(
                    {
                        "intent": intent,
                        "entities": entities,
                        "confidence": confidence,
                    }
                )
                confidences.append(confidence)
            steps = _fill_empty_clicks_after_search(steps)
            primary = steps[0] if steps else {"intent": "unknown", "entities": {}, "confidence": 0.0}
            analysis = self.analyze(raw, enrich=False)
            return ParsedCommand(
                raw_text=raw,
                intent=primary["intent"],
                entities=primary.get("entities", {}),
                confidence=sum(confidences) / len(confidences) if confidences else 0.0,
                steps=steps,
                tokens=analysis["tokens"],
                lemmas=analysis["lemmas"],
                pos_tags=analysis["pos_tags"],
            )

        single = self._parse_single(raw)
        if single.intent == "fill_form":
            multi = self._split_multi_form_steps(raw)
            if len(multi) > 1:
                single.entities = dict(multi[0]["entities"])
                single.steps = multi
                return single
        single.steps = [
            {
                "intent": single.intent,
                "entities": single.entities,
                "confidence": single.confidence,
            }
        ]
        return single

    def _parse_single(self, text: str) -> ParsedCommand:
        analysis = self.analyze(text, enrich=False)
        lemmas = analysis["lemmas"]
        tokens = analysis["tokens"]
        lower = text.lower().strip()

        intent, confidence = self._classify_intent(lemmas, lower)
        entities = self._extract_entities(intent, text, analysis)

        # Light enrichment only when entity extraction looks weak
        if intent == "unknown" or (intent == "open_app" and not entities.get("app")):
            analysis = self.analyze(text, enrich=True)
            lemmas = analysis["lemmas"] or lemmas
            intent, confidence = self._classify_intent(lemmas, lower)
            entities = self._extract_entities(intent, text, analysis)

        if confidence < self.min_confidence and intent != "unknown":
            # Keep intent but flag low confidence for UI messaging
            entities["low_confidence"] = True

        if intent in ("open_app",) and not entities.get("app") and not entities.get("path"):
            intent, confidence = "unknown", 0.15
        if intent == "open_file" and not (entities.get("query") or entities.get("path")):
            intent, confidence = "unknown", 0.15
        if intent in ("click_text", "click_button") and not entities.get("element"):
            intent, confidence = "unknown", 0.15
        if intent == "fill_form" and not (entities.get("field") or entities.get("text")):
            intent, confidence = "unknown", 0.15
        if intent == "type_text" and not entities.get("text"):
            intent, confidence = "unknown", 0.15
        if intent == "search_web" and not entities.get("query"):
            intent, confidence = "unknown", 0.15
        if intent in ("copy_file", "move_file") and not (
            entities.get("source") and entities.get("destination")
        ):
            intent, confidence = "unknown", 0.15
        if intent == "run_workflow" and not entities.get("workflow"):
            intent, confidence = "unknown", 0.15

        return ParsedCommand(
            raw_text=text,
            intent=intent,
            entities=entities,
            confidence=confidence,
            tokens=tokens,
            lemmas=lemmas,
            pos_tags=analysis.get("pos_tags") or [],
        )

    def _extract_open_target(self, text: str) -> str:
        m = re.search(r"\b(?:open|launch|start|show)\s+(.+)$", text, re.I)
        target = (m.group(1) if m else "").strip(" \"'")
        target = re.split(r"\band\b", target, maxsplit=1, flags=re.I)[0].strip(" \"'")
        target = re.sub(r"^(?:the|my|a|an)\s+", "", target, flags=re.I).strip()
        return target

    def _many_websites(self, text: str) -> List[str]:
        """'open facebook, linkedin and youtube' -> the site names, when every word is a known site."""
        m = re.match(r"^(?:open|launch|start|go to|visit)\s+(.+)$", text, re.I)
        if not m:
            return []
        body = re.sub(
            r"\s+(?:in|on|as)\s+(?:(?:a|the|one|new|same|single|different|separate|multiple)\s+)*"
            r"(?:(?:google\s+)?chrome\s*)?(?:tabs?|windows?)?$", "", m.group(1).lower(),
        )
        words = [w for w in re.split(r"[\s,]+", body) if w not in ("and", "then", "open", "also", "")]
        sites: List[str] = []
        i = 0
        while i < len(words):
            for size in (3, 2, 1):
                name = " ".join(words[i:i + size])
                if self._match_website(name):
                    sites.append(name)
                    i += size
                    break
            else:
                return []
        return sites if len(sites) > 1 else []

    def _match_website(self, target: str) -> Optional[str]:
        t = " ".join((target or "").strip().lower().split())
        if not t:
            return None
        trimmed = re.sub(r"\s+(?:website|web\s*site|site|page)$", "", t).strip()
        for key in (t, trimmed):
            if key in self.websites:
                return self.websites[key]
        if _DOMAIN_TARGET_RE.match(t) and not _FILE_EXT_RE.search(t):
            exact = (target or "").strip()
            return exact if t.startswith(("http://", "https://")) else f"https://{exact}"
        return None

    def _match_app(self, target: str) -> Optional[str]:
        t = " ".join((target or "").strip().lower().split())
        if not t:
            return None
        trimmed = re.sub(r"\s+(?:app|application|program|browser)$", "", t).strip()
        for cand in (t, trimmed):
            if cand in _APP_ALIASES:
                return _APP_ALIASES[cand]
            first = cand.split()[0] if cand else ""
            if first in _APP_ALIASES:
                return _APP_ALIASES[first]
            if cand and find_installed_app(cand):
                return cand
        return None

    def _extract_site_search(self, text: str) -> Optional[Tuple[str, str]]:
        """Match 'search youtube for X' or 'search X on youtube' -> (url, query)."""
        t = " ".join((text or "").split()).strip()
        sites = "|".join(re.escape(s) for s in _SEARCH_SITE_URLS)
        m1 = re.match(
            rf"^\s*search\s+(?:on\s+)?(?P<site>{sites})\s+for\s+(?P<q>.+)$",
            t,
            re.I,
        )
        m2 = re.match(
            rf"^\s*search(?:\s+for)?\s+(?P<q>.+?)\s+(?:on|in)\s+(?P<site>{sites})\s*$",
            t,
            re.I,
        )
        m = m1 or m2
        if not m:
            return None
        site = m.group("site").strip().lower()
        q = m.group("q").strip(" \"'")
        tmpl = _SEARCH_SITE_URLS.get(site)
        if not tmpl or not q:
            return None
        return tmpl.format(q=quote_plus(q)), q

    def _split_multi_form_steps(self, text: str) -> List[Dict[str, Any]]:
        """Parse 'fill form name Ali email ali@example.com' into sequential fill_form steps."""
        m = re.match(
            r"^\s*(?:fill|complete)\s+(?:(?:the|a)\s+)?form\s+(?:with\s+)?(?P<body>.+)$",
            text,
            re.I,
        )
        if not m:
            return []
        body = m.group("body").strip()
        fields_pat = "|".join(_FORM_FIELD_NAMES)
        matches = list(re.finditer(rf"\b({fields_pat})\b", body, re.I))
        if len(matches) < 2:
            return []
        steps: List[Dict[str, Any]] = []
        for idx, hit in enumerate(matches):
            field = hit.group(1).lower()
            start = hit.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
            val = body[start:end].strip(" ,;:\"'-")
            val = re.sub(r"^(?:is|as|with|:|=)\s+", "", val, flags=re.I).strip()
            if val:
                steps.append(
                    {
                        "intent": "fill_form",
                        "entities": {"field": field, "text": val},
                        "confidence": 0.92,
                    }
                )
        return steps

    def _classify_intent(self, lemmas: List[str], lower: str) -> Tuple[str, float]:
        # The first word decides for commands that carry the user's own text
        if re.match(r"^(?:type|enter|write)\s+.+\s+(?:in|into)\s+(?:the\s+)?\S+(?:\s\S+)?\s+(?:field|box)$", lower):
            return "fill_form", 0.92
        if re.match(r"^(?:type|write|say|dictate)\s+\S", lower):
            return "type_text", 0.95
        if re.match(r"^(?:search|google)\s+\S", lower):
            return ("open_url", 0.93) if self._extract_site_search(lower) else ("search_web", 0.92)
        if _DOWNLOAD_RE.match(lower):
            return "download_file", 0.93
        if re.match(r"^(?:click|tap)\s+\S", lower):
            if parse_result_index(lower):
                return "click_text", 0.95
            if re.match(r"^(?:click|tap)\s+(?:on\s+)?(?:the\s+)?button\b", lower):
                return "click_button", 0.93
            return "click_text", 0.9
        if parse_key_combo(lower):
            return "press_key", 0.92
        # Copy / move / paste file (before generic "and" / open handling)
        if re.search(
            r"\b(copy|move|paste)\b.+\b(to|into|in)\b",
            lower,
        ) or re.search(r"\bcopy\b.+\band\s+paste\b", lower):
            if "move" in lemmas and "copy" not in lemmas and "paste" not in lemmas:
                return "move_file", 0.94
            return "copy_file", 0.94

        if re.search(r"\b(run|replay|execute)\s+(workflow|macro)\b", lower):
            return "run_workflow", 0.95
        # "run Morning Study Setup" / "execute Open Notepad Demo"
        m_run = re.search(r"\b(run|replay|execute)\s+(.+)$", lower)
        if m_run:
            name = m_run.group(2).strip()
            first = name.split()[0] if name else ""
            blocked = {
                "chrome",
                "notepad",
                "calculator",
                "calc",
                "firefox",
                "edge",
                "diagnostics",
                "system",
                "command",
                "test",
            }
            if name and first not in blocked and first not in _APP_ALIASES:
                return "run_workflow", 0.9

        if "scroll" in lemmas or lower.startswith("scroll"):
            return "scroll", 0.9
        if re.search(r"\b(minimize|minimise)\b", lower) or re.search(
            r"\bhide\s+(the\s+)?(screen|window|app)\b", lower
        ):
            return "minimize_window", 0.96
        if re.search(r"\b(restore|maximize|maximise|unminimize)\b", lower):
            return "restore_window", 0.95
        if any(w in lemmas for w in ("wait", "pause", "sleep")):
            return "wait", 0.93
        if re.search(r"\b((dai|ai)\s+)?stop(\s+now)?\b|^cancel( task)?$", lower):
            return "emergency_stop", 0.99
        if re.search(r"^(done|finish(ed)?|end task|that'?s all)$", lower):
            return "end_task", 0.96
        if re.search(
            r"\b(help me|log me in|walk me through|start (a |the )?task)\b", lower
        ) and not re.search(r"\b(click|type|open chrome|go to)\b", lower):
            return "start_task", 0.9
        if re.search(r"\b(log into|login to)\s+(my|the)\b", lower) and not re.search(
            r"\b(click|type|open chrome)\b", lower
        ):
            return "start_task", 0.88
        if re.search(r"\b(go back|back( a page)?)\b", lower) and "click" not in lower:
            return "browser_back", 0.93
        if re.search(r"\b(go forward|forward)\b", lower) and "click" not in lower:
            return "browser_forward", 0.9
        if re.search(r"\b(refresh|reload)\b", lower):
            return "browser_refresh", 0.92
        if re.search(r"\b(new tab|open (a )?tab)\b", lower):
            return "new_tab", 0.93
        if re.search(r"\b(close\s+(?:this\s+|the\s+|current\s+)?tab)\b", lower):
            return "close_tab", 0.93
        if re.search(r"\b(switch|next|previous)\s+tab\b", lower):
            return "switch_tab", 0.9
        if (
            re.search(r"\b(?:close|quit|exit|shut\s+down)\s+(?:the\s+|this\s+|current\s+)?(?:window|screen|app)\b", lower)
            or lower in ("close window", "close the window", "close this window", "exit window", "quit window")
        ):
            return "close_app", 0.95
        if re.search(r"\b(?:close|quit|exit|shut\s+down)\s+(.+)$", lower):
            m_cand = re.search(r"\b(?:close|quit|exit|shut\s+down)\s+(.+)$", lower)
            cand = m_cand.group(1).strip() if m_cand else ""
            first_c = cand.split()[0] if cand else ""
            if cand in _APP_ALIASES or first_c in _APP_ALIASES or any(k in lower for k in ("chrome", "notepad", "edge", "firefox", "word", "excel", "calc", "calculator", "terminal", "cmd", "code", "vscode", "explorer")):
                return "close_app", 0.93
        if re.search(r"\bplay\s+(music|a song|songs)\b", lower):
            return "open_url", 0.86
        if re.search(r"\b(go to|visit|navigate to)\s+\S+", lower):
            return "open_url", 0.92
        if parse_result_index(lower) and re.search(
            r"\b(click|tap|open|select|choose|pick|result|link|hit|"
            r"first|second|third|fourth|fifth|1st|2nd|3rd)\b",
            lower,
        ):
            return "click_text", 0.95
        # Priority 3: Explicit file / image / document / folder / extension cues only
        if re.search(r"\b(?:open|launch|show|start)\b", lower) and (
            _EXPLICIT_FILE_WORD_RE.search(lower) or _FILE_EXT_RE.search(lower)
        ):
            return "open_file", 0.94
        if any(w in lemmas for w in ("open", "launch", "start", "show")):
            target = self._extract_open_target(lower)
            if target in ("downloads", "documents", "desktop", "pictures"):
                return "open_file", 0.93
            # Priority 1: Known websites / web apps map (or explicit domain)
            if self._match_website(target):
                return "open_url", 0.95
            # Priority 2: Installed desktop applications
            if self._match_app(target):
                return "open_app", 0.92
            # Priority 4: Unknown target — clarify instead of guessing a file
            return "unknown", 0.25
        if self._extract_site_search(lower):
            return "open_url", 0.93
        if "search" in lemmas or re.search(r"^\s*google\s+\S+", lower):
            return "search_web", 0.9
        # SDS intents: click_button / fill_form (plus click_text alias)
        if re.search(r"\b(click|tap)\s+(?:on\s+)?(?:the\s+)?button\b", lower):
            return "click_button", 0.93
        if re.search(
            r"\b(fill|complete)\s+(?:(?:the|a)\s+)?form\b",
            lower,
        ) or re.search(
            r"\bfill\s+(?:(?:in|into|the)\s+)?(?P<field>.+?)\s+with\b",
            lower,
        ):
            return "fill_form", 0.92
        if any(w in lemmas for w in ("click", "tap")):
            return "click_text", 0.88
        if any(w in lemmas for w in ("type", "write", "fill", "say", "dictate")) or (
            "enter" in lemmas and not re.search(r"\bpress\s+enter\b", lower)
        ):
            return "type_text", 0.86
        return "unknown", 0.2

    def _extract_entities(
        self, intent: str, text: str, analysis: Dict[str, Any]
    ) -> Dict[str, Any]:
        entities: Dict[str, Any] = {}
        if intent == "download_file":
            entities["file"] = _DOWNLOAD_RE.match(text.strip()).group("file").strip()
        elif intent == "open_file":
            m = re.search(
                r"\b(?:open|launch|show|start)\s+(?:(?:the|my|a|an)\s+)?"
                r"(?:file|image|photo|picture|pic|document|folder|directory)?\s*[\"']?(?P<q>.+?)[\"']?\s*$",
                text,
                re.I,
            )
            query = (m.group("q") if m else "").strip(" \"'")
            query = re.split(r"\band\b", query, maxsplit=1, flags=re.I)[0].strip()
            # Strip leading/trailing type qualifiers ("open chatgpt image" -> "chatgpt")
            query = re.sub(
                r"^(?:file|image|photo|picture|pic|document|folder|directory)\s+",
                "",
                query,
                flags=re.I,
            ).strip()
            stripped_tail = re.sub(
                r"\s+(?:file|image|photo|picture|pic|document|folder|directory)$",
                "",
                query,
                flags=re.I,
            ).strip()
            if stripped_tail:
                query = stripped_tail
            entities["query"] = query
            entities["kind"] = "folder" if re.search(
                r"\bfolder|directory\b|^\s*open\s+(?:my\s+)?(?:downloads|documents|desktop|pictures)\s*$", text, re.I
            ) else "file"
            if re.search(r"\b(?:image|photo|picture|pic)\b", text, re.I):
                entities["file_hint"] = "image"
            # Direct path / extension hint
            path_m = re.search(
                r"([A-Za-z]:\\[^\"]+|/[^\"]+|\S+\.(?:pdf|docx?|xlsx?|pptx?|txt|png|jpg|jpeg|gif|webp|bmp|svg|csv|zip))",
                text,
                re.I,
            )
            if path_m:
                entities["path"] = path_m.group(1)
        elif intent == "open_app":
            app = self._extract_open_target(text)
            for chunk in analysis.get("noun_chunks") or []:
                cleaned = re.sub(
                    r"^(open|launch|start|show)\s+", "", chunk.strip(), flags=re.I
                ).strip()
                key = cleaned.lower()
                if key in _APP_ALIASES or (key and key.split()[0] in _APP_ALIASES):
                    app = cleaned
                    break
            matched_app = self._match_app(app)
            entities["app"] = matched_app or ""
            entities["query"] = app
        elif intent in ("click_text", "click_button"):
            m = re.search(
                r"\b(?:click|tap|open|select|choose|pick|press)\s+"
                r"(?:on\s+)?(?:the\s+)?(?:button\s+)?(.+)$",
                text,
                re.I,
            )
            element = (m.group(1) if m else "").strip(" \"'")
            element = re.sub(r"^(?:on\s+)?(?:the\s+)?", "", element, flags=re.I).strip()
            element = re.sub(r"\s+(buttons?|btn|links?|icons?)$", "", element, flags=re.I).strip()
            idx = parse_result_index(text) or parse_result_index(element)
            if idx:
                entities.update(ranked_result_entities(idx))
            else:
                entities["element"] = element
            if intent == "click_button":
                entities["element_type"] = "button"
        elif intent == "fill_form" and re.match(r"^\s*(?:type|enter|write)\b", text, re.I):
            m = re.match(
                r"^\s*(?:type|enter|write)\s+(?P<text>.+)\s+(?:in|into)\s+(?:the\s+)?"
                r"(?P<field>\S+(?:\s\S+)?)\s+(?:field|box)$",
                text,
                re.I,
            )
            entities["field"] = m.group("field").strip(" \"'") if m else ""
            entities["text"] = m.group("text").strip(" \"'") if m else ""
        elif intent == "fill_form":
            m = re.search(
                r"\bfill\s+(?:(?:in|into|the)\s+)?(?P<field>.+?)\s+with\s+[\"']?(?P<text>.+?)[\"']?\s*$",
                text,
                re.I,
            )
            if m:
                entities["field"] = m.group("field").strip(" \"'")
                entities["text"] = (m.group("text") or "").strip(" \"'")
            else:
                m2 = re.search(
                    r"\b(?:fill|complete)\s+(?:(?:the|a)\s+)?form\s+(?:with\s+)?[\"']?(?P<text>.+?)[\"']?\s*$",
                    text,
                    re.I,
                )
                entities["field"] = ""
                entities["text"] = (m2.group("text") if m2 else "").strip(" \"'")
        elif intent == "type_text":
            m = re.search(
                r"\b(?:type|enter|write|fill|say|dictate)\s+(?:(?:in|into|the)\s+(?P<field>.+?)\s+with\s+)?[\"']?(?P<text>.+?)[\"']?\s*$",
                text,
                re.I,
            )
            if m:
                if m.groupdict().get("field"):
                    entities["field"] = m.group("field").strip()
                entities["text"] = (m.group("text") or "").strip(" \"'")
            else:
                entities["text"] = ""
        elif intent == "search_web":
            m = re.search(r"\b(?:search(?:\s+for)?|google)\s+(.+)$", text, re.I)
            q = (m.group(1) if m else "").strip(" \"'")
            q = re.sub(r"\s+(?:on|in)\s+google\s*$", "", q, flags=re.I).strip(" \"'")
            entities["query"] = q
        elif intent == "open_url":
            site_search = self._extract_site_search(text)
            target = self._extract_open_target(text)
            mapped_url = self._match_website(target)
            if site_search:
                entities["url"] = site_search[0]
                entities["query"] = site_search[1]
            elif re.search(r"\bplay\s+(music|a song|songs)\b", text, re.I):
                entities["url"] = "https://music.youtube.com"
                entities["query"] = "music"
            elif mapped_url:
                entities["url"] = mapped_url
                entities["query"] = target
            else:
                nav_m = re.search(r"\b(?:go to|visit|navigate to)\s+(.+)$", text, re.I)
                nav_target = (nav_m.group(1) if nav_m else "").strip(" \"'")
                nav_mapped = self._match_website(nav_target) if nav_target else None
                if nav_mapped:
                    entities["url"] = nav_mapped
                    entities["query"] = nav_target
                else:
                    m = re.search(
                        r"\b(?:go to|visit|navigate to|open|search)\s+(?P<url>\S+)",
                        text,
                        re.I,
                    )
                    url = (m.group("url") if m else "").strip(" \"'")
                    entities["url"] = url
                    entities["query"] = url
        elif intent == "unknown":
            if re.match(r"^\s*(?:open|launch|start|show)\s+\S+", text, re.I):
                target = self._extract_open_target(text)
                if target:
                    entities["unresolved_open"] = target
        elif intent == "switch_tab":
            entities["which"] = "previous" if re.search(r"\bprev|previous\b", text, re.I) else "next"
        elif intent == "start_task":
            entities["goal"] = text
        elif intent == "close_app":
            m = re.search(r"\b(?:close|quit|exit|shut\s+down)\s+(.+)$", text, re.I)
            raw_target = (m.group(1) if m else "").strip(" \"'.,!?")
            low = raw_target.lower()
            if low in ("the window", "this window", "window", "current window", "the app", "this app", "the screen", "this screen"):
                entities["app"] = "__focused__"
                entities["target"] = "window"
            elif low in _APP_ALIASES:
                entities["app"] = _APP_ALIASES[low]
            else:
                first = low.split()[0] if low else ""
                entities["app"] = _APP_ALIASES.get(first, low)
        elif intent == "minimize_window":
            m = re.search(r"\b(?:minimize|minimise|hide)\s+(.+)$", text, re.I)
            if m:
                raw_target = m.group(1).strip(" \"'.,!?").lower()
                if raw_target in ("the window", "this window", "window", "the screen", "screen", "the app", "app"):
                    entities["app"] = "__focused__"
                elif raw_target in _APP_ALIASES:
                    entities["app"] = _APP_ALIASES[raw_target]
                else:
                    first = raw_target.split()[0] if raw_target else ""
                    entities["app"] = _APP_ALIASES.get(first, raw_target)
        elif intent == "press_key":
            entities["key"] = parse_key_combo(text) or "enter"
        elif intent == "scroll":
            m = re.search(
                r"\bscroll\s+(?:a\s+little\s+)?(?P<direction>up|down|left|right)"
                r"(?:\s+a\s+little)?(?:\s+(?P<amount>\d+))?",
                text,
                re.I,
            )
            entities["direction"] = (m.group("direction") if m else "down").lower()
            if m and m.group("amount"):
                entities["amount"] = int(m.group("amount"))
            elif re.search(r"\ba\s+little\b", text, re.I):
                entities["amount"] = 2
            else:
                entities["amount"] = 3
        elif intent == "wait":
            entities["seconds"] = parse_wait_seconds(text)
        elif intent == "run_workflow":
            m = re.search(
                r"\b(?:run|replay|execute)\s+(?:workflow|macro)\s+(.+)$",
                text,
                re.I,
            )
            if not m:
                m = re.search(r"\b(?:run|replay|execute)\s+(.+)$", text, re.I)
            name = (m.group(1) if m else "").strip(" \"'")
            name = re.sub(r"^(workflow|macro)\s+", "", name, flags=re.I).strip()
            entities["workflow"] = name
        elif intent in ("copy_file", "move_file"):
            src, dst = self._parse_copy_move(text)
            entities["source"] = src
            entities["destination"] = dst
        if analysis.get("spacy_ents"):
            entities["ner"] = analysis["spacy_ents"]
        return entities

    def correct_spelling(self, text: str) -> str:
        """Enhanced mode: repair misspelled command words, app and site names (offline)."""
        words = " ".join((text or "").split()).split()
        if not words:
            return ""
        verbs = ["open", "launch", "close", "search", "click", "type", "press", "scroll",
                 "wait", "run", "copy", "move", "download", "minimize", "restore", "refresh"]
        names = [n for n in list(_APP_ALIASES) + list(self.websites) if " " not in n and len(n) > 3]
        hit = difflib.get_close_matches(words[0].lower(), verbs, n=1, cutoff=0.7)
        if not hit:
            return ""
        fixed = [hit[0]]
        for word in words[1:]:
            near = [] if hit[0] in ("type", "search", "click", "run", "copy", "move", "download") else (
                difflib.get_close_matches(word.lower(), names, n=1, cutoff=0.75)
            )
            fixed.append(near[0] if near else word)
        out = " ".join(fixed)
        return out if out.lower() != " ".join(words).lower() else ""

    def _parse_copy_move(self, text: str) -> Tuple[str, str]:
        """Extract source and destination from copy/move/paste phrases."""
        patterns = [
            # copy file X and paste it to Y
            r"\b(?:copy|paste)\s+(?:(?:the|a|an|my)\s+)?(?:file|folder|document)?\s*"
            r"[\"']?(?P<source>.+?)[\"']?\s+and\s+paste(?:\s+it)?\s+(?:to|into|in)\s+"
            r"[\"']?(?P<dest>.+?)[\"']?\s*$",
            # copy file X to Y / move file X to Y / paste file X to Y
            r"\b(?:copy|move|paste)\s+(?:(?:the|a|an|my)\s+)?(?:file|folder|document)?\s*"
            r"[\"']?(?P<source>.+?)[\"']?\s+(?:to|into|in)\s+"
            r"[\"']?(?P<dest>.+?)[\"']?\s*$",
            # copy X to Y (no file keyword)
            r"\b(?:copy|move|paste)\s+[\"']?(?P<source>.+?)[\"']?\s+(?:to|into|in)\s+"
            r"[\"']?(?P<dest>.+?)[\"']?\s*$",
        ]
        for pat in patterns:
            m = re.search(pat, text, re.I)
            if m:
                src = m.group("source").strip(" \"'")
                dst = m.group("dest").strip(" \"'")
                src = re.sub(r"^(file|folder|document)\s+", "", src, flags=re.I).strip()
                dst = re.sub(r"^(file|folder|document|the|my)\s+", "", dst, flags=re.I).strip()
                # Drop trailing "it" from awkward speech
                src = re.sub(r"\s+it$", "", src, flags=re.I).strip()
                return src, dst
        return "", ""
