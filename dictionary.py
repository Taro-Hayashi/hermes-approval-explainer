"""Two-layer approval explanation dictionary (user overrides + bundled locales).

Lookup order:
1. User dictionary: exact normalized command (``match_type == "command"``)
2. User dictionary: exact normalized Hermes rule name (``match_type == "rule"``)
3. Bundled locale dictionary: exact normalized command
4. Bundled locale dictionary: exact normalized Hermes rule name
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol, Tuple

if __package__:
    from .i18n import load_locale_bundle, normalize_language_code
    from .normalizer import normalize_command, normalize_rule_key
else:  # pragma: no cover
    from i18n import load_locale_bundle, normalize_language_code  # type: ignore[no-redef]
    from normalizer import normalize_command, normalize_rule_key  # type: ignore[no-redef]

STATE_KEY = "user_dictionary"
VALID_RISKS = ("low", "medium", "high", "critical")
VALID_REVERSIBILITY = ("reversible", "partially_reversible", "irreversible", "unknown")
VALID_MATCH_TYPES = ("command", "rule")


class StateStore(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...
    def set(self, key: str, value: Any) -> None: ...


class InMemoryStateStore:
    """Fallback store used in unit tests or headless dry runs."""

    def __init__(self) -> None:
        self._data: Dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_risk(value: Any) -> str:
    val = str(value or "").strip().lower()
    return val if val in VALID_RISKS else "medium"


def _clean_reversibility(value: Any) -> str:
    val = str(value or "").strip().lower()
    return val if val in VALID_REVERSIBILITY else "unknown"


def _clean_match_type(value: Any) -> str:
    val = str(value or "").strip().lower()
    return val if val in VALID_MATCH_TYPES else "command"


def _normalize_storage_key(match_type: str, raw_key: str) -> str:
    if match_type == "rule":
        return normalize_rule_key(raw_key)
    return normalize_command(raw_key) or raw_key.strip()


def _bucket_key(match_type: str, key: str) -> str:
    return f"{match_type}:{key}"


class ApprovalDictionary:
    """Manages bundled + user-saved explanations per language."""

    def __init__(self, state_store: Optional[StateStore] = None) -> None:
        self._store: StateStore = state_store if state_store is not None else InMemoryStateStore()

    def _load_user_raw(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        raw = self._store.get(STATE_KEY, {})
        if not isinstance(raw, dict):
            return {}
        result: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for lang, entries in raw.items():
            if isinstance(lang, str) and isinstance(entries, dict):
                result[lang] = {
                    k: dict(v)
                    for k, v in entries.items()
                    if isinstance(k, str) and isinstance(v, dict)
                }
        return result

    def _save_user_raw(self, data: Dict[str, Dict[str, Dict[str, Any]]]) -> None:
        self._store.set(STATE_KEY, data)

    def lookup(
        self,
        *,
        command: str,
        description: str,
        language: str,
    ) -> Optional[Dict[str, Any]]:
        """Look up an explanation from user dictionary first, then bundled locales."""
        norm_lang = normalize_language_code(language) or "en"
        base_lang = norm_lang.split("-", 1)[0]
        norm_cmd = normalize_command(command)
        norm_rule = normalize_rule_key(description)

        user_all = self._load_user_raw()
        lang_candidates: List[str] = [norm_lang]
        if base_lang not in lang_candidates:
            lang_candidates.append(base_lang)
        if "en" not in lang_candidates:
            lang_candidates.append("en")

        # 1 & 2. User dictionary (command match first, then rule match)
        for cand_lang in lang_candidates:
            bucket = user_all.get(cand_lang) or {}
            if norm_cmd:
                entry = bucket.get(_bucket_key("command", norm_cmd))
                if entry:
                    return self._format_hit(
                        entry,
                        source="user_dictionary",
                        matched_key=norm_cmd,
                        match_type="command",
                        entry_language=cand_lang,
                        normalized_command=norm_cmd,
                        normalized_rule=norm_rule,
                    )
            if norm_rule:
                entry = bucket.get(_bucket_key("rule", norm_rule))
                if entry:
                    return self._format_hit(
                        entry,
                        source="user_dictionary",
                        matched_key=norm_rule,
                        match_type="rule",
                        entry_language=cand_lang,
                        normalized_command=norm_cmd,
                        normalized_rule=norm_rule,
                    )

        # 3 & 4. Bundled locale dictionary
        bundle = load_locale_bundle(norm_lang)
        bundled_commands = {
            " ".join(k.split()): v
            for k, v in (bundle.get("commands") or {}).items()
            if isinstance(k, str) and isinstance(v, dict)
        }
        bundled_rules = {
            normalize_rule_key(k): v
            for k, v in (bundle.get("rules") or {}).items()
            if isinstance(k, str) and isinstance(v, dict)
        }

        if norm_cmd and norm_cmd in bundled_commands:
            return self._format_hit(
                bundled_commands[norm_cmd],
                source="builtin_dictionary",
                matched_key=norm_cmd,
                match_type="command",
                entry_language=bundle["locale_code"],
                normalized_command=norm_cmd,
                normalized_rule=norm_rule,
            )

        if norm_rule and norm_rule in bundled_rules:
            return self._format_hit(
                bundled_rules[norm_rule],
                source="builtin_dictionary",
                matched_key=norm_rule,
                match_type="rule",
                entry_language=bundle["locale_code"],
                normalized_command=norm_cmd,
                normalized_rule=norm_rule,
            )

        return None

    def _format_hit(
        self,
        entry: Dict[str, Any],
        *,
        source: str,
        matched_key: str,
        match_type: str,
        entry_language: str,
        normalized_command: str,
        normalized_rule: str,
    ) -> Dict[str, Any]:
        return {
            "summary": str(entry.get("summary") or "").strip(),
            "impact": str(entry.get("impact") or "").strip(),
            "reversibility": _clean_reversibility(entry.get("reversibility")),
            "risk": _clean_risk(entry.get("risk")),
            "source": source,
            "matched_key": matched_key,
            "match_type": match_type,
            "entry_language": entry_language,
            "normalized_command": normalized_command,
            "normalized_rule": normalized_rule,
            "sample_command": str(entry.get("sample_command") or ""),
            "updated_at": str(entry.get("updated_at") or ""),
        }

    def save_entry(
        self,
        *,
        language: str,
        match_type: str,
        key: str,
        summary: str,
        impact: str = "",
        reversibility: str = "unknown",
        risk: str = "medium",
        sample_command: str = "",
        rule: str = "",
    ) -> Dict[str, Any]:
        """Insert or update a user dictionary entry."""
        norm_lang = normalize_language_code(language) or "en"
        mtype = _clean_match_type(match_type)
        norm_key = _normalize_storage_key(mtype, key)
        if not norm_key:
            raise ValueError("Dictionary key must not be empty")
        clean_summary = str(summary or "").strip()
        if not clean_summary:
            raise ValueError("Summary must not be empty")

        record = {
            "key": norm_key,
            "match_type": mtype,
            "language": norm_lang,
            "summary": clean_summary[:500],
            "impact": str(impact or "").strip()[:500],
            "reversibility": _clean_reversibility(reversibility),
            "risk": _clean_risk(risk),
            "sample_command": str(sample_command or "").strip()[:300],
            "rule": str(rule or "").strip()[:200],
            "updated_at": _now_iso(),
            "updated_ts": time.time(),
        }

        data = self._load_user_raw()
        bucket = data.setdefault(norm_lang, {})
        bucket[_bucket_key(mtype, norm_key)] = record
        self._save_user_raw(data)
        return record

    def delete_entry(self, *, language: str, match_type: str, key: str) -> bool:
        """Delete one user dictionary entry. Returns True if it existed."""
        norm_lang = normalize_language_code(language) or "en"
        mtype = _clean_match_type(match_type)
        norm_key = _normalize_storage_key(mtype, key)
        data = self._load_user_raw()
        bucket = data.get(norm_lang)
        if not bucket:
            return False
        bkey = _bucket_key(mtype, norm_key)
        if bkey not in bucket:
            # Also try the raw key as stored in case normalization changed.
            alt_bkey = _bucket_key(mtype, key.strip())
            if alt_bkey not in bucket:
                return False
            bkey = alt_bkey
        del bucket[bkey]
        if not bucket:
            del data[norm_lang]
        self._save_user_raw(data)
        return True

    def list_user_entries(self, *, language: Optional[str] = None) -> List[Dict[str, Any]]:
        """List saved user dictionary entries, newest first."""
        data = self._load_user_raw()
        target = normalize_language_code(language) if language else ""
        items: List[Dict[str, Any]] = []
        for lang, bucket in data.items():
            if target and lang != target:
                continue
            for rec in bucket.values():
                items.append({**rec, "language": lang})
        items.sort(key=lambda r: float(r.get("updated_ts") or 0.0), reverse=True)
        return items

    def list_builtin_summary(self, *, language: str) -> Tuple[str, int, int]:
        """Return ``(locale_code, command_count, rule_count)`` for bundled dictionary."""
        bundle = load_locale_bundle(language)
        return (
            bundle["locale_code"],
            len(bundle.get("commands") or {}),
            len(bundle.get("rules") or {}),
        )
