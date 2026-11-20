"""AgentProvider 抽象(#4):run(config) → artifacts,靠写文件通信。

StubProvider 是确定性 Fake:守可测性 —— 把输入 echo 进产物 + STUB 标记,
让 rules/engine 的「正文流过产物」「收敛幂等」断言在新接口下继续成立。
"""

import json
from pathlib import Path

import pytest

from kairo.provider import (
    AgentConfig,
    AgentResult,
    ClaudeCodeProvider,
    CodexProvider,
    DroidProvider,
    GrokProvider,
    OpenAICompatibleProvider,
    StubProvider,
)


def _cfg(
    artifact_dir, persona="写一份纪要", context="正文", artifact="out.md", model="stub"
):
    return AgentConfig(
        persona=persona,
        context=context,
        artifact_dir=Path(artifact_dir),
        model=model,
        artifact=artifact,
    )


def test_stub_run_writes_artifact_carrying_context(tmp_path):
    res = StubProvider().run(_cfg(tmp_path, context="正文ABC", artifact="digest.md"))
    out = tmp_path / "digest.md"
    assert out.is_file()
    txt = out.read_text()
    assert "正文ABC" in txt  # 输入可见于产物(rules 溯源/收敛依赖)
    assert "STUB" in txt  # 显式标记,不被当真
    assert isinstance(res, AgentResult)
    assert out in res.artifacts


def test_stub_run_is_deterministic_regardless_of_artifact_dir(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    StubProvider().run(_cfg(a, persona="P", context="同样输入", artifact="o.md"))
    StubProvider().run(_cfg(b, persona="P", context="同样输入", artifact="o.md"))
    # 同 (persona, context) → 同产物;不得依赖 artifact_dir 路径(否则破坏 idempotent)
    assert (a / "o.md").read_text() == (b / "o.md").read_text()


def test_stub_run_varies_with_input(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    StubProvider().run(_cfg(a, context="AAA", artifact="o.md"))
    StubProvider().run(_cfg(b, context="BBB", artifact="o.md"))
    assert (a / "o.md").read_text() != (b / "o.md").read_text()


def test_stub_run_artifacts_exclude_internal_files(tmp_path):
    # '_'/'.' 前缀是内部通信文件,不计入 artifacts(monastery 约定)
    (tmp_path / "_prompt.md").write_text("internal")
    (tmp_path / ".hidden").write_text("hidden")
    res = StubProvider().run(_cfg(tmp_path, artifact="out.md"))
    names = {Path(p).name for p in res.artifacts}
    assert "out.md" in names
    assert "_prompt.md" not in names
    assert ".hidden" not in names


def test_stub_provider_identity_for_provenance():
    p = StubProvider()
    assert p.name == "stub"
    assert p.model == "stub"


# ---- ClaudeCodeProvider(driving `claude -p`,注入 runner 不真跑 CLI)----


def test_claude_code_provider_invokes_cli_and_reads_stdout_result(tmp_path):
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file, timeout=None):
        calls.append((cmd, args, input))
        # claude -p 把回答写 stdout(json);runner 重定向到 stdout_file
        Path(stdout_file).write_text(json.dumps({"result": "AGENT 纪要"}))

    p = ClaudeCodeProvider(model="opus", runner=fake_runner)
    res = p.run(
        AgentConfig(
            persona="你是X",
            context="材料Y",
            artifact_dir=tmp_path,
            model="opus",
            artifact="digest.md",
        )
    )
    cmd, args, sent = calls[0]
    assert cmd == "claude"
    assert "-p" in args
    assert "你是X" in sent and "材料Y" in sent  # persona + context 进 prompt
    out = tmp_path / "digest.md"
    assert out in res.artifacts
    assert "AGENT 纪要" in out.read_text()  # stdout result → artifact
    assert res.result_text and "AGENT 纪要" in res.result_text
    # 内部文件不计入 artifacts
    names = {Path(a).name for a in res.artifacts}
    assert "_prompt.md" not in names and "_claude_stdout.json" not in names


def test_claude_code_provider_passes_read_dirs_as_add_dir(tmp_path):
    """#13 v2:read_dirs(corpus 只读参考层)→ --add-dir,授 agent 只读访问。"""
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file, timeout=None):
        calls.append((cmd, args, input))
        Path(stdout_file).write_text(json.dumps({"result": "OK"}))

    ref = tmp_path / "corpus_dir"
    ref.mkdir()
    p = ClaudeCodeProvider(model="opus", runner=fake_runner)
    p.run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="opus",
            artifact="doc.md",
            read_dirs=[ref],
        )
    )
    _, args, _ = calls[0]
    assert "--add-dir" in args
    assert str(ref) in args


