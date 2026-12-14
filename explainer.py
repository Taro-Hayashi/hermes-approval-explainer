"""Explain pending Hermes approval requests via dictionary + LLM fallback."""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Optional

if __package__:
    from .dictionary import ApprovalDictionary, VALID_REVERSIBILITY, VALID_RISKS
    from .i18n import load_locale_bundle, resolve_language
    from .normalizer import normalize_command, normalize_rule_key
else:  # pragma: no cover
    from dictionary import ApprovalDictionary, VALID_REVERSIBILITY, VALID_RISKS  # type: ignore[no-redef]
    from i18n import load_locale_bundle, resolve_language  # type: ignore[no-redef]
    from normalizer import normalize_command, normalize_rule_key  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

AUX_TASK_KEY = "approval_explainer"

_EXPLAIN_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "impact": {"type": "string"},
        "reversibility": {"type": "string", "enum": list(VALID_REVERSIBILITY)},
        "risk": {"type": "string", "enum": list(VALID_RISKS)},
    },
    "required": ["summary", "impact", "reversibility", "risk"],
    "additionalProperties": False,
}

_SYSTEM_PROMPT = (
    "You explain shell commands and approval requests to a human who is about to decide "
    "whether to approve or deny them. Be accurate, concrete, and concise. "
    "Never tell the user to approve or deny blindly; state what the action actually does, "
    "what files/data/services it affects, and whether it can be undone."
)


def _fallback_redact(text: str) -> str:
    return str(text or "")


