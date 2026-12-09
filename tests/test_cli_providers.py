import json
from pathlib import Path
import subprocess
from unittest.mock import Mock, patch

import pytest

from ragops.core.config import Settings
from ragops.providers.cli_provider import CLIProvider
from ragops.validation.decision import ProviderRouter
from ragops.flows.runner import describe_flow, settings_from_flow
from ragops.shared.models import FlowNodeState


def fake_cli(answer="response", stderr="", returncode=0, write_output=True):
    def start(args, **kwargs):
        process = Mock(returncode=returncode)
        if "--output-last-message" in args and write_output:
            Path(args[args.index("--output-last-message") + 1]).write_text(answer, encoding="utf-8")
        process.communicate.return_value = (json.dumps({"result": answer}), stderr)
        return process
    return start


def test_codex_passes_context_over_stdin_and_reports_model():
    with patch("shutil.which", return_value="codex.exe"), patch("subprocess.Popen", side_effect=fake_cli(stderr="model: test-model\n")) as start:
        provider = CLIProvider("codex_cli", "codex")
        assert provider.run_prompt("system", "context with quotes and $()") == "response"
        assert provider.model_name == "test-model"
        args = start.call_args.args[0]
        assert "context with quotes" not in " ".join(args)
        assert args[args.index("--sandbox") + 1] == "read-only"
        assert "features.shell_tool=false" in args
        assert start.call_args.kwargs.get("shell", False) is False


def test_claude_extracts_result_and_disables_tools():
    with patch("shutil.which", return_value="claude.exe"), patch("subprocess.Popen", side_effect=fake_cli('{"answer":"ok"}')) as start:
        assert CLIProvider("claude_code", "claude", "sonnet").run_prompt("system", "context", "json") == '{"answer":"ok"}'
        args = start.call_args.args[0]
        assert args[args.index("--tools") + 1] == ""
        assert "--strict-mcp-config" in args
        assert "--no-session-persistence" in args


def test_cli_errors_never_fall_back_to_mock():
    with patch("shutil.which", return_value=None), pytest.raises(RuntimeError, match="not found"):
        CLIProvider("codex_cli", "missing").run_prompt("", "")
    with patch("shutil.which", return_value="codex"), patch("subprocess.Popen", side_effect=fake_cli(stderr="login required", returncode=1)), pytest.raises(RuntimeError, match="login required"):
        CLIProvider("codex_cli", "codex").run_prompt("", "")
    with patch("shutil.which", return_value="codex"), patch("subprocess.Popen", side_effect=fake_cli(write_output=False)), pytest.raises(RuntimeError, match="empty response"):
        CLIProvider("codex_cli", "codex").run_prompt("", "")


def test_timeout_stops_process():
    process = Mock(returncode=0)
    process.communicate.side_effect = [subprocess.TimeoutExpired("codex", 1), ("", "")]
    with patch("shutil.which", return_value="codex"), patch("subprocess.Popen", return_value=process), patch("subprocess.run"), pytest.raises(RuntimeError, match="timed out"):
        CLIProvider("codex_cli", "codex", timeout_seconds=1).run_prompt("", "")
    process.kill.assert_called_once()


@pytest.mark.parametrize("provider", ["codex_cli", "claude_code"])
def test_router_enforces_cloud_policy(provider):
    settings = Settings(_env_file=None, CONFIDENTIALITY_MODE=True, ALLOW_THIRD_PARTY_LLM=False)
    with pytest.raises(ValueError, match="ALLOW_THIRD_PARTY_LLM"):
        ProviderRouter(settings)._get_provider(provider)
    enabled = settings.model_copy(update={"allow_third_party_llm": True})
    assert ProviderRouter(enabled)._get_provider(provider).provider_name == provider


@pytest.mark.parametrize("variant,provider,model", [
    ("Codex CLI", "codex_cli", "codex-test"),
    ("Claude Code CLI", "claude_code", "claude-test"),
    ("codex_cli", "codex_cli", "codex-test"),
    ("claude_code", "claude_code", "claude-test"),
])
def test_flow_selects_cli_provider_and_reports_its_model(variant, provider, model):
    base = Settings(_env_file=None, DEFAULT_PROVIDER="mock", CONFIDENTIALITY_MODE=True,
                    ALLOW_THIRD_PARTY_LLM=False, CODEX_CLI_MODEL="codex-test", CLAUDE_CODE_MODEL="claude-test",
                    QDRANT_URL="", ENABLE_GRAPHRAG=False)
    nodes = [FlowNodeState(id="provider", selected_variant=variant)]
    runtime = settings_from_flow(nodes, base)
    assert runtime.default_provider == provider
    assert runtime.allow_third_party_llm is True
    summary = describe_flow(nodes, base)
    assert summary["provider"] == summary["configured_provider"] == provider
    assert summary["llm_model"] == summary["configured_llm_model"] == model
    assert base.default_provider == "mock"


def test_effort_is_passed_to_each_cli():
    with patch("shutil.which", return_value="codex.exe"), patch("subprocess.Popen", side_effect=fake_cli()) as start:
        CLIProvider("codex_cli", "codex", effort="high").run_prompt("system", "context")
        args = start.call_args.args[0]
        assert args[args.index("model_reasoning_effort=\"high\"") - 1] == "-c"
    with patch("shutil.which", return_value="claude.exe"), patch("subprocess.Popen", side_effect=fake_cli("{}")) as start:
        CLIProvider("claude_code", "claude", effort="xhigh").run_prompt("system", "context", "json")
        args = start.call_args.args[0]
        assert args[args.index("--effort") + 1] == "xhigh"
    with patch("shutil.which", return_value="claude.exe"), patch("subprocess.Popen", side_effect=fake_cli("{}")) as start:
        CLIProvider("claude_code", "claude").run_prompt("system", "context", "json")
        assert "--effort" not in start.call_args.args[0]
    with pytest.raises(ValueError):
        CLIProvider("codex_cli", "codex", effort='high"; rm')