def test_claude_code_provider_allows_read_tools_for_corpus(tmp_path):
    """#13 v2:有 read_dirs 时预授只读工具(Read/Glob/Grep),非交互下 agent 才能读 corpus。"""
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(json.dumps({"result": "OK"}))

    ref = tmp_path / "c"
    ref.mkdir()
    ClaudeCodeProvider(model="opus", runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="opus",
            artifact="doc.md",
            read_dirs=[ref],
        )
    )
    args = calls[0]
    assert "--allowedTools" in args
    assert "Read" in args and "Glob" in args and "Grep" in args


def test_claude_code_provider_no_allowed_tools_without_read_dirs(tmp_path):
    """无 read_dirs(纯 stream)时不预授工具,保持收紧默认。"""
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(json.dumps({"result": "OK"}))

    ClaudeCodeProvider(model="opus", runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="opus",
            artifact="d.md",
        )
    )
    assert "--allowedTools" not in calls[0]


def test_claude_code_provider_identity():
    p = ClaudeCodeProvider(model="opus")
    assert p.name == "claude-code"
    assert p.model == "opus"


# ---- CodexProvider(driving `codex exec`,注入 runner)----


def test_codex_provider_invokes_cli_and_reads_last_message(tmp_path):
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append((cmd, args, input))
        # codex 把最终消息写到 --output-last-message 指定的文件
        idx = args.index("--output-last-message")
        Path(args[idx + 1]).write_text("CODEX 纪要")

    p = CodexProvider(model="gpt-5", runner=fake_runner)
    res = p.run(
        AgentConfig(
            persona="角色A",
            context="任务B",
            artifact_dir=tmp_path,
            model="gpt-5",
            artifact="out.md",
        )
    )
    cmd, args, sent = calls[0]
    assert cmd == "codex"
    assert "exec" in args
    assert "--output-last-message" in args
    assert "-m" in args and "gpt-5" in args  # 模型透传
    assert "角色A" in sent and "任务B" in sent
    out = tmp_path / "out.md"
    assert out in res.artifacts
    assert "CODEX 纪要" in out.read_text()
    assert res.result_text and "CODEX 纪要" in res.result_text


def test_codex_provider_identity():
    assert CodexProvider().name == "codex"


def test_codex_provider_omits_model_flag_when_unconfigured(tmp_path):
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        idx = args.index("--output-last-message")
        Path(args[idx + 1]).write_text("ok")

    CodexProvider(runner=fake_runner).run(
        AgentConfig(
            persona="角色A",
            context="任务B",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
        )
    )
    args = calls[0]
    assert "-m" not in args


def test_codex_provider_passes_reasoning_effort(tmp_path):
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        idx = args.index("--output-last-message")
        Path(args[idx + 1]).write_text("ok")

    CodexProvider(
        model="gpt-5.6-terra", reasoning_effort="high", runner=fake_runner
    ).run(
        AgentConfig(
            persona="角色A",
            context="任务B",
            artifact_dir=tmp_path,
            model="gpt-5.6-terra",
            artifact="out.md",
        )
    )
    args = calls[0]
    assert args[args.index("-m") + 1] == "gpt-5.6-terra"
    assert "-c" in args
    assert 'model_reasoning_effort="high"' in args


