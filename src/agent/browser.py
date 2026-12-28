"""Browser actions via keyboard — works for Chrome/Edge without a hard-coded site."""

from __future__ import annotations

import re
from typing import Any, Dict, List
from urllib.parse import quote_plus

from src.config import load_websites_map


def ensure_url(raw: str) -> str:
    t = (raw or "").strip()
    if not t:
        return ""
    if t.startswith(("http://", "https://")):
        return t
    sites = load_websites_map()
    low = " ".join(t.lower().split())
    if low in sites:
        return sites[low]
    if " " not in t and "." in t:
        return "https://" + t.lstrip("/")
    return f"https://www.google.com/search?q={quote_plus(t)}"


def split_sites(raw: str) -> List[str]:
    """'facebook, linkedin' -> two sites. A single long URL may hold commas, so it stays whole."""
    t = (raw or "").strip()
    return [p for p in re.split(r"\s*,\s+" if "://" in t else r"\s*,\s*", t) if p.strip(" ,")]


def apply_browser(automation, action_type: str, params: Dict[str, Any]) -> Dict[str, Any]:
    kind = (action_type or "").upper()
    if kind == "OPEN_URL":
        raw = str(params.get("url") or params.get("query") or params.get("host") or "")
        sites = split_sites(raw)
        if len(sites) > 1:
            return automation.open_tabs([ensure_url(s) for s in sites])
        url = ensure_url(raw)
        if not url:
            raise RuntimeError("No URL to open.")
        return automation.open_url(url)
    if kind == "BACK":
        return automation.press("alt+left")
    if kind == "FORWARD":
        return automation.press("alt+right")
    if kind == "REFRESH":
        return automation.press("f5")
    if kind == "NEW_TAB":
        return automation.press("ctrl+t")
    if kind == "CLOSE_TAB":
        return automation.press("ctrl+w")
    if kind == "SWITCH_TAB":
        which = str(params.get("which") or params.get("direction") or "next").lower()
        if "prev" in which or "previous" in which or which == "left":
            return automation.press("ctrl+shift+tab")
        return automation.press("ctrl+tab")
    if kind == "CLOSE_APP":
        return automation.press("alt+f4")
    raise RuntimeError(f"Unsupported browser action: {action_type}")
