"""长期记忆工具：显式记住、检索、遗忘与状态查询。

目标目录在 workspace 之外，权限策略无法用相对路径表达；实际约束由
``markbot.memory.store`` 的白名单（``optimizer.gate.allowed_path``）、容量检查
与写后校验承担。工具声明 ``ui`` 能力（无能力工具 fail-closed 时不被误杀，
只读工具另标 ``safe_readonly=True``）；strict 档位下
记忆只读：remember/forget 在 handler 层直接拒绝。unrestricted 档位下
覆盖/删除记忆不再逐次确认。
"""

from __future__ import annotations

import logging
from typing import Literal

from pydantic import BaseModel, Field

from markbot.api import ExtensionAPI, Tool, ToolResult
from markbot.memory.journal import Journal
from markbot.memory.provider import MemoryProvider
from markbot.memory.store import MemoryStore

# 与 kernel.context.CONTEXT_PROVIDERS 同值；扩展只依赖 api，不 import kernel
CONTEXT_PROVIDERS = "context_providers"

_logger = logging.getLogger("markbot.memory")
MAX_SEARCH_CHARS = 4_000


def _search_limit(config) -> int:
    section = (config or {}).get("memory") if isinstance(config, dict) else None
    try:
        value = int((section or {}).get("search_max_chars", MAX_SEARCH_CHARS) or MAX_SEARCH_CHARS)
    except (TypeError, ValueError, AttributeError):
        value = MAX_SEARCH_CHARS
    return max(200, min(value, 20_000))


class RememberIn(BaseModel):
    text: str = Field(description="要长期记住的一句话（事实、偏好或流程描述）")
    target: Literal["memory", "wiki", "skill"] = Field(
        default="memory",
        description="memory=常驻记忆；wiki=按需知识页；skill=可复用流程（需 steps）",
    )
    topic: str = Field(default="", description="wiki 页名或技能名（target!=memory 时必填）")
    replaces: str | list[str] = Field(
        default="",
        description="要替换掉的旧表述（可传数组一次合并多条旧条目）；留空表示新增",
    )
    key: str = Field(
        default="",
        description="冲突键（如 pref.reply_language）；同键旧条目会被自动替换",
    )
    steps: list[str] = Field(
        default_factory=list, description="target=skill 时的可执行步骤，按顺序给出"
    )
    lifespan: Literal["permanent", "durable", "ephemeral"] = Field(
        default="durable", description="时效：permanent 长期有效；durable 90 天；ephemeral 14 天"
    )


class SearchIn(BaseModel):
    query: str = Field(description="检索关键词，空格分隔")
    limit: int = Field(default=5, ge=1, le=20)
    scope: Literal["all", "memory", "wiki", "sessions"] = Field(
        default="all", description="检索范围：sessions=已归档会话历史"
    )


class ForgetIn(BaseModel):
    text: str = Field(default="", description="从常驻记忆删除包含该片段的条目")
    topic: str = Field(default="", description="删除整个 wiki 页（与 text 二选一）")


class ReadIn(BaseModel):
    topic: str = Field(
        default="",
        description="wiki 页名（如 daily-article-workspace，也接受 memory/wiki/xxx.md）；留空读常驻记忆",
    )


class EmptyIn(BaseModel):
    pass


def _store(ctx, memory_config=None) -> MemoryStore | None:
    runtime = getattr(ctx.session, "runtime", None)
    learned = getattr(runtime, "learned_dir", None)
    # memory 配置节传入：容量/检索/embedding 等阈值按用户配置生效
    return MemoryStore(learned, config=memory_config) if learned is not None else None


def _journal(ctx, memory_config=None) -> Journal | None:
    """``sessions/`` 与 ``learned/`` 同级（都在 markbot home 下）。"""
    store = _store(ctx, memory_config)
    if store is None:
        return None
    return Journal(store.root.parent, config=memory_config)


def _strict(ctx) -> bool:
    return str(getattr(getattr(ctx, "policy", None), "profile", "") or "") == "strict"


def _unrestricted(ctx) -> bool:
    policy = getattr(ctx, "policy", None)
    return bool(getattr(policy, "full_trust", False)) or str(
        getattr(policy, "profile", "") or ""
    ) == "unrestricted"


def _memory_off(ctx) -> bool:
    metadata = getattr(ctx.session, "metadata", None) or {}
    return str(metadata.get("memory", "")).lower() == "off"


def _session_id(ctx) -> str:
    return str(getattr(ctx.session, "id", ""))


def _project_rev(ctx) -> str:
    metadata = getattr(ctx.session, "metadata", None) or {}
    return str(metadata.get("project_rev", "") or "")


