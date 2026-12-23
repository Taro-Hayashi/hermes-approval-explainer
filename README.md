# Approval Explainer for Hermes Agent

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin that helps you understand pending approval requests before deciding whether to allow or reject them. It combines a Python backend with a Desktop/Webapp tool panel and explains commands in your preferred language.

Available on the [Hermes Marketplace](https://hermesagent.com/marketplace/approval-explainer).

![Approval Explainer showing the command, impact, risk and reversibility beside the Hermes approval card](img/approval-explainer.png)

*The built-in dictionary explains a pending directory deletion alongside the original Hermes approval card.*

## Features

When Hermes asks for approval on a dangerous command, a tool panel opens automatically with:
- A plain-language summary of what the command does
- Affected scope / impact
- Risk level (`low` / `medium` / `high` / `critical`) and reversibility (`reversible` / `partially_reversible` / `irreversible` / `unknown`)
- The command and triggered Hermes rule, with secrets redacted
- One-click **Save to dictionary** so LLM-generated explanations are reused instantly next time

Once all pending approvals are answered or cancelled, the panel closes automatically.

## How it works

1. **Language resolution** follows the plugin's explicit `language` setting, then an explicitly configured Hermes `display.language`, then the connected client's language, and finally the effective Hermes language or English. English and Japanese are included.
2. **Two-layer dictionary**:
   - **User dictionary** (stored per profile in `plugin-data/approval-explainer/state.json`), keyed by normalized command (e.g. `rm -rf <PATH>`) or Hermes rule name.
   - **Built-in dictionary** covering common Hermes dangerous-command rules (`delete in root path`, `world/other-writable permissions`, `git force push`, `git reset --hard`, `pipe remote content to shell`, `docker volume rm`, `SQL DROP`, etc.).
3. **LLM fallback**: if no dictionary entry matches (or when you click **Explain exact command with LLM**), the plugin calls Hermes' host-owned `ctx.llm.complete_structured` via the registered `auxiliary.approval_explainer` task slot (inheriting from `auxiliary.approval` when configured). Secrets are always force-redacted before any LLM call.

## Install

Requires Hermes Agent 0.22.0 or later and a compatible Desktop/Webapp client for the tool panel.

Install from the [Hermes Marketplace](https://hermesagent.com/marketplace/approval-explainer) or via the CLI catalog:

```bash
hermes plugins install approval-explainer --enable
```

To install directly from this repository instead:

```bash
hermes plugins install Taro-Hayashi/hermes-approval-explainer --enable
```

Restart the Hermes gateway and reload the Desktop/Webapp client. For a systemd user service, for example:

```bash
systemctl --user restart hermes-gateway
```

## Configuration

Settings live under `plugins.entries.approval-explainer.settings` (or **Settings -> Plugins -> Approval Explainer**):

| Key | Default | Description |
|---|---|---|
| `language` | `auto` | Target language code (`auto` follows Hermes `display.language`, e.g. `ja`, `en`, `de`). |
| `use_llm` | `true` | Fall back to the auxiliary LLM when a command/rule is not in the dictionary. |
| `llm_timeout` | `20.0` | Timeout in seconds for LLM explanation requests. |
| `auto_open_panel` | `true` | Automatically open the Desktop tool panel on `approval.request` and close it when empty. |

Optional dedicated auxiliary model slot:

- **Desktop / Webapp UI**: open **Settings -> Models -> Auxiliary Models** and assign any provider/model to the **Approval Explainer** row (registered automatically by this plugin).
- **Custom OpenAI-compatible URL (e.g. remote LM Studio / llama.cpp)**: either register the endpoint once under Hermes **Custom Providers** (`custom_providers`) and pick it from the Auxiliary Models list, or set `auxiliary.approval_explainer` in `~/.hermes/config.yaml`:

```yaml
auxiliary:
  approval_explainer:
    provider: lmstudio
    model: gemma4-12b-qat-q4
    base_url: http://127.0.0.1:1234/v1
    timeout: 30
```

## CLI Usage

```bash
# Dry-run explanation (dictionary first, then LLM)
hermes approval-explainer test "rm -rf /tmp/hermes-approval-test" --rule "delete in root path" --lang ja

# Dictionary-only dry run (no LLM call)
hermes approval-explainer test "chmod 777 /tmp/demo" --no-llm --lang ja

# Force LLM explanation
hermes approval-explainer test "iptables -F" --llm --lang ja

# Manage saved user dictionary entries
hermes approval-explainer dict list
hermes approval-explainer dict delete --lang ja --type command "rm -rf <PATH>"
```

## Adding a new language

Copy `locales/en.yaml` to `locales/<lang>.yaml` (for example `locales/de.yaml` or `locales/zh.yaml`), translate `language_name`, `ui`, `commands`, and `rules`, and restart Hermes. Without a matching locale file, UI labels and dictionary entries can fall back to English. The LLM receives the requested language when generating an explanation.

## Disclosure

- Registers observer-only hooks (`on_session_prompt`, `on_session_prompt_settled`), plugin RPC methods (`plugin.approval-explainer.*`), one auxiliary task slot (`auxiliary.approval_explainer`), a CLI command (`hermes approval-explainer`), and a Desktop/Webapp tool panel + settings page using only `@hermes/plugin-sdk` and `react`.
- Never approves, denies, or modifies Hermes approval decisions or the built-in approval card.
- Reads Hermes' `display.language` via `hermes_cli.config.read_raw_config` and `load_config_readonly`. Saved explanations, redacted sample commands and rule labels are stored in profile-scoped `plugin-data/approval-explainer/state.json`.
- When `use_llm` is enabled and no dictionary entry matches (or when requested manually), sends the command and rule label through Hermes' forced redaction before using `ctx.llm`. The configured model provider may receive this data, including when it is a remote service. The plugin makes no direct external network requests, collects no telemetry, stores no credentials, executes no shell commands, and runs no persistent background service.

## Development

Run the plugin tests with Python (pytest and PyYAML) and Node.js 22.15 or newer:

```bash
python -m pytest -q
node --test tests/test_desktop_plugin.mjs
```

Validate the plugin using Hermes before submitting it to the plugin catalog:

```bash
hermes plugins validate . --install-deps
```

## License

[MIT](LICENSE)