class ApprovalExplainer:
    """Resolves explanations for approval prompts in the user's display language."""

    def __init__(
        self,
        dictionary: ApprovalDictionary,
        *,
        llm_getter: Optional[Callable[[], Any]] = None,
        redact_fn: Optional[Callable[[str], str]] = None,
        config_getter: Optional[Callable[[str, Any], Any]] = None,
    ) -> None:
        self.dictionary = dictionary
        self._llm_getter = llm_getter
        self._redact = redact_fn or _fallback_redact
        self._get_config = config_getter or (lambda _k, default=None: default)

    def current_language(
        self,
        override: Optional[str] = None,
        *,
        client_language: Optional[str] = None,
    ) -> str:
        if override and str(override).strip().lower() not in {"", "auto"}:
            return resolve_language(override)
        return resolve_language(
            self._get_config("language", "auto"),
            client_language=client_language or "",
        )

    def ui_bundle(
        self,
        language: Optional[str] = None,
        *,
        client_language: Optional[str] = None,
    ) -> Dict[str, Any]:
        lang = self.current_language(language, client_language=client_language)
        bundle = load_locale_bundle(lang)
        return {
            "language": lang,
            "locale_code": bundle["locale_code"],
            "language_name": bundle["language_name"],
            "ui": bundle["ui"],
        }

    def explain(
        self,
        *,
        command: str,
        description: str = "",
        kind: str = "command",
        language: Optional[str] = None,
        client_language: Optional[str] = None,
        force_llm: bool = False,
        use_llm_override: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Return a structured explanation dict for one approval request."""
        lang = self.current_language(language, client_language=client_language)
        bundle = load_locale_bundle(lang)
        ui = bundle["ui"]

        safe_command = self._redact(str(command or "").strip())
        safe_description = self._redact(str(description or "").strip())
        norm_cmd = normalize_command(safe_command)
        norm_rule = normalize_rule_key(safe_description)

        # Handle non-command approval cards (folder access / network host) cleanly
        if kind in {"access", "network"} and not safe_command:
            rule_hint = f"approval:{kind}"
            hit = self.dictionary.lookup(command="", description=rule_hint, language=lang)
            if hit:
                return self._build_response(
                    hit,
                    command=safe_command,
                    description=safe_description,
                    kind=kind,
                    language=lang,
                    locale_code=bundle["locale_code"],
                    ui=ui,
                    can_save=False,
                )

        if not force_llm:
            hit = self.dictionary.lookup(
                command=safe_command,
                description=safe_description,
                language=lang,
            )
            if hit:
                return self._build_response(
                    hit,
                    command=safe_command,
                    description=safe_description,
                    kind=kind,
                    language=lang,
                    locale_code=bundle["locale_code"],
                    ui=ui,
                    can_save=hit["source"] != "user_dictionary",
                )

        use_llm = (
            bool(use_llm_override)
            if use_llm_override is not None
            else bool(self._get_config("use_llm", True))
        )

        llm_error = ""
        if use_llm and self._llm_getter is not None:
            llm_result, llm_error = self._explain_with_llm(
                command=safe_command,
                description=safe_description,
                kind=kind,
                language=lang,
                language_name=bundle["language_name"],
            )
            if llm_result is not None:
                llm_result["normalized_command"] = norm_cmd
                llm_result["normalized_rule"] = norm_rule
                llm_result["matched_key"] = norm_cmd or norm_rule
                llm_result["match_type"] = "command" if norm_cmd else "rule"
                return self._build_response(
                    llm_result,
                    command=safe_command,
                    description=safe_description,
                    kind=kind,
                    language=lang,
                    locale_code=bundle["locale_code"],
                    ui=ui,
                    can_save=True,
                )

        # Safe fallback: never raise or block approval flow.
        fallback_summary = ui.get(
            "fallback_summary",
            "No dictionary entry matched this approval request. Review the raw command and rule below.",
        )
        fallback = {
            "summary": fallback_summary,
            "impact": safe_description or ui.get("fallback_impact", "Check the exact command before approving."),
            "reversibility": "unknown",
            "risk": "medium",
            "source": "fallback",
            "matched_key": norm_cmd or norm_rule,
            "match_type": "command" if norm_cmd else "rule",
            "normalized_command": norm_cmd,
            "normalized_rule": norm_rule,
            "llm_error": (
                ui.get("llm_error_invalid_response", "The auxiliary model returned an invalid response.")
                if llm_error == "invalid_llm_response"
                else llm_error
            ),
        }
        return self._build_response(
            fallback,
            command=safe_command,
            description=safe_description,
            kind=kind,
            language=lang,
            locale_code=bundle["locale_code"],
            ui=ui,
            can_save=False,
        )

    def _explain_with_llm(
        self,
        *,
        command: str,
        description: str,
        kind: str,
        language: str,
        language_name: str,
    ) -> tuple[Optional[Dict[str, Any]], str]:
        llm = self._llm_getter() if self._llm_getter else None
        if llm is None:
            return None, "llm_unavailable"

        try:
            timeout = float(self._get_config("llm_timeout", 20.0) or 20.0)
        except (TypeError, ValueError):
            timeout = 20.0
        timeout = max(3.0, min(timeout, 120.0))

        instructions = (
            f"Explain the following Hermes approval request in {language_name} (language code: {language}).\n"
            "Return JSON with exactly four fields:\n"
            "- summary: 1-2 short sentences explaining what this action does in plain language.\n"
            "- impact: 1 short sentence stating what files, repos, services, or permissions are affected.\n"
            "- reversibility: one of reversible, partially_reversible, irreversible, unknown.\n"
            "- risk: one of low, medium, high, critical.\n"
            "Keep summary and impact concise and easy for a non-expert to understand."
        )
        user_text = (
            f"Approval kind: {kind}\n"
            f"Hermes rule: {description or '(none)'}\n"
            f"Command:\n{command or '(none)'}"
        )

        try:
            res = llm.complete_structured(
                instructions=instructions,
                input=[{"type": "text", "text": user_text}],
                json_schema=_EXPLAIN_JSON_SCHEMA,
                json_mode=True,
                schema_name="approval_explanation",
                system_prompt=_SYSTEM_PROMPT,
                temperature=0.1,
                max_tokens=400,
                timeout=timeout,
                purpose="approval_explainer",
                task=AUX_TASK_KEY,
            )
        except Exception as exc:
            logger.warning("approval-explainer: LLM explanation failed: %s", exc)
            return None, str(exc)

        parsed = getattr(res, "parsed", None)
        if not isinstance(parsed, dict):
            raw_text = str(getattr(res, "text", "") or "").strip()
            return None, "invalid_llm_response" if raw_text else "empty_llm_response"

        risk = str(parsed.get("risk") or "medium").lower().strip()
        if risk not in VALID_RISKS:
            risk = "medium"
        rev = str(parsed.get("reversibility") or "unknown").lower().strip()
        if rev not in VALID_REVERSIBILITY:
            rev = "unknown"

        summary = str(parsed.get("summary") or "").strip()
        if not summary:
            return None, "empty_llm_summary"

        return {
            "summary": summary[:500],
            "impact": str(parsed.get("impact") or "").strip()[:500],
            "reversibility": rev,
            "risk": risk,
            "source": "llm",
            "model": str(getattr(res, "model", "") or ""),
        }, ""

    def _build_response(
        self,
        body: Dict[str, Any],
        *,
        command: str,
        description: str,
        kind: str,
        language: str,
        locale_code: str,
        ui: Dict[str, Any],
        can_save: bool,
    ) -> Dict[str, Any]:
        return {
            "command": command,
            "description": description,
            "kind": kind,
            "language": language,
            "locale_code": locale_code,
            "summary": body.get("summary", ""),
            "impact": body.get("impact", ""),
            "reversibility": body.get("reversibility", "unknown"),
            "risk": body.get("risk", "medium"),
            "source": body.get("source", "fallback"),
            "model": body.get("model", ""),
            "matched_key": body.get("matched_key", ""),
            "match_type": body.get("match_type", "command"),
            "normalized_command": body.get("normalized_command", ""),
            "normalized_rule": body.get("normalized_rule", ""),
            "llm_error": body.get("llm_error", ""),
            "can_save": can_save,
            "ui": ui,
        }
