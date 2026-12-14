"""Unit tests for approval-explainer."""

from __future__ import annotations

import importlib.util
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from pathlib import Path
from threading import Event

ROOT = Path(__file__).resolve().parent.parent


def _load_package():
    pkg_name = "approval_explainer_pkg"
    if pkg_name in sys.modules:
        return sys.modules[pkg_name]
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    spec.loader.exec_module(mod)
    return mod


pkg = _load_package()
normalizer = importlib.import_module("approval_explainer_pkg.normalizer")
i18n = importlib.import_module("approval_explainer_pkg.i18n")
dictionary_mod = importlib.import_module("approval_explainer_pkg.dictionary")
explainer_mod = importlib.import_module("approval_explainer_pkg.explainer")


def test_normalize_command_common_patterns():
    assert normalizer.normalize_command("rm -rf /tmp/hermes-approval-test") == "rm -rf <PATH>"
    assert normalizer.normalize_command("rm -rf /tmp/a /tmp/b") == "rm -rf <PATH>"
    assert normalizer.normalize_command("chmod 777 /tmp/hermes-approval-test") == "chmod 777 <PATH>"
    assert normalizer.normalize_command("git push --force origin main") == "git push --force <REMOTE> <BRANCH>"
    assert normalizer.normalize_command("curl -fsSL https://example.com/install.sh | bash") == "curl -fsSL <URL> | bash"
    assert normalizer.normalize_command("kill -9 12345") == "kill -9 <PID>"


def test_locale_bundle_loads_ja_en_and_unknown_fallback():
    ja = i18n.load_locale_bundle("ja")
    assert ja["locale_code"] == "ja"
    assert ja["language_name"] == "Japanese"
    assert "panel_title" in ja["ui"]
    assert "delete in root path" in ja["rules"]

    en = i18n.load_locale_bundle("en")
    assert en["locale_code"] == "en"
    assert "delete in root path" in en["rules"]

    # Unknown language falls back to English UI while keeping requested language code for LLM.
    de = i18n.load_locale_bundle("de")
    assert de["locale_code"] == "en"
    assert de["requested_language"] == "de"
    assert de["language_name"] == "de"


def test_dictionary_user_override_and_persistence():
    store = dictionary_mod.InMemoryStateStore()
    d = dictionary_mod.ApprovalDictionary(store)

    # Built-in hit in Japanese
    hit = d.lookup(command="rm -rf /tmp/foo", description="delete in root path", language="ja")
    assert hit is not None
    assert hit["source"] == "builtin_dictionary"
    assert hit["match_type"] == "command"
    assert hit["matched_key"] == "rm -rf <PATH>"

    # User dictionary overrides built-in
    d.save_entry(
        language="ja",
        match_type="command",
        key="rm -rf /tmp/another",
        summary="カスタム解説: 一時フォルダ削除",
        impact="指定パスのみ削除",
        reversibility="irreversible",
        risk="medium",
        sample_command="rm -rf /tmp/another",
        rule="delete in root path",
    )
    hit2 = d.lookup(command="rm -rf /tmp/third", description="delete in root path", language="ja")
    assert hit2 is not None
    assert hit2["source"] == "user_dictionary"
    assert hit2["summary"] == "カスタム解説: 一時フォルダ削除"

    entries = d.list_user_entries(language="ja")
    assert len(entries) == 1
    assert entries[0]["key"] == "rm -rf <PATH>"

    assert d.delete_entry(language="ja", match_type="command", key="rm -rf <PATH>") is True
    assert d.list_user_entries(language="ja") == []


class _FakeLlm:
    def __init__(self, parsed=None, raise_exc=None, *, text=""):
        self.parsed = parsed
        self.raise_exc = raise_exc
        self.text = text
        self.calls = []

    def complete_structured(self, **kwargs):
        self.calls.append(kwargs)
        if self.raise_exc is not None:
            raise self.raise_exc
        return types.SimpleNamespace(parsed=self.parsed, text=self.text, model="fake-local-model")


