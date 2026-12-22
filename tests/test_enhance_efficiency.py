"""停滞检测 + 只读缓存 + 结果去重 + 验证闭环核心逻辑（kernel.efficiency）。"""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from markbot.api.tool import Tool, ToolResult
from markbot.kernel import efficiency as eff
from markbot.kernel.config import load_config


def ok(text="done"):
    return ToolResult(content=text)


def err(text="boom"):
    return ToolResult.error(text)


class _Args(BaseModel):
    path: str = ""


def make_tool(name="read_file", caps=frozenset({"fs.read:./**"}), readonly=True):
    return Tool(
        name=name, description="", params=_Args,
        handler=lambda ctx, args: ok(), capabilities=caps, safe_readonly=readonly,
    )


# ------------------------------------------------------------------ 停滞
def test_repeat_same_call_same_result_warns_once_then_stops():
    t = eff.StagnationTracker()
    signals = [t.observe("read_file", {"path": "a.py"}, ok("x")) for _ in range(5)]
    assert [s.level for s in signals] == ["none", "none", "warn", "none", "stop"]
    assert signals[2].reasons == ("repeat",)
    assert "换策略" in signals[2].message
    assert "已尝试路径" in signals[4].report
    assert "read_file" in signals[4].report


def test_param_change_is_not_stagnation():
    t = eff.StagnationTracker()
    for i in range(10):
        assert t.observe("read_file", {"path": f"f{i}.py"}, ok("same")).level == "none"


def test_result_change_is_progress_polling_not_stagnation():
    t = eff.StagnationTracker()
    for i in range(10):
        assert t.observe("process_read", {"id": 1}, ok(f"progress {i}%")).level == "none"


def test_canonical_args_key_order_and_number_form():
    assert eff.canonical_args({"b": 1, "a": [1.0, {"y": 2, "x": 3}]}) == \
        eff.canonical_args({"a": [1, {"x": 3, "y": 2}], "b": 1.0})
    t = eff.StagnationTracker(repeat_warn=2, repeat_stop=3)
    assert t.observe("grep", {"a": 1, "b": 2}, ok("r")).level == "none"
    assert t.observe("grep", {"b": 2, "a": 1}, ok("r")).level == "warn"


def test_consecutive_failures_warn_and_stop_but_success_resets():
    t = eff.StagnationTracker(failure_warn=3, failure_stop=5,
                              repeat_warn=0, repeat_stop=0,
                              no_progress_warn=0, no_progress_stop=0)
    assert t.observe("run", {"c": "a"}, err("e1")).level == "none"
    assert t.observe("run", {"c": "b"}, err("e2")).level == "none"
    # 正常调试：改完（成功）后失败连续段清零，不误伤重试
    assert t.observe("edit_file", {"path": "a.py"}, ok("edited")).level == "none"
    assert t.observe("run", {"c": "a"}, err("e3")).level == "none"
    assert t.observe("run", {"c": "b"}, err("e4")).level == "none"
    warn = t.observe("run", {"c": "c"}, err("e5"))
    assert warn.level == "warn" and warn.reasons == ("failures",)
    assert t.observe("run", {"c": "d"}, err("e6")).level == "none"  # 同段只警告一次
    stop = t.observe("run", {"c": "e"}, err("e7"))
    assert stop.level == "stop" and "e7" in stop.report


def test_no_progress_catches_alternating_repeats():
    t = eff.StagnationTracker(repeat_warn=0, repeat_stop=0,
                              failure_warn=0, failure_stop=0,
                              no_progress_warn=4, no_progress_stop=6)
    levels = []
    for i in range(8):  # A B A B…：单签名重复检测关闭时靠无进展兜底
        levels.append(t.observe("read_file", {"path": "ab"[i % 2]}, ok("x")).level)
    assert levels[:4] == ["none", "none", "none", "none"]  # 前两次是新签名=进展
    assert "warn" in levels and levels[-1] == "stop"


def test_explicit_progress_clears_repeat_counts():
    t = eff.StagnationTracker(repeat_warn=3, repeat_stop=5)
    t.observe("read_file", {"path": "a.py"}, ok("x"))
    t.observe("read_file", {"path": "a.py"}, ok("x"))
    # 写文件成功后重读同一内容不是停滞
    assert t.observe("edit_file", {"path": "a.py"}, ok("edited"),
                     progressed=True).level == "none"
    assert t.observe("read_file", {"path": "a.py"}, ok("x")).level == "none"
    assert t.observe("read_file", {"path": "a.py"}, ok("x")).level == "none"
    t.note_progress()
    assert t.observe("read_file", {"path": "a.py"}, ok("x")).level == "none"


