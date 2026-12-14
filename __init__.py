"""Hermes plugin: approval-explainer.

Explains pending approval requests in the user's ``display.language`` using a
growable local dictionary with auxiliary LLM fallback, surfaced in a Desktop
tool panel only while an approval is pending.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from concurrent.futures import CancelledError, Future
from contextvars import copy_context
from typing import Any, Dict, Optional

if __package__:
    from .dictionary import ApprovalDictionary
    from .explainer import AUX_TASK_KEY, ApprovalExplainer
    from .i18n import available_locales
else:  # pragma: no cover - direct import (e.g. pytest rootdir probe)
    from dictionary import ApprovalDictionary  # type: ignore[no-redef]
    from explainer import AUX_TASK_KEY, ApprovalExplainer  # type: ignore[no-redef]
    from i18n import available_locales  # type: ignore[no-redef]

logger = logging.getLogger(__name__)


def _extract_prompt_fields(params: Any) -> Dict[str, str]:
    if not isinstance(params, dict):
        return {"command": "", "description": "", "kind": "command"}
    kind = str(params.get("kind") or "command").strip().lower()
    command = str(params.get("command") or "").strip()
    description = str(params.get("description") or "").strip()
    if kind == "access" and not description:
        target = params.get("path") or params.get("folder") or ""
        access = params.get("access") or ""
        description = f"{access} {target}".strip()
    elif kind == "network" and not description:
        host = params.get("host") or params.get("url") or ""
        description = str(host).strip()
    return {"command": command, "description": description, "kind": kind}


def _setup_cli_parser(parser: Any) -> None:
    sub = parser.add_subparsers(dest="approval_explainer_action")

    test_p = sub.add_parser("test", help="Explain a command or rule (dry run)")
    test_p.add_argument("command", help="Shell command to explain")
    test_p.add_argument("--rule", default="", help="Optional Hermes rule description")
    test_p.add_argument("--lang", default="", help="Override language code (e.g. ja, en)")
    test_p.add_argument("--llm", action="store_true", help="Bypass dictionary and ask LLM")
    test_p.add_argument("--no-llm", action="store_true", help="Disable LLM fallback (dictionary only)")
    test_p.add_argument("--json", dest="as_json", action="store_true", help="Print JSON output")

    dict_p = sub.add_parser("dict", help="Inspect or manage user dictionary entries")
    dict_sub = dict_p.add_subparsers(dest="dict_action")

    list_p = dict_sub.add_parser("list", help="List saved user dictionary entries")
    list_p.add_argument("--lang", default="", help="Filter by language code")

    del_p = dict_sub.add_parser("delete", help="Delete one saved user dictionary entry")
    del_p.add_argument("--lang", required=True, help="Language code (e.g. ja, en)")
    del_p.add_argument("--type", dest="match_type", choices=["command", "rule"], default="command")
    del_p.add_argument("key", help="Normalized command or rule key to delete")


def _run_cli(args: Any, explainer: ApprovalExplainer, dictionary: ApprovalDictionary) -> int:
    action = getattr(args, "approval_explainer_action", None)
    if action == "test":
        use_llm_override: Optional[bool] = None
        if getattr(args, "no_llm", False):
            use_llm_override = False
        elif getattr(args, "llm", False):
            use_llm_override = True
        result = explainer.explain(
            command=args.command,
            description=getattr(args, "rule", "") or "",
            language=getattr(args, "lang", "") or None,
            force_llm=bool(getattr(args, "llm", False)),
            use_llm_override=use_llm_override,
        )
        if getattr(args, "as_json", False):
            out = {k: v for k, v in result.items() if k != "ui"}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        print(f"language      : {result['language']} (locale: {result['locale_code']})")
        print(f"source        : {result['source']}" + (f" ({result['model']})" if result.get("model") else ""))
        print(f"normalized    : {result['normalized_command'] or '(none)'}")
        print(f"risk          : {result['risk']}")
        print(f"reversibility : {result['reversibility']}")
        print(f"summary       : {result['summary']}")
        if result.get("impact"):
            print(f"impact        : {result['impact']}")
        if result.get("llm_error"):
            print(f"llm_error     : {result['llm_error']}")
        return 0

    if action == "dict":
        dact = getattr(args, "dict_action", None)
        if dact == "list":
            entries = dictionary.list_user_entries(language=getattr(args, "lang", "") or None)
            if not entries:
                print("No user dictionary entries saved yet.")
                return 0
            for item in entries:
                print(
                    f"[{item['language']}] ({item['match_type']}) {item['key']}\n"
                    f"  risk={item['risk']} rev={item['reversibility']} | {item['summary']}"
                )
            return 0
        if dact == "delete":
            removed = dictionary.delete_entry(
                language=args.lang,
                match_type=args.match_type,
                key=args.key,
            )
            print("Deleted." if removed else "Entry not found.")
            return 0 if removed else 1

    print("Usage: hermes approval-explainer {test|dict} ...")
    return 0


def register(ctx: Any) -> None:
    """Register approval-explainer hooks, RPC methods, auxiliary task, and CLI."""
    dictionary = ApprovalDictionary(ctx.state)
    explainer = ApprovalExplainer(
        dictionary,
        llm_getter=lambda: ctx.llm,
        redact_fn=lambda text: ctx.redact_text(text, force=True),
        config_getter=lambda key, default=None: ctx.get_config(key, default),
    )

    # Register a dedicated auxiliary LLM slot so users can route explanations to a fast local model.
    try:
        ctx.register_auxiliary_task(
            AUX_TASK_KEY,
            display_name="Approval Explainer",
            description="Generate plain-language explanations for flagged commands before approval.",
            inherit_from="approval",
        )
    except Exception as exc:
        logger.debug("approval-explainer: register_auxiliary_task skipped: %s", exc)

    active_lock = threading.Lock()
    active_prompts: dict[tuple[str, str], Future] = {}
    settled_prompts: OrderedDict[tuple[str, str], None] = OrderedDict()

    def _explain(params: Dict[str, Any]) -> Dict[str, Any]:
        result = explainer.explain(
            command=str(params.get("command") or ""),
            description=str(params.get("description") or ""),
            kind=str(params.get("kind") or "command"),
            language=params.get("language"),
            client_language=params.get("client_language"),
            force_llm=bool(params.get("force_llm", False)),
        )
        result["auto_open_panel"] = bool(ctx.get_config("auto_open_panel", True))
        return result

    def _prompt_explanation(
        session_id: str, prompt_id: str, params: Dict[str, Any]
    ) -> Optional[Future]:
        key = (session_id, prompt_id)
        with active_lock:
            if key in settled_prompts:
                return None
            if key in active_prompts:
                return active_prompts[key]
            pending = active_prompts[key] = Future()

        def _fail(exc: Exception) -> None:
            with active_lock:
                if active_prompts.get(key) is pending:
                    pending.set_exception(exc)
            logger.debug("approval-explainer: prompt explanation failed", exc_info=True)

        def _worker() -> None:
            try:
                result = _explain(params)
            except Exception as exc:
                _fail(exc)
                return
            with active_lock:
                if active_prompts.get(key) is not pending:
                    return
                pending.set_result(result)
            if result["auto_open_panel"]:
                try:
                    ctx.emit_to_session(
                        session_id,
                        "explained",
                        {
                            "request_id": prompt_id,
                            "prompt_id": prompt_id,
                            "session_id": session_id,
                            "auto_open_panel": True,
                            "explanation": result,
                        },
                    )
                except Exception:
                    logger.debug("approval-explainer: emit explained failed", exc_info=True)

        # Hermes keeps the owning profile and its model credentials in context variables.
        try:
            threading.Thread(
                target=copy_context().run,
                args=(_worker,),
                daemon=True,
                name=f"approval-explainer-{prompt_id[:8]}",
            ).start()
        except RuntimeError as exc:
            _fail(exc)
        return pending

    def _on_session_prompt(
        *,
        session_id: str = "",
        kind: str = "",
        prompt_id: str = "",
        params: Optional[Dict[str, Any]] = None,
        **_kwargs: Any,
    ) -> None:
        if not session_id or not prompt_id or not ctx.get_config("auto_open_panel", True):
            return
        prompt_kind = str(kind or "").lower()
        if prompt_kind not in {"approval", "command", "access", "network", "sudo"}:
            return
        fields = _extract_prompt_fields(params)
        if prompt_kind == "sudo" and not fields["description"]:
            fields["description"] = "approval:elevated"
        if not fields["command"] and not fields["description"]:
            return

        _prompt_explanation(session_id, prompt_id, fields)

    def _on_session_prompt_settled(
        *,
        session_id: str = "",
        prompt_id: str = "",
        reason: str = "settled",
        **_kwargs: Any,
    ) -> None:
        if not session_id or not prompt_id:
            return
        key = (session_id, prompt_id)
        with active_lock:
            pending = active_prompts.pop(key, None)
            settled_prompts[key] = None
            if len(settled_prompts) > 200:
                settled_prompts.popitem(last=False)
            if pending is not None:
                pending.cancel()
        if pending is not None:
            try:
                ctx.emit_to_session(
                    session_id,
                    "settled",
                    {"request_id": prompt_id, "prompt_id": prompt_id, "reason": str(reason or "settled")},
                )
            except Exception:
                logger.debug("approval-explainer: emit settled failed", exc_info=True)

    ctx.register_hook("on_session_prompt", _on_session_prompt)
    ctx.register_hook("on_session_prompt_settled", _on_session_prompt_settled)

    # ── Plugin RPC methods (called from desktop/plugin.js via host.request) ──

    def _rpc_get_status(params: Dict[str, Any], *, session_id: Optional[str] = None) -> Dict[str, Any]:
        client_lang = params.get("client_language")
        lang = explainer.current_language(params.get("language"), client_language=client_lang)
        ui_info = explainer.ui_bundle(lang)
        locale_code, cmd_count, rule_count = dictionary.list_builtin_summary(language=lang)
        return {
            **ui_info,
            "auto_open_panel": bool(ctx.get_config("auto_open_panel", True)),
            "use_llm": bool(ctx.get_config("use_llm", True)),
            "configured_language": str(ctx.get_config("language", "auto") or "auto"),
            "available_locales": available_locales(),
            "builtin_counts": {"locale": locale_code, "commands": cmd_count, "rules": rule_count},
            "user_entry_count": len(dictionary.list_user_entries()),
        }

    def _rpc_explain(params: Dict[str, Any], *, session_id: Optional[str] = None) -> Dict[str, Any]:
        prompt_id = params.get("prompt_id")
        if not session_id or not isinstance(prompt_id, str) or not prompt_id or params.get("force_llm"):
            return _explain(params)
        if ctx.get_config("auto_open_panel", True):
            pending = _prompt_explanation(session_id, prompt_id, params)
            if pending is not None:
                try:
                    return pending.result()
                except CancelledError:
                    pass
        return {"auto_open_panel": False}

    def _rpc_list_entries(params: Dict[str, Any], *, session_id: Optional[str] = None) -> Dict[str, Any]:
        lang = explainer.current_language(params.get("language"), client_language=params.get("client_language"))
        filter_lang = params.get("filter_language")
        entries = dictionary.list_user_entries(language=filter_lang or None)
        ui_info = explainer.ui_bundle(lang)
        locale_code, cmd_count, rule_count = dictionary.list_builtin_summary(language=lang)
        return {
            **ui_info,
            "entries": entries,
            "builtin_counts": {"locale": locale_code, "commands": cmd_count, "rules": rule_count},
        }

    def _rpc_save_entry(params: Dict[str, Any], *, session_id: Optional[str] = None) -> Dict[str, Any]:
        lang = explainer.current_language(params.get("language"), client_language=params.get("client_language"))
        safe_sample = ctx.redact_text(str(params.get("sample_command") or ""), force=True)
        record = dictionary.save_entry(
            language=lang,
            match_type=str(params.get("match_type") or "command"),
            key=str(params.get("key") or ""),
            summary=str(params.get("summary") or ""),
            impact=str(params.get("impact") or ""),
            reversibility=str(params.get("reversibility") or "unknown"),
            risk=str(params.get("risk") or "medium"),
            sample_command=safe_sample,
            rule=str(params.get("rule") or ""),
        )
        return {"ok": True, "entry": record}

    def _rpc_delete_entry(params: Dict[str, Any], *, session_id: Optional[str] = None) -> Dict[str, Any]:
        removed = dictionary.delete_entry(
            language=str(params.get("language") or explainer.current_language()),
            match_type=str(params.get("match_type") or "command"),
            key=str(params.get("key") or ""),
        )
        return {"ok": removed}

    ctx.register_rpc("status", _rpc_get_status)
    ctx.register_rpc("explain", _rpc_explain)
    ctx.register_rpc("dict.list", _rpc_list_entries)
    ctx.register_rpc("dict.save", _rpc_save_entry)
    ctx.register_rpc("dict.delete", _rpc_delete_entry)

    ctx.register_cli_command(
        name="approval-explainer",
        help="Explain approval commands and manage the explanation dictionary",
        setup_fn=_setup_cli_parser,
        handler_fn=lambda args: _run_cli(args, explainer, dictionary),
        description="Test approval explanations and manage saved user dictionary entries.",
    )
