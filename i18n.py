"""Locale resolution and YAML catalog loading for approval-explainer.

Language precedence:
1. Explicit plugin setting ``language`` (when not ``"auto"`` / empty)
2. Hermes ``display.language`` from ``config.yaml`` (via public ``hermes_cli.config``)
3. Fallback: ``"en"``

All UI strings and built-in dictionary entries live in ``locales/<lang>.yaml`` so
new languages can be added without changing Python or JavaScript code.
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_LOCALES_DIR = Path(__file__).resolve().parent / "locales"
_LANG_ID_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")


def _load_yaml_file(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8-sig")
    try:
        from hermes_yaml import safe_load  # type: ignore[import-not-found]
        data = safe_load(text)
    except ImportError:
        import yaml  # type: ignore[import-untyped]
        data = yaml.safe_load(text)
    return data if isinstance(data, dict) else {}


def normalize_language_code(value: Any) -> str:
    """Normalize a BCP-47 tag (e.g. ``ja_JP`` -> ``ja-jp``), or ``""`` if invalid."""
    if not isinstance(value, str):
        return ""
    cleaned = value.strip().lower().replace("_", "-")
    if not cleaned or cleaned == "auto":
        return ""
    if _LANG_ID_RE.match(cleaned):
        return cleaned
    return ""


def read_explicit_hermes_display_language() -> str:
    """Read ``display.language`` only when explicitly set in the user's config.yaml."""
    try:
        from hermes_cli.config import read_raw_config  # type: ignore[import-not-found]
        cfg = read_raw_config() or {}
        display = cfg.get("display")
        if isinstance(display, dict):
            return normalize_language_code(display.get("language"))
    except Exception:
        logger.debug("Could not read raw Hermes display.language", exc_info=True)
    return ""


def read_hermes_display_language() -> str:
    """Read effective ``display.language`` from Hermes config using the public config API."""
    try:
        from hermes_cli.config import load_config_readonly  # type: ignore[import-not-found]
        cfg = load_config_readonly() or {}
        display = cfg.get("display")
        if isinstance(display, dict):
            return normalize_language_code(display.get("language"))
    except Exception:
        logger.debug("Could not read Hermes display.language", exc_info=True)
    return ""


def resolve_language(
    configured: Any = "auto",
    *,
    client_language: Any = "",
    fallback: str = "en",
) -> str:
    """Resolve the active target language code:
    1. Explicit plugin setting ``language`` (when not ``auto``)
    2. Explicitly configured Hermes ``display.language`` in config.yaml
    3. Connected Desktop/Webapp client language (when Hermes display.language is default/unset)
    4. Effective Hermes ``display.language`` -> ``en``
    """
    explicit = normalize_language_code(configured)
    if explicit:
        return explicit
    hermes_explicit = read_explicit_hermes_display_language()
    if hermes_explicit:
        return hermes_explicit
    client = normalize_language_code(client_language)
    if client:
        return client
    hermes_lang = read_hermes_display_language()
    if hermes_lang:
        return hermes_lang
    return normalize_language_code(fallback) or "en"


def locale_candidates(lang: str) -> list[str]:
    """Ordered fallback chain of locale filenames (e.g. ``ja-jp`` -> ``['ja-jp', 'ja', 'en']``)."""
    norm = normalize_language_code(lang) or "en"
    candidates = [norm]
    if "-" in norm:
        base = norm.split("-", 1)[0]
        if base not in candidates:
            candidates.append(base)
    if "en" not in candidates:
        candidates.append("en")
    return candidates


def available_locales(locales_dir: Optional[Path] = None) -> list[str]:
    """List locale codes shipped in ``locales/``."""
    root = locales_dir or _LOCALES_DIR
    if not root.is_dir():
        return []
    return sorted(p.stem.lower() for p in root.glob("*.yaml") if p.is_file())


@lru_cache(maxsize=32)
def _load_locale_cached(locales_dir_str: str, lang: str) -> Dict[str, Any]:
    path = Path(locales_dir_str) / f"{lang}.yaml"
    if not path.is_file():
        return {}
    try:
        return _load_yaml_file(path)
    except Exception:
        logger.warning("approval-explainer: failed to load locale %s", path, exc_info=True)
        return {}


def load_locale_bundle(lang: str, *, locales_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load UI strings and built-in dictionary for ``lang``, merged over English fallback."""
    root = locales_dir or _LOCALES_DIR
    root_str = str(root)
    en_data = _load_locale_cached(root_str, "en")

    chosen_lang = "en"
    lang_data: Dict[str, Any] = {}
    for candidate in locale_candidates(lang):
        if candidate == "en":
            break
        loaded = _load_locale_cached(root_str, candidate)
        if loaded:
            chosen_lang = candidate
            lang_data = loaded
            break

    ui = {**(en_data.get("ui") or {}), **(lang_data.get("ui") or {})}
    rules = {**(en_data.get("rules") or {}), **(lang_data.get("rules") or {})}
    commands = {**(en_data.get("commands") or {}), **(lang_data.get("commands") or {})}
    language_name = str(lang_data.get("language_name") or en_data.get("language_name") or lang or "English")
    if chosen_lang == "en" and normalize_language_code(lang) not in {"", "en"}:
        # Unknown locale without a YAML pack: still tell the LLM to respond in the user's code.
        language_name = normalize_language_code(lang)

    return {
        "requested_language": normalize_language_code(lang) or "en",
        "locale_code": chosen_lang,
        "language_name": language_name,
        "ui": ui,
        "rules": rules,
        "commands": commands,
    }