# ---- GrokProvider(driving `grok -p`,注入 runner)----


def _grok_ndjson(final: str, *, narration: str | None = None) -> str:
    """Mimic `--output-format streaming-messages-json`: optional tool-use turn, then result."""
    lines = [json.dumps({"type": "system", "subtype": "init", "model": "grok-4.6"})]
    if narration is not None:
        lines.append(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": narration},
                            {"type": "tool_use", "id": "call-1", "name": "read_file", "input": {}},
                        ],
                    },
                },
                ensure_ascii=False,
            )
        )
        lines.append(json.dumps({"type": "user", "message": {"role": "user", "content": []}}))
    lines.append(
        json.dumps(
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": final}]},
            },
            ensure_ascii=False,
        )
    )
    lines.append(
        json.dumps(
            {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "result": final},
            ensure_ascii=False,
        )
    )
    return "\n".join(lines) + "\n"


def test_grok_provider_invokes_cli_and_reads_stdout_text(tmp_path):
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append((cmd, args, input, timeout))
        Path(stdout_file).write_text(_grok_ndjson("GROK 纪要"))

    p = GrokProvider(model="grok-4.5", runner=fake_runner)
    res = p.run(
        AgentConfig(
            persona="你是X",
            context="材料Y",
            artifact_dir=tmp_path,
            model="grok-4.5",
            artifact="digest.md",
            timeout_s=30,
        )
    )
    cmd, args, sent, timeout = calls[0]
    assert cmd == "grok"
    assert "--prompt-file" in args
    assert "_prompt.md" in args
    assert "-p" not in args
    assert "--output-format" in args and "streaming-messages-json" in args
    assert "json" not in args  # aggregate `text` glues narration onto the answer
    assert "-m" in args and "grok-4.5" in args
    assert "--reasoning-effort" not in args
    assert timeout == 30
    prompt_blob = " ".join(str(a) for a in args) + "\n" + (sent or "")
    assert "材料Y" not in prompt_blob
    written = (tmp_path / "_prompt.md").read_text()
    assert "你是X" in written and "材料Y" in written
    out = tmp_path / "digest.md"
    assert out in res.artifacts
    assert out.read_text() == "GROK 纪要"
    assert res.result_text == "GROK 纪要"
    names = {Path(a).name for a in res.artifacts}
    assert "_prompt.md" not in names and "_grok_stdout.ndjson" not in names


def test_grok_provider_omits_model_flag_when_empty(tmp_path):
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(_grok_ndjson("OK"))

    GrokProvider(model="", runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
        )
    )
    assert "-m" not in calls[0]


def test_grok_provider_passes_reasoning_effort(tmp_path):
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append((cmd, args))
        Path(stdout_file).write_text(_grok_ndjson("OK"))

    GrokProvider(reasoning_effort="low", runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
        )
    )
    cmd, args = calls[0]
    assert cmd == "grok"
    assert args[args.index("--reasoning-effort") + 1] == "low"


_FORBIDDEN_GROK_FLAGS = (
    "--add-dir",
    "--always-approve",
    "--yolo",
    "--dangerously-skip-permissions",
    "--sandbox",
)


def _grok_allow_tools(args):
    tools = []
    i = 0
    while i < len(args):
        if args[i] == "--allow":
            assert i + 1 < len(args), args
            tools.append(args[i + 1])
            i += 2
        else:
            i += 1
    return tools


def _assert_no_forbidden_grok_flags(args):
    for flag in _FORBIDDEN_GROK_FLAGS:
        assert flag not in args


def test_grok_provider_allows_read_dirs_with_allow_read(tmp_path):
    """#350/#390:Topic path (write_dirs empty) grants Read only; no Project allows."""
    ref = tmp_path / "corpus"
    ref.mkdir()
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(_grok_ndjson("OK"))

    GrokProvider(runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
            read_dirs=[ref],
        )
    )
    args = calls[0]
    assert _grok_allow_tools(args) == ["Read"]
    _assert_no_forbidden_grok_flags(args)
    assert str(ref) not in args
    assert "Bash" not in args
    assert "Write" not in args
    assert "Shell" not in args