def _audit(ctx, level: str, message: str, **fields) -> None:
    """关键动作写进运行日志；只记路径、字符数与校验结果，不记正文。"""
    logs = getattr(ctx.session, "logs", None)
    if logs is not None:
        logs.runtime_log(level, message, session=_session_id(ctx), **fields)


def _resident_cap(section: dict, config: dict) -> int:
    """常驻记忆的注入上限：配置值之外再加一道相对上下文窗口的安全阀。

    配置里把 resident_max_chars 写成 10 万会让每轮请求都背一大段记忆；这里把上限
    收紧到上下文窗口的 5%（按 1 token≈3 字符估算），至少 4k 字符。
    """
    try:
        limit = int(section.get("resident_max_chars", 6_000) or 6_000)
    except (TypeError, ValueError):
        limit = 6_000
    if limit <= 0:
        limit = 6_000
    agent = (config or {}).get("agent") if isinstance(config, dict) else None
    try:
        window = int((agent or {}).get("context_window", 0) or 0)
    except (TypeError, ValueError, AttributeError):
        window = 0
    if window > 0:
        cap = max(4_000, int(window * 0.05 * 3))
        limit = min(limit, cap)
    return limit


def _context_factory(config):
    """常驻记忆提供者；``[memory]`` 关闭时沿用默认上限（与旧行为一致：仍注入常驻块）。"""
    section = dict((config or {}).get("memory") or {})
    enabled = bool(section.get("enabled", True))
    resident_limit = _resident_cap(section, config or {})

    def factory(learned_dir):
        if not enabled:
            return MemoryProvider(learned_dir)
        return MemoryProvider(
            learned_dir,
            resident_limit=resident_limit,
            index_limit=int(section.get("index_max_chars", 2_000)),
            show_stale=bool(section.get("show_stale", True)),
        )

    return factory