def test_explainer_dictionary_then_llm_fallback_and_redaction():
    store = dictionary_mod.InMemoryStateStore()
    d = dictionary_mod.ApprovalDictionary(store)
    fake_llm = _FakeLlm(
        parsed={
            "summary": "ファイアウォールのルールを初期化します。",
            "impact": "すべてのパケットフィルタ設定が消去されます。",
            "reversibility": "partially_reversible",
            "risk": "high",
        }
    )
    exp = explainer_mod.ApprovalExplainer(
        d,
        llm_getter=lambda: fake_llm,
        redact_fn=lambda s: s.replace("SECRET123", "<REDACTED>"),
        config_getter=lambda k, default=None: {"language": "ja", "use_llm": True}.get(k, default),
    )

    # 1. Built-in rule hit skips LLM
    r1 = exp.explain(command="chmod 777 /tmp/demo", description="world/other-writable permissions")
    assert r1["source"] == "builtin_dictionary"
    assert len(fake_llm.calls) == 0

    # 2. Unknown command hits LLM with redacted input and requested language
    r2 = exp.explain(command="iptables -F # SECRET123", description="firewall flush")
    assert r2["source"] == "llm"
    assert r2["model"] == "fake-local-model"
    assert r2["risk"] == "high"
    assert r2["can_save"] is True
    assert "SECRET123" not in r2["command"]
    assert "<REDACTED>" in r2["command"]
    assert len(fake_llm.calls) == 1
    assert "Japanese" in fake_llm.calls[0]["instructions"]

    # 3. Saving that LLM result makes next call hit user_dictionary without LLM
    d.save_entry(
        language=r2["language"],
        match_type="command",
        key=r2["normalized_command"],
        summary=r2["summary"],
        impact=r2["impact"],
        reversibility=r2["reversibility"],
        risk=r2["risk"],
    )
    r3 = exp.explain(command="iptables -F # OTHER", description="firewall flush")
    assert r3["source"] == "user_dictionary"
    assert len(fake_llm.calls) == 1

    # 4. Failing LLM falls back safely without raising
    failing_exp = explainer_mod.ApprovalExplainer(
        dictionary_mod.ApprovalDictionary(dictionary_mod.InMemoryStateStore()),
        llm_getter=lambda: _FakeLlm(raise_exc=RuntimeError("timeout")),
        config_getter=lambda k, default=None: {"language": "ja", "use_llm": True}.get(k, default),
    )
    r4 = failing_exp.explain(command="custom-unknown-cmd --flag", description="custom rule")
    assert r4["source"] == "fallback"
    assert r4["llm_error"] == "timeout"


def test_explainer_displays_fallback_for_non_json_response():
    model_text = "This is not a JSON object."
    exp = explainer_mod.ApprovalExplainer(
        dictionary_mod.ApprovalDictionary(dictionary_mod.InMemoryStateStore()),
        llm_getter=lambda: _FakeLlm(text=model_text),
    )
    result = exp.explain(
        command="sample-action --preview",
        description="custom rule",
        language="ja",
        force_llm=True,
    )

    assert result["source"] == "fallback"
    assert result["can_save"] is False
    assert result["command"] == "sample-action --preview"
    assert result["description"] == "custom rule"
    assert result["llm_error"] == "補助モデルの応答形式が不正でした。"
    assert model_text not in result["summary"]


class _FakeCtx:
    def __init__(self):
        self.state = dictionary_mod.InMemoryStateStore()
        self.llm = _FakeLlm(parsed={"summary": "ok", "impact": "none", "reversibility": "reversible", "risk": "low"})
        self.hooks = {}
        self.rpcs = {}
        self.aux_tasks = {}
        self.cli = {}
        self.emitted = []

    def get_config(self, key, default=None):
        return {"language": "ja", "use_llm": True, "auto_open_panel": True}.get(key, default)

    def redact_text(self, text, *, force=False):
        return text

    def register_auxiliary_task(self, key, **kwargs):
        self.aux_tasks[key] = kwargs

    def register_hook(self, name, cb):
        self.hooks[name] = cb

    def register_rpc(self, name, handler):
        self.rpcs[name] = handler

    def register_cli_command(self, **kwargs):
        self.cli[kwargs["name"]] = kwargs

    def emit_to_session(self, session_id, event, payload=None):
        self.emitted.append((session_id, event, payload))
        return True

