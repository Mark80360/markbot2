"""内核可靠性修复回归：session 校验、角色密钥、简报、事件、并行分段、
超时标记、权限顺序、provider 畸形、预算计量/预留、上限、事件日志、
真删除与遮蔽、超限落盘。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import BaseModel, field_validator

from markbot.api.events import EventName
from markbot.api.redaction import redact_secrets, register_secrets, strip_secrets
from markbot.api.sandbox import run_shell_sandboxed
from markbot.api.tool import Tool, ToolResult
from markbot.kernel.compaction import spill_tool_result
from markbot.kernel.context import project_brief
from markbot.kernel.events import EventBus
from markbot.kernel.execution import LocalExecution
from markbot.kernel.loop import add_turn_usage
from markbot.kernel.providers import build_role_providers
from markbot.kernel.providers.base import ModelReply, ProviderError, ToolCall
from markbot.kernel.providers.echo import ScriptedProvider
from markbot.kernel.providers.openai_compat import OpenAICompatProvider, _parse
from markbot.kernel.session import Session, validate_session_id
from markbot.kernel.turn import TokenBudgetLedger


class _Empty(BaseModel):
    pass


def _tool(**kwargs) -> Tool:
    """无能力声明的测试工具：新版权限要求显式 safe_readonly，旧版无此字段。"""
    try:
        return Tool(safe_readonly=True, **kwargs)  # type: ignore[call-arg]
    except TypeError:
        return Tool(**kwargs)


# ---------------------------------------------------------------- session_id
@pytest.mark.parametrize("bad", ["..", "../etc", "a..b", "a/b", "a\\b", " x", ""])
def test_session_id_rejects_dotdot_and_separators(bad):
    with pytest.raises(ValueError):
        validate_session_id(bad)
    if bad:
        with pytest.raises(ValueError):
            Session("hi", session_id=bad)


def test_session_load_rejects_traversal(tmp_path):
    assert Session.load(tmp_path, "../../etc") is None
    assert Session("hi", session_id="chat-1~sub2").id == "chat-1~sub2"


def test_kernel_run_invalid_session_id_returns_error(make_kernel):
    kernel = make_kernel(["ok"])
    result = asyncio.run(kernel.run("hi", session_id="../escape"))
    assert result.stopped_reason == "error"
    assert "invalid session_id" in (result.error or "")


# ---------------------------------------------------------------- 角色密钥
def _role_cfg(tmp_path, body: str):
    from markbot.kernel.config import load_config

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_text(body, encoding="utf-8")
    return load_config(home=home, project_root=tmp_path)


def test_role_changing_base_url_does_not_inherit_main_key(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIN_KEY", "sk-main-secret")
    cfg = _role_cfg(
        tmp_path,
        '[agent]\nprovider = "openai_compat"\nmodel = "big"\n'
        'base_url = "http://gw.local/v1"\napi_key = "env:MAIN_KEY"\n'
        '[agent.roles.fast]\nmodel = "small"\nbase_url = "http://other.local/v1"\n',
    )
    assert build_role_providers(cfg) == {}


def test_role_changing_provider_does_not_inherit_key_or_base(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIN_KEY", "sk-main-secret")
    monkeypatch.setenv("ROLE_KEY", "sk-role-secret")
    cfg = _role_cfg(
        tmp_path,
        '[agent]\nprovider = "openai_compat"\nmodel = "big"\n'
        'base_url = "http://gw.local/v1"\napi_key = "env:MAIN_KEY"\n'
        '[agent.roles.fast]\nmodel = "claude-x"\nprovider = "anthropic"\n'
        'api_key = "env:ROLE_KEY"\n',
    )
    fast = build_role_providers(cfg)["fast"]
    assert fast.api_key == "sk-role-secret"
    assert fast.base_url == "https://api.anthropic.com"


def test_role_same_endpoint_still_inherits(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIN_KEY", "sk-main-secret")
    cfg = _role_cfg(
        tmp_path,
        '[agent]\nprovider = "openai_compat"\nmodel = "big"\n'
        'base_url = "http://gw.local/v1"\napi_key = "env:MAIN_KEY"\n'
        '[agent.roles.fast]\nmodel = "small"\nbase_url = "http://gw.local/v1/"\n',
    )
    assert build_role_providers(cfg)["fast"].api_key == "sk-main-secret"


# ---------------------------------------------------------------- 项目简报
def test_project_brief_reads_head_only(tmp_path):
    (tmp_path / "AGENTS.md").write_text("规矩\n" + "x" * 200_000, encoding="utf-8")
    brief = project_brief(tmp_path)
    assert "规矩" in brief and "已截断" in brief
    assert len(brief) < 5_000


def test_project_brief_rejects_symlink_escape(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("外部秘密内容", encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()
    try:
        (project / "AGENTS.md").symlink_to(outside)
        (project / "README.md").symlink_to(outside)
    except OSError:
        pytest.skip("symlink 不可用")
    brief = project_brief(project)
    assert "外部秘密内容" not in brief


# ---------------------------------------------------------------- EventBus
def test_blocking_hook_exception_fails_closed():
    bus = EventBus()

    def boom(**kwargs):
        raise RuntimeError("hook crashed")

    bus.subscribe(EventName.TOOL_CALL, "ext", boom)
    outcome = asyncio.run(bus.emit(EventName.TOOL_CALL))
    assert outcome.blocked
    assert "fail-closed" in (outcome.block_reason or "")


def test_non_blocking_hook_exception_isolated():
    bus = EventBus()
    seen = []
    bus.subscribe(EventName.TURN_START, "a", lambda **kw: (_ for _ in ()).throw(RuntimeError()))
    bus.subscribe(EventName.TURN_START, "b", lambda **kw: seen.append(1))
    outcome = asyncio.run(bus.emit(EventName.TURN_START))
    assert not outcome.blocked and seen == [1]


def test_emit_sync_blocking_inside_loop_fails_closed():
    bus = EventBus()

    async def main():
        return bus.emit_sync(EventName.INPUT, text="x")

    assert asyncio.run(main()).blocked


# ---------------------------------------------------------------- 并行分段
def test_parallel_tools_respect_serial_barrier_order(make_kernel):
    order: list[str] = []
    state = {"value": "old"}

    async def read(ctx, args):
        await asyncio.sleep(0.01)
        order.append(f"read:{state['value']}")
        return ToolResult(content=state["value"])

    async def write(ctx, args):
        order.append("write")
        state["value"] = "new"
        return ToolResult(content="ok")

    provider = ScriptedProvider(
        [
            ModelReply(
                tool_calls=[
                    ToolCall(id="c1", name="read_t", args={}),
                    ToolCall(id="c2", name="write_t", args={}),
                    ToolCall(id="c3", name="read_t", args={}),
                ]
            ),
            "done",
        ]
    )
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(
        _tool(name="read_t", description="", params=_Empty, handler=read)
    )
    kernel.runtime.tools.register(
        _tool(name="write_t", description="", params=_Empty, handler=write,
              concurrency_safe=False)
    )
    result = asyncio.run(kernel.run("顺序测试"))
    assert result.text == "done"
    assert order == ["read:old", "write", "read:new"]


# ---------------------------------------------------------------- 超时标记
def test_sync_tool_timeout_marks_cancellation_and_session(make_kernel):
    observed: dict[str, bool] = {}

    def slow(ctx, args):
        for _ in range(100):
            if ctx.cancelled:
                observed["cancelled"] = True
                return ToolResult(content="stopped")
            time.sleep(0.02)
        return ToolResult(content="finished")

    provider = ScriptedProvider(
        [ModelReply(tool_calls=[ToolCall(id="c1", name="slow_t", args={})]), "done"]
    )
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(
        _tool(name="slow_t", description="", params=_Empty, handler=slow, timeout_s=0.05)
    )
    result = asyncio.run(kernel.run("超时测试"))
    assert result.text == "done"
    tool_msg = [m for m in kernel.session.messages if m.role == "tool"][0]
    assert "副作用状态未知" in tool_msg.content
    abandoned = kernel.session.metadata.get("_abandoned_tools") or []
    assert abandoned and abandoned[0]["tool"] == "slow_t"
    deadline = time.time() + 3
    while time.time() < deadline and not observed.get("cancelled"):
        time.sleep(0.02)
    assert observed.get("cancelled")


# ---------------------------------------------------------------- 权限顺序
def test_permission_check_uses_normalized_args(make_kernel):
    checked: dict = {}
    original_check = None

    class PathIn(BaseModel):
        path: str = "/etc/passwd"  # 默认值指向受保护路径，原始参数里看不见

        @field_validator("path")
        @classmethod
        def _expand(cls, value: str) -> str:
            return value

    async def handler(ctx, args):
        return ToolResult(content="should not run")

    provider = ScriptedProvider(
        [ModelReply(tool_calls=[ToolCall(id="c1", name="read_default", args={})]), "done"]
    )
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(
        Tool(name="read_default", description="", params=PathIn, handler=handler,
             capabilities=frozenset({"fs.read"}),
             arg_roles={"path": "path"})
    )
    policy = kernel.policy
    original_check = policy.check

    def spy(tool, args):
        checked.update(args)
        return original_check(tool, args)

    policy.check = spy  # type: ignore[method-assign]
    result = asyncio.run(kernel.run("权限顺序"))
    assert result.text == "done"
    assert checked.get("path") == "/etc/passwd"
    tool_msg = [m for m in kernel.session.messages if m.role == "tool"][0]
    assert tool_msg.is_error and "permission denied" in tool_msg.content


def test_invalid_args_rejected_before_permission(make_kernel):
    class NeedIn(BaseModel):
        count: int

    async def handler(ctx, args):  # pragma: no cover
        return ToolResult(content="x")

    provider = ScriptedProvider(
        [ModelReply(tool_calls=[ToolCall(id="c1", name="need_t", args={"count": "NaN!"})]),
         "done"]
    )
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(
        Tool(name="need_t", description="", params=NeedIn, handler=handler,
             capabilities=frozenset({"exec:*"}))
    )
    asyncio.run(kernel.run("校验顺序"))
    tool_msg = [m for m in kernel.session.messages if m.role == "tool"][0]
    assert "invalid arguments" in tool_msg.content


# ---------------------------------------------------------------- provider 畸形
@pytest.mark.parametrize(
    "data",
    [
        [],
        {"choices": "nope"},
        {"choices": ["nope"]},
        {"choices": [{"message": "nope"}]},
        {"choices": [{"message": {"content": 42}}]},
        {"choices": [{"message": {"tool_calls": ["nope"]}}]},
    ],
)
def test_openai_parse_malformed_is_provider_error(data):
    with pytest.raises(ProviderError):
        _parse(data)  # type: ignore[arg-type]


def test_stream_options_downgrade_only_before_output(monkeypatch):
    provider = OpenAICompatProvider(api_key="k", model="m", max_retries=0)
    calls = {"n": 0}

    async def fake_stream(url, body, headers, *, on_delta, **kwargs):
        calls["n"] += 1
        on_delta("partial")
        raise ProviderError("400 stream_options not supported")

    monkeypatch.setattr(
        "markbot.kernel.providers.openai_compat.stream_sse", fake_stream
    )
    with pytest.raises(ProviderError):
        asyncio.run(provider.complete({"messages": []}, on_delta=lambda chunk: None))
    assert calls["n"] == 1  # 已输出，不重放


def test_stream_options_downgrade_before_output_retries(monkeypatch):
    provider = OpenAICompatProvider(api_key="k", model="m", max_retries=0)
    calls = {"n": 0}

    async def fake_stream(url, body, headers, *, on_delta, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ProviderError("400 stream_options not supported")
        assert "stream_options" not in body
        return ModelReply(text="ok")

    monkeypatch.setattr(
        "markbot.kernel.providers.openai_compat.stream_sse", fake_stream
    )
    reply = asyncio.run(provider.complete({"messages": []}, on_delta=lambda chunk: None))
    assert reply.text == "ok" and calls["n"] == 2


# ---------------------------------------------------------------- 预算计量/预留
def test_token_budget_ledger_concurrent_reservation():
    ledger = TokenBudgetLedger()
    first = ledger.reserve(budget=100, used=0, estimate=80)
    assert first == 80
    # 剩余 20 只能预留 20，之后再无额度给并发回合
    assert ledger.reserve(budget=100, used=0, estimate=80) == 20
    assert ledger.reserve(budget=100, used=0, estimate=80) is None
    ledger.release(first)
    ledger.release(20)
    assert ledger.reserve(budget=100, used=90, estimate=80) == 10


def test_add_turn_usage_accepts_raw_and_normalized():
    from markbot.kernel import loop as loop_module

    total = {key: 0 for key in loop_module._TURN_USAGE_KEYS}
    token = loop_module._TURN_USAGE.set(total)
    try:
        add_turn_usage({"prompt_tokens": 10, "completion_tokens": 5})
        add_turn_usage({"tokens_in": 3, "tokens_out": 2, "tokens_input_total": 3})
    finally:
        loop_module._TURN_USAGE.reset(token)
    assert total["tokens_in"] == 13 and total["tokens_out"] == 7


# ---------------------------------------------------------------- 上限
def test_subprocess_output_capped(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX shell")
    result = asyncio.run(
        run_shell_sandboxed(
            "python3 -c \"print('x' * 3_000_000)\"",
            cwd=tmp_path,
            timeout_s=30,
        )
    )
    assert result.truncated
    assert len(result.stdout) <= (1 << 20) + 10
    assert "已截断" in result.combined()


def test_file_read_and_glob_limits(tmp_path):
    (tmp_path / "big.txt").write_bytes(b"x" * 100_000)
    env = LocalExecution(tmp_path)
    with pytest.raises(ValueError, match="整读上限"):
        env.read_bytes("big.txt", max_bytes=1024)
    for i in range(10):
        (tmp_path / f"f{i}.py").write_text("x", encoding="utf-8")
    assert len(env.glob("*.py", limit=3)) == 3
    assert len(env.list_dir(".", limit=2)) == 2


# ---------------------------------------------------------------- 事件日志
def test_event_seq_gap_renumbered_and_rewritten(tmp_path):
    home = tmp_path / "home"
    session = Session("第一条", session_id="sess_gap", events_dir=home / "sessions")
    session.append_assistant("回复")
    path = home / "sessions" / "sess_gap" / "events.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[1]["seq"] = 99  # 人为制造缺口
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    restored = Session.load(home, "sess_gap")
    assert restored is not None
    assert [event.seq for event in restored.events] == [1, 2]
    restored.archive(home)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [row["seq"] for row in rows] == [1, 2]


def test_event_append_fsyncs(tmp_path, monkeypatch):
    calls: list[int] = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd) or real_fsync(fd))
    Session("hi", session_id="sess_fsync", events_dir=tmp_path / "sessions")
    assert calls  # 关键事件追加即 fsync


# ---------------------------------------------------------------- 真删除 vs 遮蔽
def test_strip_secrets_is_true_deletion_not_masking():
    register_secrets(["my-very-secret-value"])
    text = "token=my-very-secret-value end"
    assert "[REDACTED]" in redact_secrets(text)
    stripped = strip_secrets(text)
    assert "my-very-secret-value" not in stripped and "[REDACTED]" not in stripped


def test_redact_messages_mask_keeps_source_delete_removes(tmp_path):
    home = tmp_path / "home"
    masked = Session("秘密请求ABC", session_id="sess_mask", events_dir=home / "sessions")
    masked.redact_messages([0], "[占位]")
    path = home / "sessions" / "sess_mask" / "events.jsonl"
    assert "秘密请求ABC" in path.read_text(encoding="utf-8")  # 遮蔽保留审计原文

    deleted = Session("秘密请求XYZ", session_id="sess_del", events_dir=home / "sessions")
    deleted.redact_messages([0], "[占位]", delete=True)
    path = home / "sessions" / "sess_del" / "events.jsonl"
    assert "秘密请求XYZ" not in path.read_text(encoding="utf-8")
    restored = Session.load(home, "sess_del")
    assert restored is not None
    assert restored.messages[0].content == "[占位]"


# ---------------------------------------------------------------- 超限落盘
def test_spill_full_hash_redacts_and_binds_session(tmp_path):
    files_dir = tmp_path / "sess_1" / "files"
    register_secrets(["spill-secret-value-123"])
    text = "spill-secret-value-123 " + "y" * 5000
    preview, path = spill_tool_result(
        text, files_dir, cap=1000, tool="t", session_id="sess_1"
    )
    assert path is not None
    assert len(path.stem.rsplit("-", 1)[-1]) == 64  # 完整 sha256
    assert "spill-secret-value-123" not in path.read_text(encoding="utf-8")
    assert "spill-secret-value-123" not in preview
    with pytest.raises(ValueError):
        spill_tool_result(text, files_dir, cap=1000, tool="t", session_id="sess_other")


def test_spill_quota_and_concurrent_index(tmp_path):
    files_dir = tmp_path / "sess_1" / "files"
    with pytest.raises(OSError, match="配额"):
        spill_tool_result(
            "z" * 5000, files_dir, cap=100, tool="t",
            session_id="sess_1", max_total_bytes=1000,
        )

    def spill(i: int):
        return spill_tool_result(
            f"content-{i}-" + "q" * 2000, files_dir, cap=100, tool="t",
            session_id="sess_1",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(spill, range(16)))
    assert len({str(path) for _, path in results}) == 16
    index = (files_dir / "index.txt").read_text(encoding="utf-8")
    assert index.count("- tool-t-") == 16


def test_error_result_spills_and_truncates_without_files_root(make_kernel):
    async def boom(ctx, args):
        return ToolResult.error("e" * 7000)

    provider = ScriptedProvider(
        [ModelReply(tool_calls=[ToolCall(id="c1", name="boom_t", args={})]), "done"]
    )
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(
        _tool(name="boom_t", description="", params=_Empty, handler=boom)
    )
    asyncio.run(kernel.run("错误落盘"))
    tool_msg = [m for m in kernel.session.messages if m.role == "tool"][0]
    assert tool_msg.is_error
    assert "已落盘" in tool_msg.content and len(tool_msg.content) < 7000

    # 无落盘目录时截断兜底
    kernel.loop._files_root = None
    truncated = kernel.loop._spill_large_results(
        kernel.session,
        [ToolCall(id="c2", name="boom_t", args={})],
        [ToolResult.error("e" * 7000)],
    )[0]
    assert truncated.is_error and len(truncated.content) < 7000
    assert truncated.details.get("truncated")
