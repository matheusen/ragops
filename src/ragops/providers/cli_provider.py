"""One-shot LLM providers using the locally authenticated Claude and Codex CLIs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from ragops.providers.base import LLMProvider
from ragops.providers.decision_contract import decision_output_contract_text, normalize_decision_data
from ragops.shared.models import DecisionResult, JudgeInput


class CLIProvider(LLMProvider):
    def __init__(self, provider_name: str, command: str, model_name: str = "", timeout_seconds: int = 300, effort: str = "") -> None:
        if provider_name not in {"claude_code", "codex_cli"}:
            raise ValueError(f"Unknown CLI provider: {provider_name}")
        self.provider_name = provider_name
        self.command = command
        self.model_name = model_name.strip() or "CLI default"
        self.timeout_seconds = max(1, int(timeout_seconds))
        self.effort = effort.strip().lower()
        if self.effort and not re.fullmatch(r"[a-z]+", self.effort):
            raise ValueError(f"Invalid effort level: {effort!r}")

    def run_prompt(self, system_prompt: str, user_prompt: str, response_format: str = "text") -> str:
        executable = shutil.which(self.command)
        if not executable:
            raise RuntimeError(f"{self.provider_name}: executable '{self.command}' not found. Install the CLI and log in on the backend machine.")
        if response_format == "json":
            system_prompt += "\nReturn only a valid JSON object, without Markdown fences."
        with tempfile.TemporaryDirectory(prefix="ragops-llm-") as working_dir:
            output = Path(working_dir) / "answer.txt"
            if self.provider_name == "codex_cli":
                args = [executable, "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
                        "--sandbox", "read-only", "--color", "never", "--output-last-message", str(output),
                        "-c", "features.shell_tool=false", "-c", "features.apply_patch=false",
                        "-c", 'web_search="disabled"']
                prompt = f"{system_prompt}\n\nAnswer using only the supplied context. Do not use tools or inspect files.\n\n{user_prompt}"
            else:
                args = [executable, "--print", "--output-format", "json", "--no-session-persistence",
                        "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                        "--setting-sources", "", "--settings", '{"disableAllHooks":true}',
                        "--system-prompt", system_prompt]
                prompt = user_prompt
            if self.model_name != "CLI default":
                args.extend(["--model", self.model_name])
            if self.effort:
                if self.provider_name == "codex_cli":
                    args.extend(["-c", f'model_reasoning_effort="{self.effort}"'])
                else:
                    args.extend(["--effort", self.effort])
            if self.provider_name == "codex_cli":
                args.append("-")
            # No shell interpolation; long document context goes over stdin.
            env = os.environ.copy()
            env.pop("CLAUDECODE", None)
            process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       cwd=working_dir, env=env, text=True, encoding="utf-8", errors="replace",
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            try:
                stdout, stderr = process.communicate(prompt, timeout=self.timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
                process.kill()
                process.communicate()
                raise RuntimeError(f"{self.provider_name}: timed out after {self.timeout_seconds}s.") from exc
            if process.returncode:
                raise RuntimeError(f"{self.provider_name} failed (exit {process.returncode}): {(stderr or stdout).strip()[-1500:]}")
            if self.provider_name == "codex_cli":
                actual_model = re.search(r"^model:\s*(.+)$", stderr, re.MULTILINE)
                if actual_model:
                    self.model_name = actual_model.group(1).strip()
                answer = output.read_text(encoding="utf-8").strip() if output.is_file() else ""
            else:
                data = json.loads(stdout)
                if data.get("is_error"):
                    raise RuntimeError(f"Claude Code: {data.get('result') or data.get('errors') or 'request failed'}")
                answer = str(data.get("result") or "").strip()
                used_models = data.get("modelUsage") or {}
                if used_models:
                    self.model_name = next(iter(used_models))
            if not answer:
                raise RuntimeError(f"{self.provider_name}: empty response. Check CLI authentication and model access.")
            if response_format == "json":
                if answer.startswith("```"):
                    answer = answer.split("\n", 1)[1].rsplit("```", 1)[0].strip()
                json.loads(answer)
            return answer

    def judge_issue(self, judge_input: JudgeInput) -> DecisionResult:
        answer = self.run_prompt("Validate the issue against the evidence. " + decision_output_contract_text(),
                                 judge_input.model_dump_json(), response_format="json")
        data = normalize_decision_data(json.loads(answer), judge_input)
        return DecisionResult.model_validate({**data, "provider": self.provider_name, "model": self.model_name})