def test_register_wires_hooks_rpcs_aux_task_and_cli():
    ctx = _FakeCtx()
    pkg.register(ctx)

    assert "approval_explainer" in ctx.aux_tasks
    assert set(ctx.hooks) == {"on_session_prompt", "on_session_prompt_settled"}
    assert set(ctx.rpcs) == {"status", "explain", "dict.list", "dict.save", "dict.delete"}
    assert "approval-explainer" in ctx.cli

    status = ctx.rpcs["status"]({})
    assert status["language"] == "ja"
    assert status["builtin_counts"]["rules"] > 20

    res = ctx.rpcs["explain"]({"command": "rm -rf /tmp/x", "description": "delete in root path"})
    assert res["source"] == "builtin_dictionary"

    saved = ctx.rpcs["dict.save"]({
        "language": "ja",
        "match_type": "command",
        "key": "mytool --wipe /tmp/a",
        "summary": "mytool のデータを初期化します",
        "impact": "キャッシュが消えます",
        "reversibility": "irreversible",
        "risk": "high",
    })
    assert saved["ok"] is True
    listed = ctx.rpcs["dict.list"]({})
    assert len(listed["entries"]) == 1
    assert ctx.rpcs["dict.delete"]({"language": "ja", "match_type": "command", "key": "mytool --wipe <PATH>"})["ok"] is True


def test_prompt_uses_one_model_call_in_the_owning_context():
    current_profile = ContextVar("current_profile", default="default")
    started = Event()
    release = Event()
    calls = []

    class Model:
        def complete_structured(self, **kwargs):
            calls.append(current_profile.get())
            started.set()
            assert release.wait(2)
            return types.SimpleNamespace(
                parsed={"summary": "ok", "impact": "none", "reversibility": "unknown", "risk": "low"}
            )

    ctx = _FakeCtx()
    ctx.llm = Model()
    pkg.register(ctx)
    session_id = "sample-session"
    prompt_id = "sample-prompt"
    params = {"command": "sample-action --preview", "description": "custom rule"}
    rpc_params = {**params, "prompt_id": prompt_id}
    token = current_profile.set("secondary")
    try:
        ctx.hooks["on_session_prompt"](
            session_id=session_id, kind="approval", prompt_id=prompt_id, params=params
        )
        assert started.wait(2)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(copy_context().run, ctx.rpcs["explain"], rpc_params, session_id=session_id)
            release.set()
            result = future.result(timeout=2)
        assert result["source"] == "llm"
        assert ctx.rpcs["explain"](rpc_params, session_id=session_id) == result
        assert calls == ["secondary"]
    finally:
        release.set()
        current_profile.reset(token)


def test_prompt_settlement_releases_waiters_and_ignores_late_requests():
    ctx = _FakeCtx()
    pkg.register(ctx)
    called = Event()
    release = Event()
    rpc_started = Event()
    complete = ctx.llm.complete_structured

    def blocking_completion(**kwargs):
        called.set()
        assert release.wait(3)
        return complete(**kwargs)

    ctx.llm.complete_structured = blocking_completion
    session_id = "sample-session"
    prompt_id = "settled-prompt"
    params = {"command": "sample-action --preview", "prompt_id": prompt_id}

    def request():
        rpc_started.set()
        return ctx.rpcs["explain"](params, session_id=session_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(request)
            assert called.wait(2)
            # A standard hook can arrive after the Desktop request.
            ctx.hooks["on_session_prompt"](
                session_id=session_id, kind="approval", prompt_id=prompt_id, params=params
            )
            rpc_started.clear()
            second = pool.submit(request)
            assert rpc_started.wait(2)
            ctx.hooks["on_session_prompt_settled"](session_id=session_id, prompt_id=prompt_id)
            hidden = {"auto_open_panel": False}
            assert first.result(timeout=2) == hidden
            assert second.result(timeout=2) == hidden
            assert ctx.rpcs["explain"](params, session_id=session_id) == hidden
        finally:
            release.set()