def test_grok_provider_write_dirs_empty_omits_project_allows(tmp_path):
    """#390:write_dirs empty (Topic) never grants Bash/Write even without read_dirs."""
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(_grok_ndjson("OK"))

    GrokProvider(runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
        )
    )
    args = calls[0]
    assert _grok_allow_tools(args) == []
    _assert_no_forbidden_grok_flags(args)
    assert "Bash" not in args
    assert "Write" not in args
    assert "Shell" not in args


def test_grok_provider_write_dirs_grants_bash_and_write(tmp_path):
    """#390 §8.1 A:write_dirs non-empty → --allow Bash + --allow Write.

    grok CLI was not on PATH in the impl env. Tool names are the xAI-recognized
    pair: Bash (not Shell) and Write (Edit alias). Paths are not passed as argv.
    """
    cache = tmp_path / "cache"
    scratch = tmp_path / "scratch"
    cache.mkdir()
    scratch.mkdir()
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(_grok_ndjson("OK"))

    GrokProvider(runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
            write_dirs=[cache, scratch],
        )
    )
    args = calls[0]
    assert _grok_allow_tools(args) == ["Bash", "Write"]
    _assert_no_forbidden_grok_flags(args)
    assert str(cache) not in args
    assert str(scratch) not in args
    assert "Shell" not in args
    assert "Read" not in args


def test_grok_provider_write_dirs_plus_read_dirs_keeps_both_allows(tmp_path):
    ref = tmp_path / "corpus"
    cache = tmp_path / "cache"
    ref.mkdir()
    cache.mkdir()
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(_grok_ndjson("OK"))

    GrokProvider(runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
            read_dirs=[ref],
            write_dirs=[cache],
        )
    )
    assert _grok_allow_tools(calls[0]) == ["Read", "Bash", "Write"]
    _assert_no_forbidden_grok_flags(calls[0])


def test_grok_provider_write_dirs_fail_closed_on_workspace_sandbox(tmp_path, monkeypatch):
    """#390:GROK_SANDBOX=workspace would block cwd-outside writes → fail-closed."""
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("GROK_SANDBOX", "workspace")
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(_grok_ndjson("OK"))

    with pytest.raises(RuntimeError, match="GROK_SANDBOX"):
        GrokProvider(runner=fake_runner).run(
            AgentConfig(
                persona="P",
                context="C",
                artifact_dir=tmp_path,
                model="",
                artifact="out.md",
                write_dirs=[cache],
            )
        )
    assert calls == []
    assert not (tmp_path / "out.md").exists()


def test_grok_provider_topic_path_ignores_workspace_sandbox(tmp_path, monkeypatch):
    """Topic path (write_dirs empty) is unchanged even if GROK_SANDBOX is pinned."""
    ref = tmp_path / "corpus"
    ref.mkdir()
    monkeypatch.setenv("GROK_SANDBOX", "workspace")
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(_grok_ndjson("OK"))

    GrokProvider(runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
            read_dirs=[ref],
        )
    )
    assert _grok_allow_tools(calls[0]) == ["Read"]
    _assert_no_forbidden_grok_flags(calls[0])


def test_grok_provider_identity():
    p = GrokProvider(model="")
    assert p.name == "grok"
    assert p.model == ""
    assert p.supports_project_cli is True
    assert p.supports_read_dirs is True


def test_grok_provider_raises_on_error_type(tmp_path):
    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        Path(stdout_file).write_text(
            json.dumps({"type": "error", "message": "Couldn't set model"}) + "\n"
        )

    p = GrokProvider(runner=fake_runner)
    with pytest.raises(RuntimeError):
        p.run(
            AgentConfig(
                persona="X",
                context="Y",
                artifact_dir=tmp_path,
                model="",
                artifact="out.md",
            )
        )
    assert not (tmp_path / "out.md").exists()