def test_stagnation_threshold_validation_and_disabled():
    with pytest.raises(ValueError):
        eff.StagnationTracker(repeat_warn=5, repeat_stop=5)
    t = eff.StagnationTracker(repeat_warn=0, repeat_stop=0, failure_warn=0,
                              failure_stop=0, no_progress_warn=0, no_progress_stop=0)
    for _ in range(20):
        assert t.observe("x", {}, err()).level == "none"


def test_stop_report_redacts_secrets_in_args():
    t = eff.StagnationTracker(repeat_warn=2, repeat_stop=3)
    for _ in range(3):
        signal = t.observe("run", {"command": "curl -H 'Authorization: Bearer sk-1234567890abcdefghij'"}, err())
    assert signal.level == "stop"
    assert "sk-1234567890abcdefghij" not in signal.report


# ------------------------------------------------------------------ 缓存
def test_cache_hit_miss_and_stats():
    cache = eff.ReadonlyCache(ttl_s=30)
    tool = make_tool()
    assert cache.get(tool, {"path": "a.py"}) is None
    assert cache.put(tool, {"path": "a.py"}, ok("content"))
    hit = cache.get(tool, {"path": "a.py"})
    assert hit is not None and hit.content == "content"
    assert hit.details["cached"] is True
    assert cache.get(tool, {"path": "b.py"}) is None
    stats = cache.stats()
    assert stats["hits"] == 1 and stats["misses"] == 2 and stats["entries"] == 1


def test_cache_only_safe_readonly_read_caps():
    cache = eff.ReadonlyCache()
    write = make_tool("write_file", frozenset({"fs.write:./**"}), readonly=False)
    git = make_tool("git_status", frozenset({"exec:git"}), readonly=True)
    browser = make_tool("browser_snapshot", frozenset({"browser"}), readonly=True)
    for tool in (write, git, browser):
        assert not eff.is_cacheable(tool)
        assert cache.put(tool, {"path": "a"}, ok()) is False
        assert cache.get(tool, {"path": "a"}) is None
    # v2: safe_readonly 永不触发缓存失效（旧语义让只读调用清全缓存）
    assert eff.tool_may_mutate(write) and not eff.tool_may_mutate(git)
    assert not eff.tool_may_mutate(make_tool())


def test_cache_ttl_expiry_with_injected_clock():
    now = [100.0]
    cache = eff.ReadonlyCache(ttl_s=10, clock=lambda: now[0])
    tool = make_tool()
    cache.put(tool, {"path": "a"}, ok("v"))
    now[0] += 10
    assert cache.get(tool, {"path": "a"}) is not None  # 恰好 TTL 内仍命中
    now[0] += 0.1
    assert cache.get(tool, {"path": "a"}) is None
    assert cache.stats()["expirations"] == 1


def test_cache_lru_and_size_bounds():
    cache = eff.ReadonlyCache(max_entries=2, max_chars=10, max_entry_chars=6)
    tool = make_tool()
    assert cache.put(tool, {"path": "big"}, ok("x" * 7)) is False  # 单条超限
    cache.put(tool, {"path": "a"}, ok("12345"))
    cache.put(tool, {"path": "b"}, ok("12345"))
    assert cache.get(tool, {"path": "a"}) is not None  # a 变为最近使用
    cache.put(tool, {"path": "c"}, ok("12345"))        # 淘汰 b（LRU 且总量有界）
    assert cache.get(tool, {"path": "b"}) is None
    assert cache.stats()["entries"] == 2
    assert cache.stats()["chars"] <= 10


def test_cache_errors_not_cached_and_fingerprint_separates():
    cache = eff.ReadonlyCache()
    tool = make_tool()
    assert cache.put(tool, {"path": "a"}, err()) is False
    cache.put(tool, {"path": "a"}, ok("v1"), fingerprint="ws1")
    assert cache.get(tool, {"path": "a"}, fingerprint="ws2") is None
    assert cache.get(tool, {"path": "a"}, fingerprint="ws1").content == "v1"


def test_cache_invalidate_by_path_and_all():
    cache = eff.ReadonlyCache()
    tool = make_tool()
    grep = make_tool("grep_search")
    cache.put(tool, {"path": "src/a.py"}, ok("a"))
    cache.put(tool, {"path": "src/b.py"}, ok("b"))
    cache.put(grep, {"pattern": "x"}, ok("g"))  # 无路径依赖
    removed = cache.invalidate(["src/a.py"])
    assert removed == 2  # a.py 条目 + 无依赖信息的 grep 条目（保守）
    assert cache.get(tool, {"path": "src/b.py"}) is not None
    assert cache.invalidate() == 1
    assert cache.stats()["entries"] == 0
    # 目录级失效覆盖子路径；按工具失效
    cache.put(tool, {"path": "src/deep/c.py"}, ok("c"))
    cache.put(grep, {"path": "src", "pattern": "y"}, ok("g2"))
    assert cache.invalidate(["src"], tool="read_file") == 1
    assert cache.get(grep, {"path": "src", "pattern": "y"}) is not None