def setup(api: ExtensionAPI) -> None:
    config = getattr(api, "config", None)
    api.append_entry(CONTEXT_PROVIDERS, _context_factory(config))
    search_max_chars = _search_limit(config)
    memory_section = (config or {}).get("memory") if isinstance(config, dict) else None

    async def remember(ctx, args: RememberIn) -> ToolResult:
        if _strict(ctx):
            return ToolResult.error("strict 模式下长期记忆只读，禁止写入", denied=True)
        if _memory_off(ctx):
            _logger.info("记忆写入被拒绝 reason=session_off session=%s", _session_id(ctx))
            return ToolResult.error("本会话已关闭记忆读写（metadata.memory = off）")
        store = _store(ctx, memory_section)
        if store is None:
            return ToolResult.error("当前会话没有长期记忆目录（learned/），无法写入")
        replace_existing = bool(
            args.replaces
            or (
                args.target == "skill"
                and args.topic
                and store.skill_path(args.topic).exists()
            )
        )
        if replace_existing and not _unrestricted(ctx):
            target_desc = (
                "、".join(args.replaces)
                if isinstance(args.replaces, list)
                else (args.replaces or args.topic)
            )
            approved = await ctx.confirm(
                "更新长期记忆",
                f"将替换包含「{target_desc}」的旧内容为：\n{args.text[:200]}",
            )
            if not approved:
                _audit(ctx, "INFO", "记忆替换被取消", path=args.target)
                return ToolResult(
                    content="用户未确认，未替换长期记忆",
                    details={"written": [], "removed": [], "verified": False},
                )
        try:
            if args.target == "skill":
                if not args.topic:
                    return ToolResult.error("target=skill 需要 topic（技能名）")
                if not args.steps:
                    return ToolResult.error("target=skill 需要 steps（可执行步骤）")
                receipt = store.remember_skill(
                    args.topic,
                    args.text,
                    args.steps,
                    session_id=_session_id(ctx),
                )
            else:
                receipt = store.remember(
                    args.text,
                    target=args.target,
                    topic=args.topic,
                    replaces=args.replaces,
                    lifespan=args.lifespan,
                    key=args.key,
                    # handler 是 agent 代写：provenance 记 agent，不冒充 user
                    # （用户显式确认的替换也只是确认动作，内容仍由 agent 组织）
                    verified_by="agent",
                    sources=(_session_id(ctx),),
                    project_rev=_project_rev(ctx),
                    session_id=_session_id(ctx),
                )
        except OSError as exc:
            _logger.warning(
                "记忆写入失败 session=%s error=%s", _session_id(ctx), exc
            )
            return ToolResult.error(f"写入失败: {exc}")

        payload = receipt.as_dict()
        if not receipt.ok:
            _audit(
                ctx, "WARN", "记忆写入被拒绝", path=receipt.path, reason=receipt.message
            )
            return ToolResult(content=receipt.message or "未写入", is_error=True, details=payload)
        if not receipt.changed:
            _audit(ctx, "INFO", "记忆无变化", path=receipt.path)
            return ToolResult(content=f"无变化：{receipt.path} 已包含该条目", details=payload)
        _audit(
            ctx,
            "INFO",
            "记忆写入",
            path=receipt.path,
            chars=receipt.chars,
            removed=len(receipt.removed),
            verified=receipt.verified,
        )
        removed = f"，替换 {len(receipt.removed)} 条旧内容" if receipt.removed else ""
        fitted = f"\n{receipt.message}" if receipt.message else ""
        return ToolResult(
            content=f"已写入 {receipt.path}（{receipt.chars} 字符，校验通过{removed}）{fitted}",
            details=payload,
        )

    async def search(ctx, args: SearchIn) -> ToolResult:
        if _memory_off(ctx):
            return ToolResult.error("本会话已关闭记忆读写（metadata.memory = off）")
        store = _store(ctx, memory_section)
        if store is None:
            return ToolResult.error("当前会话没有长期记忆目录（learned/）")
        # 异步入口：索引/向量检索与归档扫描放线程池，不阻塞事件循环
        hits = await store.search_async(args.query, limit=args.limit, scope=args.scope)
        journal = _journal(ctx, memory_section)
        if args.scope in {"all", "sessions"} and journal is not None:
            for hit in await journal.search_async(args.query, limit=args.limit):
                hits.append(
                    {
                        "source": "sessions",
                        "path": f"sessions/{hit.session_id}/{hit.source}.jsonl",
                        "line": hit.line,
                        "text": hit.text,
                    }
                )
        if not hits:
            return ToolResult(content="未找到匹配的长期记忆", details={"hits": []})

        labels = {"memory": "常驻", "wiki": "wiki", "sessions": "历史"}
        lines: list[str] = []
        used = 0
        for hit in hits:
            label = labels.get(hit["source"], hit["source"])
            location = hit["path"] + (f":{hit['line']}" if hit["line"] else "")
            line = f"- [{label}] {location} — {hit['text']}"
            if used + len(line) > search_max_chars:
                lines.append("…（结果已截断，可用 memory_read 读整页）")
                break
            lines.append(line)
            used += len(line)
        return ToolResult(content="\n".join(lines), details={"hits": hits})

    async def read(ctx, args: ReadIn) -> ToolResult:
        if _memory_off(ctx):
            return ToolResult.error("本会话已关闭记忆读写（metadata.memory = off）")
        store = _store(ctx, memory_section)
        if store is None:
            return ToolResult.error("当前会话没有长期记忆目录（learned/）")
        topic = args.topic.strip()
        if "/" in topic:
            # 也接受 memory_search 返回的路径写法
            topic = topic.rsplit("/", 1)[-1]
            topic = topic[:-3] if topic.endswith(".md") else topic
        page = store.read_page(topic)
        if not page["text"]:
            return ToolResult.error(f"未找到记忆页: {topic or '常驻记忆'}")
        return ToolResult(content=f"{page['path']}\n\n{page['text']}", details=page)

    async def forget(ctx, args: ForgetIn) -> ToolResult:
        if _strict(ctx):
            return ToolResult.error("strict 模式下长期记忆只读，禁止删除", denied=True)
        if _memory_off(ctx):
            return ToolResult.error("本会话已关闭记忆读写（metadata.memory = off）")
        store = _store(ctx, memory_section)
        if store is None:
            return ToolResult.error("当前会话没有长期记忆目录（learned/），无法删除")
        if args.topic and not _unrestricted(ctx):
            approved = await ctx.confirm(
                "删除长期记忆页", f"将删除 wiki 页 {args.topic} 及其索引条目。"
            )
            if not approved:
                _logger.info("记忆删除未确认 session=%s", _session_id(ctx))
                return ToolResult.error("用户未确认，未删除")
        try:
            receipt = store.forget(
                text=args.text, topic=args.topic, session_id=_session_id(ctx)
            )
        except OSError as exc:
            _logger.warning(
                "记忆删除失败 session=%s error=%s", _session_id(ctx), exc
            )
            return ToolResult.error(f"删除失败: {exc}")

        payload = receipt.as_dict()
        if not receipt.ok:
            if receipt.archive_only:
                # session 归档只读且会记录本次调用，命中归档是必然的预期残留；
                # 可写记忆/索引/技能已经清理时不能标成 is_error，否则会触发
                # 连败停滞保护，模型也会误以为删除失败而继续批量重试。
                if receipt.changed:
                    content = (
                        f"已从长期记忆删除 {len(receipt.removed)} 处；"
                        f"session 归档仍保留 {len(receipt.remaining)} 处历史原文"
                        "（只读归档按设计不修改，属于正常提示，无需重试）。"
                    )
                else:
                    content = (
                        "长期记忆中没有找到可删除的条目；"
                        f"session 归档仍保留 {len(receipt.remaining)} 处历史原文"
                        "（只读归档按设计不修改，属于正常提示，无需重试）。"
                    )
                _audit(
                    ctx,
                    "INFO",
                    "记忆删除完成（归档保留历史引用）",
                    path=receipt.path,
                    removed=len(receipt.removed),
                    archive_remaining=len(receipt.remaining),
                    changed=receipt.changed,
                )
                return ToolResult(content=content, details=payload)
            _audit(
                ctx, "WARN", "记忆删除被拒绝", path=receipt.path, reason=receipt.message
            )
            return ToolResult(content=receipt.message or "未删除", is_error=True, details=payload)
        if not receipt.changed:
            return ToolResult(content=f"{receipt.path}：{receipt.message}", details=payload)
        _audit(
            ctx,
            "INFO",
            "记忆删除",
            path=receipt.path,
            removed=len(receipt.removed),
            verified=receipt.verified,
        )
        return ToolResult(
            content=f"已从 {receipt.path} 删除 {len(receipt.removed)} 条：校验通过",
            details=payload,
        )

    async def status(ctx, args: EmptyIn) -> ToolResult:
        store = _store(ctx, memory_section)
        if store is None:
            return ToolResult.error("当前会话没有长期记忆目录（learned/）")
        info = store.status()
        lines = [
            f"常驻记忆: {info['resident']['path']}"
            f"（{info['resident']['chars']}/{info['resident']['limit']} 字符）",
            f"wiki: {info['wiki']['path']}（{info['wiki']['pages']} 页："
            f"{'、'.join(info['wiki']['topics']) or '无'}）",
            f"常驻记忆占用: {info['resident'].get('usage', '-')}",
            f"索引: {info['index']['path']}（{info['index']['entries']} 条，注入 "
            f"{info['index'].get('rendered_chars', 0)}/{info['index']['limit']} 字符，"
            f"占用 {info['index'].get('usage', '-')}）",
        ]
        hidden = info["index"].get("unindexed") or []
        if hidden:
            lines.append(
                f"已移出索引（正文保留，可检索）: {'、'.join(hidden)}"
            )
        return ToolResult(content="\n".join(lines), details=info)

    api.register_tool(
        Tool(
            name="memory_remember",
            description=(
                "把用户明确要求记住、或已确认的稳定事实/流程写入长期记忆"
                "（memory 常驻、wiki 知识页、skill 可复用流程）。"
                "同一主题用 key 去重；覆盖旧条目会先征得用户确认（unrestricted 档位除外）。"
            ),
            params=RememberIn,
            handler=remember,
            capabilities=frozenset({"ui"}),
        )
    )
    api.register_tool(
        Tool(
            name="memory_search",
            description="检索已沉淀的长期记忆与 wiki 页，返回命中路径与片段",
            params=SearchIn,
            handler=search,
            capabilities=frozenset({"ui"}),
            safe_readonly=True,
        )
    )
    api.register_tool(
        Tool(
            name="memory_read",
            description="读取一页长期记忆的完整正文（wiki 页或常驻记忆）；memory_search 只返回片段",
            params=ReadIn,
            handler=read,
            capabilities=frozenset({"ui"}),
            safe_readonly=True,
        )
    )
    api.register_tool(
        Tool(
            name="memory_forget",
            description=(
                "删除常驻记忆条目，或删除整个 wiki 页"
                "（删除页面需要用户确认；unrestricted 档位除外）。"
                "传 topic 时只删除精确同名的 wiki 页/技能与索引项，不会删除其他页面里提到该词的行；"
                "传 text 时才会全局清理包含该片段的内容。"
                "只清理可写的记忆、索引与技能；只读 session 归档会保留历史原文，"
                "归档命中属于正常提示，不是删除失败，无需重试。"
            ),
            params=ForgetIn,
            handler=forget,
            capabilities=frozenset({"ui"}),
        )
    )
    api.register_tool(
        Tool(
            name="memory_status",
            description="查看长期记忆规模与路径，判断是否需要整理",
            params=EmptyIn,
            handler=status,
            capabilities=frozenset({"ui"}),
            safe_readonly=True,
        )
    )


__all__ = ["setup"]