def test_grok_provider_raises_on_missing_text(tmp_path):
    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        # An init line but no terminal `result` line (process died mid-run).
        Path(stdout_file).write_text(json.dumps({"type": "system", "subtype": "init"}) + "\n")

    with pytest.raises(RuntimeError):
        GrokProvider(runner=fake_runner).run(
            AgentConfig(
                persona="X",
                context="Y",
                artifact_dir=tmp_path,
                model="",
                artifact="out.md",
            )
        )
    assert not (tmp_path / "out.md").exists()


def test_grok_provider_keeps_only_final_turn_text(tmp_path):
    """P0: multi-turn tool use must not glue narration onto the product (`…结构。# 标题`)."""
    narration = "先读常驻技能和必读材料，再按议题写纪要。"

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        Path(stdout_file).write_text(_grok_ndjson("# 纪要\n\n正文", narration=narration))

    res = GrokProvider(runner=fake_runner).run(
        AgentConfig(persona="P", context="C", artifact_dir=tmp_path, model="", artifact="digest.md")
    )
    assert res.result_text == "# 纪要\n\n正文"
    assert narration not in (tmp_path / "digest.md").read_text()


def test_grok_provider_raises_on_failed_result_line(tmp_path):
    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        Path(stdout_file).write_text(
            json.dumps(
                {"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "max turns"}
            )
            + "\n"
        )

    with pytest.raises(RuntimeError, match="error_max_turns"):
        GrokProvider(runner=fake_runner).run(
            AgentConfig(persona="X", context="Y", artifact_dir=tmp_path, model="", artifact="out.md")
        )
    assert not (tmp_path / "out.md").exists()


def test_grok_provider_raises_when_no_stdout(tmp_path):
    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        pass

    with pytest.raises(RuntimeError):
        GrokProvider(runner=fake_runner).run(
            AgentConfig(
                persona="X",
                context="Y",
                artifact_dir=tmp_path,
                model="",
                artifact="out.md",
            )
        )
    assert not (tmp_path / "out.md").exists()


# ---- OpenAICompatibleProvider(configured endpoint via official SDK seam)----


class _FakeMessage:
    def __init__(self, content):
        self.content = content


class _FakeChoice:
    def __init__(self, content):
        self.message = _FakeMessage(content)


class _FakeCompletion:
    def __init__(self, content):
        self.choices = [_FakeChoice(content)]


class _FakeCompletions:
    def __init__(self, calls):
        self.calls = calls

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeCompletion("endpoint 纪要")


class _FakeChat:
    def __init__(self, calls):
        self.completions = _FakeCompletions(calls)


class _FakeOpenAIClient:
    def __init__(self, calls):
        self.chat = _FakeChat(calls)


def test_openai_compatible_provider_invokes_chat_completion_and_writes_artifact(
    tmp_path,
):
    calls = []
    p = OpenAICompatibleProvider(
        base_url="https://llm.example/v1",
        api_key="secret",
        model="endpoint-model",
        client=_FakeOpenAIClient(calls),
    )
    res = p.run(
        AgentConfig(
            persona="你是X",
            context="材料Y",
            artifact_dir=tmp_path,
            model="endpoint-model",
            artifact="digest.md",
            timeout_s=12,
        )
    )
    assert calls == [
        {
            "model": "endpoint-model",
            "messages": [
                {"role": "system", "content": "你是X"},
                {"role": "user", "content": "材料Y"},
            ],
            "timeout": 12,
        }
    ]
    out = tmp_path / "digest.md"
    assert out in res.artifacts
    assert out.read_text() == "endpoint 纪要"
    assert res.result_text == "endpoint 纪要"


def test_openai_compatible_provider_identity():
    p = OpenAICompatibleProvider(
        base_url="https://llm.example/v1",
        api_key="secret",
        model="endpoint-model",
        client=_FakeOpenAIClient([]),
    )
    assert p.name == "openai"
    assert p.model == "endpoint-model"


def test_openai_compatible_provider_raises_on_empty_response(tmp_path):
    class _EmptyCompletions:
        def create(self, **kwargs):
            return _FakeCompletion("")

    class _EmptyChat:
        completions = _EmptyCompletions()

    class _EmptyClient:
        chat = _EmptyChat()

    p = OpenAICompatibleProvider(
        base_url="https://llm.example/v1",
        api_key="secret",
        model="endpoint-model",
        client=_EmptyClient(),
    )
    with pytest.raises(RuntimeError):
        p.run(
            AgentConfig(
                persona="P",
                context="C",
                artifact_dir=tmp_path,
                model="endpoint-model",
                artifact="out.md",
            )
        )
    assert not (tmp_path / "out.md").exists()


# ---- #8:错误响应须抛错,不写坏产物、不记账 ----


def test_claude_code_provider_raises_on_error_response(tmp_path):
    """claude -p 报错(is_error=true,result 含错误文本)→ 抛错,不写产物。"""

    def fake_runner(cmd, args, *, cwd, input, stdout_file, timeout=None):
        # 连接中断时 claude -p 把错误塞进 result 且 is_error=true
        Path(stdout_file).write_text(
            json.dumps(
                {
                    "is_error": True,
                    "subtype": "error_during_execution",
                    "result": "API Error: Connection closed mid-response.",
                }
            )
        )

    p = ClaudeCodeProvider(model="opus", runner=fake_runner)
    with pytest.raises(RuntimeError):
        p.run(
            AgentConfig(
                persona="X",
                context="Y",
                artifact_dir=tmp_path,
                model="opus",
                artifact="out.md",
            )
        )
    assert not (tmp_path / "out.md").exists()  # 不写坏产物


def test_codex_provider_raises_when_no_last_message(tmp_path):
    """codex 失败(未产出 last-message)→ 抛错,不写产物。"""

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        pass  # 模拟 codex 失败,不写 last-message

    p = CodexProvider(model="gpt-5", runner=fake_runner)
    with pytest.raises(RuntimeError):
        p.run(
            AgentConfig(
                persona="X",
                context="Y",
                artifact_dir=tmp_path,
                model="gpt-5",
                artifact="out.md",
            )
        )
    assert not (tmp_path / "out.md").exists()


# ---- DroidProvider(driving `droid exec`,注入 runner)----


def _droid_json(final: str, *, narration: str | None = None) -> str:
    """Mimic `droid exec -o json`: final `type=result` line only (plus optional turn)."""
    lines = []
    if narration is not None:
        lines.append(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": narration}],
                    },
                },
                ensure_ascii=False,
            )
        )
    lines.append(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "duration_ms": 1200,
                "num_turns": 2,
                "result": final,
                "session_id": "s-1",
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
            ensure_ascii=False,
        )
    )
    return "\n".join(lines) + "\n"