def test_workspace_fingerprint_changes_with_file(tmp_path):
    target = tmp_path / "a.py"
    target.write_text("x", encoding="utf-8")
    before = eff.workspace_fingerprint(tmp_path, ["a.py"])
    assert before == eff.workspace_fingerprint(tmp_path, ["a.py"])
    target.write_text("xyz", encoding="utf-8")
    assert eff.workspace_fingerprint(tmp_path, ["a.py"]) != before
    assert eff.workspace_fingerprint(tmp_path, ["missing.py"]) != before


# ------------------------------------------------------------------ 去重
def test_dedupe_keeps_first_and_references_it():
    big = "x" * 600
    outcome = eff.dedupe_results(
        [ok(big), ok("short"), ok(big)], ids=["call1", "call2", "call3"]
    )
    assert outcome.results[0].content == big
    assert outcome.results[1].content == "short"
    assert "call1" in outcome.results[2].content
    assert outcome.results[2].details["deduped_from"] == "call1"
    assert outcome.replaced == 1 and outcome.saved_chars > 0


def test_dedupe_across_batches_and_bounds():
    big = "y" * 600
    first = eff.dedupe_results([ok(big)], ids=["c1"])
    second = eff.dedupe_results([ok(big)], ids=["c2"], seen=first.seen)
    assert second.replaced == 1 and "c1" in second.results[0].content
    # 小结果不去重；成功与错误同内容不混淆；seen 有界
    assert eff.dedupe_results([ok("s"), ok("s")]).replaced == 0
    mixed = eff.dedupe_results([ok(big), err(big)], ids=["a", "b"])
    assert mixed.replaced == 0
    many = eff.dedupe_results([ok(str(i) * 600) for i in range(10)], max_seen=3)
    assert len(many.seen) == 3


def test_dedupe_does_not_mutate_inputs():
    big = "z" * 600
    results = [ok(big), ok(big)]
    eff.dedupe_results(results, ids=["a", "b"])
    assert results[1].content == big and not results[1].details


# ------------------------------------------------------------------ 验证决策
def test_verify_enforce_code_change_claimed_done():
    d = eff.decide_verification(["src/app.py"], claimed_done=True)
    assert d.needed and d.action == "require" and d.method == "tests+checks"
    assert d.tools == ("run_checks", "run_tests")
    assert d.attempts_remaining == 2 and "app.py" in d.message


def test_verify_not_claimed_done_is_pending():
    d = eff.decide_verification(["src/app.py"], claimed_done=False)
    assert d.action == "pending" and not d.message


def test_verify_off_remind_and_exhausted():
    assert eff.decide_verification(["a.py"], claimed_done=True, mode="off").action == "none"
    remind = eff.decide_verification(["a.py"], claimed_done=True, mode="remind")
    assert remind.action == "remind" and remind.attempts_remaining == 1
    again = eff.decide_verification(["a.py"], claimed_done=True, mode="remind", attempts_used=1)
    assert again.action == "exhausted"
    spent = eff.decide_verification(["a.py"], claimed_done=True, attempts_used=2)
    assert spent.action == "exhausted" and "未经验证" in spent.message
    with pytest.raises(ValueError):
        eff.decide_verification(["a.py"], claimed_done=True, mode="strict")


def test_verify_no_change_or_already_verified():
    assert not eff.decide_verification([], claimed_done=True).needed
    assert not eff.decide_verification(
        ["a.py"], claimed_done=True, already_verified=True).needed


def test_verify_docs_only_reread_remind_not_enforce():
    d = eff.decide_verification(["README.md", "config.toml"], claimed_done=True)
    assert d.action == "remind" and d.method == "reread" and not d.tools
    assert eff.decide_verification(["README.md"], claimed_done=False).action == "none"


def test_verify_uses_injected_dev_detectors(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n[tool.ruff]\n",
                                            encoding="utf-8")
    (tmp_path / "tests").mkdir()
    from markbot.extensions.dev import detect_checks, detect_tests

    d = eff.decide_verification(
        ["src/app.py", "tests/test_app.py"], claimed_done=True, root=tmp_path,
        detect_tests=detect_tests, detect_checks=detect_checks,
    )
    assert d.method == "tests+checks" and d.framework == "pytest"
    assert any("pytest" in c and "tests/test_app.py" in c for c in d.commands)
    assert any("ruff" in c for c in d.commands)


