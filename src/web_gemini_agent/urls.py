"""URL helpers shared by the Studio browser, dispatcher, and webchat runtime."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

GEMINI_HOST = "gemini.google.com"
GEMINI_APP_URL = "https://gemini.google.com/app"
GEMINI_GEMS_CREATE_URL = "https://gemini.google.com/gems/create"
GEMINI_GEMS_VIEW_URL = "https://gemini.google.com/gems/view"
GEMINI_SKILLS_URL = "https://gemini.google.com/customize/skills"

_USER_PREFIX = r"(?:/u/\d+)?"
_USER_PREFIX_CAPTURE = re.compile(r"^(/u/\d+)(?=/|$)")
_APP_START_RE = re.compile(rf"^{_USER_PREFIX}/app/?$")
_APP_CHAT_RE = re.compile(rf"^{_USER_PREFIX}/app/([A-Za-z0-9_-]{{1,128}})/?$")
_GEM_START_RE = re.compile(rf"^{_USER_PREFIX}/gem/([A-Za-z0-9_-]{{1,128}})/?$")
_GEM_CHAT_RE = re.compile(rf"^{_USER_PREFIX}/gem/([A-Za-z0-9_-]{{1,128}})/([A-Za-z0-9_-]{{1,128}})/?$")
_GEM_EDIT_RE = re.compile(rf"^{_USER_PREFIX}/gems/edit/([A-Za-z0-9_-]{{1,128}})/?$")
_GEM_MANAGE_RE = re.compile(rf"^{_USER_PREFIX}/gems(?:/(?:create|view|edit/[A-Za-z0-9_-]{{1,128}}))?/?$")
_SKILLS_MANAGE_RE = re.compile(rf"^{_USER_PREFIX}/customize/skills(?:/[A-Za-z0-9_-]{{1,128}})?/?$")


def _extract_user_prefix(path: str) -> str:
    match = _USER_PREFIX_CAPTURE.match(path or "")
    return match.group(1) if match else ""


def _split_gemini(value, *, allow_query=False):
    if not isinstance(value, str) or not value or any(ch in value for ch in ("\r", "\n", "\x00")):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc != GEMINI_HOST:
        return None
    if not allow_query and (parsed.query or parsed.fragment):
        return None
    return parsed


def normalize_gemini_url(value: str) -> str:
    """Normalize a valid Gemini URL by stripping query/fragment and any trailing slash."""
    parsed = _split_gemini(value.strip() if isinstance(value, str) else "", allow_query=True)
    if parsed is None:
        return ""
    path = parsed.path.rstrip("/")
    return f"https://{GEMINI_HOST}{path}" if path else ""


def normalize_gemini_conversation_url(value: str) -> str:
    """Return a normalized Gemini URL only when it points to an /app/ or /gem/ path."""
    clean = normalize_gemini_url(value)
    return clean if clean and ("/app/" in clean or "/gem/" in clean) else ""


def is_gemini_start_url(value: str) -> bool:
    """True for a canonical fresh-conversation entry page (/app or /gem/<id>)."""
    parsed = _split_gemini(value)
    if parsed is None:
        return False
    return bool(_APP_START_RE.fullmatch(parsed.path) or _GEM_START_RE.fullmatch(parsed.path))


def is_gemini_conversation_url(value: str) -> bool:
    """True for a canonical bound conversation URL (/app/<chat> or /gem/<gem>/<chat>)."""
    parsed = _split_gemini(value)
    if parsed is None:
        return False
    return bool(_APP_CHAT_RE.fullmatch(parsed.path) or _GEM_CHAT_RE.fullmatch(parsed.path))


def is_gemini_gem_url(value: str) -> bool:
    """True for a canonical Gem landing URL (/gem/<gem_id>, without a specific chat id)."""
    parsed = _split_gemini(value)
    if parsed is None:
        return False
    return bool(_GEM_START_RE.fullmatch(parsed.path))


def is_gemini_gem_management_url(value: str) -> bool:
    """True for Gem listing, creation, or editing pages (tolerating locale query params)."""
    parsed = _split_gemini(value, allow_query=True)
    if parsed is None:
        return False
    return bool(_GEM_MANAGE_RE.fullmatch(parsed.path))


def is_gemini_skills_url(value: str) -> bool:
    """True for Gemini Web Skill management/creation pages (/customize/skills)."""
    parsed = _split_gemini(value, allow_query=True)
    if parsed is None:
        return False
    return bool(_SKILLS_MANAGE_RE.fullmatch(parsed.path))


def is_gemini_page_url(value: str) -> bool:
    """True for any Gemini chat, Gem, Gem management, or Skill management page."""
    canonical = normalize_gemini_url(value)
    return (is_gemini_start_url(canonical) or is_gemini_conversation_url(canonical)
            or is_gemini_gem_management_url(value) or is_gemini_skills_url(value))


def extract_gem_id(value: str) -> str:
    """Return the Gem id from /gem/<id>, /gem/<id>/<chat>, or /gems/edit/<id>, else ''."""
    parsed = _split_gemini(value.strip() if isinstance(value, str) else "", allow_query=True)
    if parsed is None:
        return ""
    match = (
        _GEM_START_RE.fullmatch(parsed.path)
        or _GEM_CHAT_RE.fullmatch(parsed.path)
        or _GEM_EDIT_RE.fullmatch(parsed.path)
    )
    return match.group(1) if match else ""


def gem_start_url_from_any(value: str) -> str:
    """Convert /gem/<id>, /gem/<id>/<chat>, or /gems/edit/<id> into its canonical /gem/<id> start URL."""
    parsed = _split_gemini(value.strip() if isinstance(value, str) else "", allow_query=True)
    if parsed is None:
        return ""
    match = re.fullmatch(r"^((?:/u/\d+)?/gem/[A-Za-z0-9_-]{1,128})(?:/[A-Za-z0-9_-]{1,128})?/?$", parsed.path)
    if match:
        return f"https://{GEMINI_HOST}{match.group(1)}"
    edit_match = re.fullmatch(r"^((?:/u/\d+)?)/gems/edit/([A-Za-z0-9_-]{1,128})/?$", parsed.path)
    if edit_match:
        return f"https://{GEMINI_HOST}{edit_match.group(1)}/gem/{edit_match.group(2)}"
    return ""


def is_gemini_app_start_url(value: str) -> bool:
    """True for a fresh /app entry page (/app or /u/<n>/app)."""
    parsed = _split_gemini(value, allow_query=True)
    if parsed is None:
        return False
    return bool(_APP_START_RE.fullmatch(parsed.path))


def is_matching_gemini_start_url(target_url: str, current_url: str) -> bool:
    """True if current_url satisfies target_url as a fresh start page, tolerating /u/<n> when target omits it."""
    target = _split_gemini(target_url, allow_query=True)
    current = _split_gemini(current_url, allow_query=True)
    if target is None or current is None:
        return False
    t_path = target.path.rstrip("/")
    c_path = current.path.rstrip("/")
    if not (is_gemini_start_url(f"https://{GEMINI_HOST}{t_path}") and is_gemini_start_url(f"https://{GEMINI_HOST}{c_path}")):
        return False
    if t_path == c_path:
        return True
    t_prefix = _extract_user_prefix(t_path)
    if t_prefix:
        return False
    if t_path == "/app":
        return bool(_APP_START_RE.fullmatch(c_path))
    t_gem = _GEM_START_RE.fullmatch(t_path)
    c_gem = _GEM_START_RE.fullmatch(c_path)
    return bool(t_gem and c_gem and t_gem.group(1) == c_gem.group(1))


def is_matching_new_chat_transition(start_url: str, current_url: str) -> bool:
    """True if current_url is a newly created chat started from start_url."""
    start = _split_gemini(start_url, allow_query=True)
    current = _split_gemini(current_url, allow_query=True)
    if start is None or current is None:
        return False
    start_prefix = _extract_user_prefix(start.path)
    if start_prefix and _extract_user_prefix(current.path) != start_prefix:
        return False
    if _APP_START_RE.fullmatch(start.path):
        return bool(_APP_CHAT_RE.fullmatch(current.path))
    gem_match = _GEM_START_RE.fullmatch(start.path)
    if gem_match:
        gem_id = gem_match.group(1)
        chat_match = _GEM_CHAT_RE.fullmatch(current.path)
        if chat_match and chat_match.group(1) == gem_id:
            return True
        # Some Gemini builds redirect a new Gem conversation to /app/<chat_id>.
        if _APP_CHAT_RE.fullmatch(current.path):
            return True
    return False