def test_droid_provider_invokes_cli_and_reads_result_text(tmp_path):
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append((cmd, args, input, timeout, cwd))
        Path(stdout_file).write_text(_droid_json("DROID 纪要"))

    p = DroidProvider(model="custom:deepseek-v4-flash-0", runner=fake_runner)
    res = p.run(
        AgentConfig(
            persona="你是X",
            context="材料Y",
            artifact_dir=tmp_path,
            model="custom:deepseek-v4-flash-0",
            artifact="digest.md",
            timeout_s=30,
            read_dirs=[tmp_path / "corpus"],
        )
    )
    cmd, args, sent, timeout, cwd = calls[0]
    assert cmd == "droid"
    assert "exec" in args
    assert "-f" in args and "_prompt.md" in args
    assert "--output-format" in args and "json" in args
    assert "-m" in args and args[args.index("-m") + 1] == "custom:deepseek-v4-flash-0"
    assert sent is None
    assert timeout == 30
    assert Path(cwd) == tmp_path
    prompt_blob = " ".join(str(a) for a in args) + "\n" + (sent or "")
    assert "材料Y" not in prompt_blob
    written = (tmp_path / "_prompt.md").read_text()
    assert "你是X" in written and "材料Y" in written
    out = tmp_path / "digest.md"
    assert out in res.artifacts
    assert out.read_text() == "DROID 纪要"
    assert res.result_text == "DROID 纪要"
    names = {Path(a).name for a in res.artifacts}
    assert "_prompt.md" not in names and "_droid_stdout.json" not in names