def test_verify_configured_commands_and_reread_fallback(tmp_path):
    d = eff.decide_verification(
        ["a.py"], claimed_done=True, root=tmp_path,
        test_command="make test", check_commands=["make lint"],
    )
    assert d.commands == ("make lint", "make test") and d.method == "tests+checks"
    none_detected = eff.decide_verification(
        ["a.py"], claimed_done=True, root=tmp_path,
        detect_tests=lambda root, paths: None, detect_checks=lambda root: [],
    )
    assert none_detected.method == "reread" and not none_detected.tools
    assert none_detected.action == "require"  # enforce 下回读也是硬要求


def test_classify_and_claims_completion():
    code, other = eff.classify_changed_files(
        ["src/a.py", "README.md", "Makefile", "src/a.py", "data.json"])
    assert code == ("src/a.py", "Makefile") and other == ("README.md", "data.json")
    assert eff.is_test_file("tests/test_a.py") and eff.is_test_file("a.test.ts")
    assert not eff.is_test_file("src/contest.py")
    assert eff.claims_completion("已修复该问题，测试通过。")
    assert not eff.claims_completion("尚未完成，还差一步。")
    assert not eff.claims_completion("我先看一下代码。")


# ------------------------------------------------------------------ 配置
def test_config_defaults_match_efficiency_constants(tmp_path):
    cfg = load_config(home=tmp_path, project_root=tmp_path)
    assert cfg.dev.verify_mode == "enforce"
    assert cfg.dev.verify_max_attempts == eff.DEFAULT_VERIFY_MAX_ATTEMPTS
    assert cfg.efficiency.stagnation_repeat_warn == eff.DEFAULT_REPEAT_WARN
    assert cfg.efficiency.stagnation_no_progress_stop == eff.DEFAULT_NO_PROGRESS_STOP
    assert cfg.efficiency.cache_ttl_s == eff.DEFAULT_CACHE_TTL_S
    assert cfg.efficiency.dedupe_min_chars == eff.DEFAULT_DEDUPE_MIN_CHARS
    tracker = eff.StagnationTracker.from_config(cfg.efficiency)
    assert tracker.observe("x", {}, ok()).level == "none"
    assert eff.ReadonlyCache.from_config(cfg.efficiency).enabled
    assert eff.resolve_verify_mode(cfg.dev) == "enforce"


def test_config_dev_and_efficiency_sections(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[dev]\nverify_mode = "remind"\nverify_max_attempts = 3\n'
        "[efficiency]\ncache_ttl_s = 5\nstagnation_repeat_warn = 2\n",
        encoding="utf-8",
    )
    cfg = load_config(home=tmp_path, project_root=tmp_path)
    assert cfg.dev.verify_mode == "remind" and cfg.dev.verify_max_attempts == 3
    assert cfg.efficiency.cache_ttl_s == 5 and cfg.efficiency.stagnation_repeat_warn == 2


def test_config_legacy_verify_reminder_false_means_off(tmp_path):
    (tmp_path / "config.toml").write_text("[dev]\nverify_reminder = false\n", encoding="utf-8")
    assert load_config(home=tmp_path, project_root=tmp_path).dev.verify_mode == "off"
    # 显式 verify_mode 优先于旧开关
    (tmp_path / "config.toml").write_text(
        '[dev]\nverify_reminder = false\nverify_mode = "enforce"\n', encoding="utf-8")
    assert load_config(home=tmp_path, project_root=tmp_path).dev.verify_mode == "enforce"


def test_config_invalid_verify_mode_and_thresholds_fail(tmp_path):
    (tmp_path / "config.toml").write_text('[dev]\nverify_mode = "strict"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="verify_mode"):
        load_config(home=tmp_path, project_root=tmp_path)
    (tmp_path / "config.toml").write_text(
        "[efficiency]\nstagnation_repeat_warn = 9\nstagnation_repeat_stop = 9\n",
        encoding="utf-8")
    with pytest.raises(ValueError, match="efficiency"):
        load_config(home=tmp_path, project_root=tmp_path)


def test_project_settings_cannot_weaken_verify_or_efficiency(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    (project / ".markbot").mkdir(parents=True)
    home.mkdir()
    (project / ".markbot" / "settings.toml").write_text(
        '[dev]\nverify_mode = "off"\n[efficiency]\nenabled = false\n', encoding="utf-8")
    cfg = load_config(home=home, project_root=project)
    assert cfg.dev.verify_mode == "enforce" and cfg.efficiency.enabled
    assert any("verify_mode" in w for w in cfg.warnings)