def test_droid_provider_uses_medium_autonomy_and_no_unsafe_bypass(tmp_path):
    """落产物需要 medium;绝不能滑到 high / skip-permissions-unsafe。"""
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(_droid_json("OK"))

    DroidProvider(runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
        )
    )
    args = calls[0]
    assert args[args.index("--auto") + 1] == "medium"
    assert "--skip-permissions-unsafe" not in args
    assert "--auto" in args and args.count("--auto") == 1
    assert "--disable-builtin-skills" in args


def test_droid_provider_omits_model_flag_when_unconfigured(tmp_path):
    """未配置 → 不传 -m,跟随 Droid 自己的默认模型。"""
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(_droid_json("OK"))

    DroidProvider(runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
        )
    )
    args = calls[0]
    assert "-m" not in args
    assert "-r" not in args


def test_droid_provider_passes_reasoning_effort(tmp_path):
    calls = []

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        calls.append(args)
        Path(stdout_file).write_text(_droid_json("OK"))

    DroidProvider(reasoning_effort="low", runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
        )
    )
    args = calls[0]
    assert args[args.index("-r") + 1] == "low"


def test_droid_provider_takes_only_result_line(tmp_path):
    """过程叙述不得进入产物:只取 result 行的最终文本。"""

    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        Path(stdout_file).write_text(_droid_json("最终纪要", narration="我先看一下材料"))

    res = DroidProvider(runner=fake_runner).run(
        AgentConfig(
            persona="P",
            context="C",
            artifact_dir=tmp_path,
            model="",
            artifact="out.md",
        )
    )
    assert res.result_text == "最终纪要"
    assert (tmp_path / "out.md").read_text() == "最终纪要"
    assert "我先看一下材料" not in (tmp_path / "out.md").read_text()


@pytest.mark.parametrize(
    "line",
    [
        {"type": "result", "subtype": "failure", "is_error": True, "result": "Exec ended early: insufficient permission to proceed."},
        {"type": "result", "subtype": "success", "is_error": True, "result": "boom"},
        {"type": "result", "subtype": "success", "is_error": False, "result": "   "},
        {"type": "error", "message": "auth failed"},
    ],
)
def test_droid_provider_raises_and_writes_nothing_on_failure(tmp_path, line):
    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        Path(stdout_file).write_text(json.dumps(line, ensure_ascii=False) + "\n")

    with pytest.raises(RuntimeError):
        DroidProvider(runner=fake_runner).run(
            AgentConfig(
                persona="P",
                context="C",
                artifact_dir=tmp_path,
                model="",
                artifact="out.md",
            )
        )
    assert not (tmp_path / "out.md").exists()


def test_droid_provider_raises_when_stdout_missing(tmp_path):
    def fake_runner(cmd, args, *, cwd, input, stdout_file=None, timeout=None):
        pass  # 模拟 droid 没有输出

    with pytest.raises(RuntimeError):
        DroidProvider(runner=fake_runner).run(
            AgentConfig(
                persona="P",
                context="C",
                artifact_dir=tmp_path,
                model="",
                artifact="out.md",
            )
        )
    assert not (tmp_path / "out.md").exists()


def test_droid_provider_identity():
    p = DroidProvider()
    assert p.name == "droid"
    assert p.model == ""
    assert p.supports_read_dirs is True
    assert p.supports_project_cli is True

