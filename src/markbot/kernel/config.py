"""配置加载与磁盘布局。配置语法错误必须直接失败。"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any


def markbot_home() -> Path:
    override = os.environ.get("MARKBOT_HOME")
    return Path(override).expanduser() if override else Path.home() / ".markbot"


@dataclass
class RoutingConfig:
    """模型分级路由（[agent.routing]，kernel.routing）：按任务复杂度选已配置的角色模型。

    路由只在 [agent.roles] 已配置的角色名里选（fast / coder），不构造新的
    endpoint / 密钥，角色的密钥继承规则仍由 providers.build_role_providers 决定。
    没有配置对应角色时回退主模型，行为与未启用路由一致（复杂任务只提高推理档位）。
    项目 .markbot/settings.toml 不能改本节（见 _PROJECT_ALLOWED）：阈值与角色名
    能把请求降级到便宜模型或关掉路由，属于用户侧的成本/质量决定。
    """

    enabled: bool = True
    # 复杂度评分（0-100，kernel.routing.assess_complexity）阈值：
    # 简单问答且评分 <= simple_max_score 才走 fast；评分 >= complex_min_score 走高档。
    simple_max_score: int = 20
    complex_min_score: int = 60
    # prompt 达到该字符数按长任务计（额外加分并归类 long_task）；0 = 不按长度归类
    long_prompt_chars: int = 4000
    # 简单问答 / 编码审查分别选哪个已配置角色；写空字符串表示该档不路由、始终用主模型
    fast_role: str = "fast"
    coder_role: str = "coder"
    # 各档的推理强度覆盖（None 语义由 routing 决定：不覆盖用户已配置的值）。
    # reasoning_effort 给 OpenAI 兼容网关，thinking 给 Anthropic；接线时按 provider
    # 实际支持的属性二选一应用，另一个忽略。
    simple_reasoning_effort: str = "low"
    simple_thinking: str = "off"
    complex_reasoning_effort: str = "high"
    complex_thinking: str = "adaptive"
    # ---- v2 路由质量阈值 ----
    # 历史（不含本轮 prompt）达到该字符数时，短追问不再降档到 fast：
    # fast 角色要重读整段长历史，省下的单价抵不过质量/窗口风险，至少用主模型。0 = 关闭
    long_history_chars: int = 20_000
    # 轻任务（总结/改写/起草/翻译）降档到 fast 的 prompt 上限；超过仍降推理档位，
    # 但改用主模型（输入太长时 fast 的窗口/质量不可靠）。0 = 轻任务不走 fast
    light_task_max_chars: int = 12_000
    # 轻任务的推理档位（与 simple_* 分开调；留空 = 不覆盖）
    light_reasoning_effort: str = "low"
    light_thinking: str = "off"
    # 历史有效失败（不含取消/预算类，见 routing.count_history_failures）达到该次数升到高档
    failure_high_threshold: int = 2
    # 估算角色 context_window 是否装得下历史+本轮时用的字符/token 比（与压缩预算同口径）
    chars_per_token: float = 3.0


@dataclass
class AgentConfig:
    provider: str = ""
    model: str = "claude-sonnet-4-5"
    base_url: str = ""
    api_key: str = ""
    # 单次回复的输出上限（发给 provider 的 max_tokens）
    max_tokens: int = 4096
    # 采样温度（0-2）：None = 不发送，用服务端默认值
    temperature: float | None = None
    # 模型的上下文窗口（token）。用于估算何时触发压缩，与输出上限 max_tokens 是两回事。
    # 0 = 沿用 max_tokens 的旧行为（旧配置里两者混用，保持兼容）。
    context_window: int = 0
    max_steps: int = 30
    # 单回合工具调用总数上限（防跑飞）；超限时只执行预算内的调用，其余跳过并收尾
    max_tool_calls: int = 200
    tool_timeout_s: float = 60.0
    request_timeout_s: float = 120.0
    max_retries: int = 2
    retry_backoff_s: float = 2.0
    parallel_tools: bool = True
    # serve/gateway 中同时执行的回合上限；同一会话始终串行
    max_concurrent_turns: int = 4
    # 上下文压缩触发点：用量达到 context_window 的该比例时压缩（0.8 = 80%）。
    # 初版字符数与 token 预算（context_budget_chars / context_budget_tokens）已移除。
    context_budget_ratio: float = 0.8
    # 单回合墙钟上限（秒）：到 70% 提醒模型收尾，到时强制结束并返回当前结果；0 = 不限
    max_turn_seconds: float = 7200.0
    # 同一工具连续调用多少步后提醒模型停止无谓试探（只提醒一次，不强制中断）
    explore_streak_limit: int = 8
    tool_result_max_chars: int = 6_000
    # 备用模型（ADR 0010）：[[agent.fallbacks]] provider/model/base_url/api_key("env:NAME")
    # 或 api_key_secret（[secrets] 里的名字）。主模型失败时按顺序切换。
    fallbacks: list[dict[str, Any]] = field(default_factory=list)
    circuit_failures: int = 3        # 连续失败多少次熔断该模型
    circuit_cooldown_s: float = 300  # 熔断时长
    # 按用途路由模型（ADR 0011）：[agent.roles.fast] 用于上下文压缩与记忆整理。
    # 只写 model 时沿用主模型的 provider/base_url/api_key（同一网关的另一个模型）。
    roles: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 模型分级路由（[agent.routing]）：简单问答走 fast、编码/审查走 coder、
    # 长/复杂任务用主模型 + 高推理档位；见 RoutingConfig 与 kernel.routing
    routing: RoutingConfig = field(default_factory=RoutingConfig)
    # 每日 token 上限（输入+输出，所有回合合计）；超过后拒绝新回合直到次日。0 表示不限
    daily_token_budget: int = 0
    # 单回合 token / 成本预算与每日成本预算（成本按 [stats] 单价估算，见
    # providers.estimate_turn_cost）；0 表示不限。硬停由 loop 执行，本层只声明配置
    turn_token_budget: int = 0
    turn_cost_budget: float = 0.0
    daily_cost_budget: float = 0.0
    # 额外的内容审核拒绝特征（追加到内置列表，按子串匹配，不区分大小写）
    moderation_markers: list[str] = field(default_factory=list)
    # 审核拒绝且无法定位触发内容时，自动换一个带摘要的新会话，避免该会话永久不可用
    moderation_new_session: bool = True
    # Anthropic 提示缓存：auto = 官方接口（api.anthropic.com）时开启；true / false 强制
    prompt_cache: str = "auto"
    # 多模态（ADR 0015）：模型能否直接看图。auto = 按 provider / 模型名判断；true / false 强制。
    # 不能看图时图片换成文字占位，可配置 [agent.roles.vision] 让 view_image 交给视觉模型描述
    vision: str = "auto"
    vision_max_images: int = 3   # 每次请求最多附带的图片数（最近的优先）
    # ---- 模型能力档案（kernel.model_profile；适配原生 agent 模型，见 ADR 0018）----
    # 提示词风格：auto = 离线 Provider 用 guided，真实模型用 minimal；guided 保留教学式工作规则
    prompt_style: str = "auto"
    # Anthropic thinking：off | enabled | adaptive（enabled 时预算见下）
    thinking: str = "off"
    thinking_budget_tokens: int = 0     # 0 = 自动（max_tokens 的一半左右，至少 1024）
    # OpenAI 兼容网关的 reasoning_effort；留空不发送
    reasoning_effort: str = ""
    # 是否允许 Provider 侧并行工具调用；false 时显式关闭（Anthropic 用 tool_choice）
    parallel_tool_calls: bool = True
    # 请求副本里对重复读取/重复工具结果做占位替换。会改写历史前缀、破坏 prompt cache，默认关闭
    history_dedupe: bool = False
    # 是否向模型暴露 echo 等测试/诊断工具；None = 离线 Provider 暴露、真实模型隐藏
    expose_debug_tools: bool | None = None


@dataclass
class PermissionConfig:
    profile: str = "standard"  # strict | standard | trusted | unrestricted
    confirm_on_write: bool = True
    confirm_on_exec: bool = True
    # trusted 档位下哪些命令免确认：listed = 只有 allow_exec / allow_commands / 运行时授权
    # 命中的命令免确认（默认，更安全）；all = 全部免确认（旧行为）。
    # 无论取值如何，内联解释器（python -c、sh -c、eval…）与含命令替换的命令始终需要确认。
    # 完全免确认请用 profile = "unrestricted"（连这些也不问）。
    trusted_exec: str = "listed"
    # OS 级隔离：off = 只靠路径约定与命令扫描；macos = 用 sandbox-exec 在内核层面禁止
    # 命令读写受保护目录（MarkBot home、学习层、配置），仅 macOS 可用。
    os_sandbox: str = "off"
    # 免确认放行的程序名（如 curl、git）；也支持按整条命令前缀放行（结尾写 *）
    allow_exec: list[str] = field(default_factory=list)
    allow_commands: list[str] = field(default_factory=list)
    # 允许以环境变量注入命令的密钥 -> 允许使用它的程序名；["*"] 表示不限程序。
    # 密钥值放在 [secrets]，这里只登记名称与用途，模型永远拿不到值。
    secret_env: dict[str, list[str]] = field(default_factory=dict)
    # 工作区之外额外开放给工具的目录。MarkBot home 整体受保护，默认只开放
    # <home>/workspace（读写）与 <home>/media（只读）；这里可以追加。
    extra_writable_dirs: list[str] = field(default_factory=list)
    extra_readable_dirs: list[str] = field(default_factory=list)
    # 额外受保护目录（如旧版数据目录 ~/.markbot_old），与 MarkBot home 同等对待
    extra_protected_dirs: list[str] = field(default_factory=list)


@dataclass
class PackagesConfig:
    allow_project_packages: bool = False
    # 仓库内置包（scope=repo）的内容已被 git 跟踪且没有未提交改动时自动信任（开发模式）。
    # 默认关闭（行为变化）：git 提交状态不等于用户批准，克隆下来的仓库不能靠
    # 「已提交」自动获得代码执行信任；确需开发模式时在用户配置里显式打开。
    trust_repo_from_git: bool = False


@dataclass
class ShellConfig:
    # run_command 使用的 shell：auto | bash | sh | pwsh | powershell | cmd | <可执行文件路径>
    # auto：Linux/macOS 用 bash（没有则 /bin/sh），Windows 用 pwsh（没有则 powershell，再 cmd）
    program: str = "auto"
    # 额外透传给子进程的环境变量名（白名单之外）。代理变量已在白名单内。
    passthrough_env: list[str] = field(default_factory=list)


@dataclass
class SubagentConfig:
    max_steps: int = 20          # 子代理默认步数上限
    max_parallel: int = 3        # 一次回复里最多同时运行的子代理数
    result_max_chars: int = 8000  # 返回给主会话的结果上限


@dataclass
class DevConfig:
    # 本回合改了代码但没有运行测试/检查时，在给出最终答复前提醒模型验证一次（ADR 0012）。
    # 旧开关：verify_reminder=false 且未显式设置 verify_mode 时等价 verify_mode="off"。
    verify_reminder: bool = True
    # 验证闭环模式：off = 不验证；remind = 声称完成时提醒一次；
    # enforce = 代码改动声称完成前必须验证（最多 verify_max_attempts 次）。
    # 默认 enforce（仅代码改动；文档/配置至多提醒回读）。只能由用户配置设置，
    # 项目 .markbot/settings.toml 不能改（见 _PROJECT_ALLOWED）。
    verify_mode: str = "enforce"
    verify_max_attempts: int = 2
    # run_tests 默认命令（留空自动识别）与 run_checks 命令列表（留空自动识别）
    test_command: str = ""
    checks: list[str] = field(default_factory=list)


@dataclass
class EfficiencyConfig:
    """[efficiency] 停滞检测 / 只读缓存 / 结果去重（kernel.efficiency）。

    默认值与 kernel.efficiency 的 DEFAULT_* 常量一致（测试守漂移）。
    阈值 0 = 关闭对应检测；本段只能由用户配置设置，项目配置不可改。
    """

    enabled: bool = True
    # 同工具同参数同结果重复：提示 / 停止阈值
    stagnation_repeat_warn: int = 3
    stagnation_repeat_stop: int = 5
    # 连续失败：提示 / 停止阈值
    stagnation_failure_warn: int = 4
    stagnation_failure_stop: int = 8
    # 无进展步数：提示 / 停止阈值
    stagnation_no_progress_warn: int = 6
    stagnation_no_progress_stop: int = 12
    # safe_readonly 工具结果缓存（写操作后失效）
    cache_enabled: bool = True
    cache_ttl_s: float = 30.0
    cache_max_entries: int = 128
    cache_max_chars: int = 2_000_000
    cache_max_entry_chars: int = 200_000
    # 相同工具结果去重（保留第一份，后续引用标记）
    dedupe_enabled: bool = True
    # 按路由类别下发工具子集（simple_qa 降档）；关掉则每轮下发全集。
    # 本节不在项目 settings 白名单内，项目文件不能改（见 _PROJECT_ALLOWED）
    tool_subsets_enabled: bool = True
    dedupe_min_chars: int = 500
    dedupe_max_seen: int = 256


def _validate_dev_efficiency(cfg: Config, merged: dict[str, Any]) -> None:
    """[dev] verify_mode / [efficiency] 阈值校验；旧 verify_reminder 兼容映射。"""
    dev_section = merged.get("dev") if isinstance(merged.get("dev"), dict) else {}
    if "verify_mode" not in dev_section and not cfg.dev.verify_reminder:
        cfg.dev.verify_mode = "off"
    cfg.dev.verify_mode = str(cfg.dev.verify_mode).strip().lower()
    if cfg.dev.verify_mode not in ("off", "remind", "enforce"):
        raise ValueError(
            f"配置项 [dev].verify_mode 必须是 off|remind|enforce，收到 {cfg.dev.verify_mode!r}"
        )
    if cfg.dev.verify_max_attempts < 0:
        raise ValueError("配置项 [dev].verify_max_attempts 不能为负")
    eff = cfg.efficiency
    for warn_name, stop_name in (
        ("stagnation_repeat_warn", "stagnation_repeat_stop"),
        ("stagnation_failure_warn", "stagnation_failure_stop"),
        ("stagnation_no_progress_warn", "stagnation_no_progress_stop"),
    ):
        warn, stop = getattr(eff, warn_name), getattr(eff, stop_name)
        if warn < 0 or stop < 0 or (warn and stop and warn >= stop):
            raise ValueError(
                f"配置项 [efficiency].{warn_name}/{stop_name} 必须满足 "
                f"0 <= 提示 < 停止（0 表示关闭），收到 {warn}/{stop}"
            )
    for name in ("cache_ttl_s", "cache_max_entries", "cache_max_chars",
                 "cache_max_entry_chars", "dedupe_min_chars", "dedupe_max_seen"):
        if getattr(eff, name) < 0:
            raise ValueError(f"配置项 [efficiency].{name} 不能为负")


@dataclass
class SecurityConfig:
    # config.toml 含明文密钥时是否仍允许启动。默认 false：拒绝启动并提示迁移（ADR 0009）。
    # 临时放行也可以用命令行 --allow-plaintext-secrets 或环境变量
    # MARKBOT_ALLOW_PLAINTEXT_SECRETS=1。
    allow_plaintext_secrets: bool = False


@dataclass
class WebToolConfig:
    # fetch_url 默认禁止访问私网/回环/链路本地地址（SSRF）。确需访问的内网服务写在这里：
    # "192.168.71.90:11235"（主机+端口）或 "nas.local"（主机任意端口）。
    allow_private: list[str] = field(default_factory=list)
    # 代理，例如 "http://192.168.71.90:7891"；留空时读取进程环境变量 HTTPS_PROXY 等
    proxy: str = ""
    user_agent: str = ""


@dataclass
class UIConfig:
    show_progress: bool = True


@dataclass
class LoggingConfig:
    enabled: bool = True
    runtime: bool = True
    interaction: bool = True
    # 按日文件的保留天数（logs/runtime、gateway）；交互日志含完整模型报文，单独更短
    retention_days: int = 30
    interaction_retention_days: int = 7
    # logs/ + gateway/ 的总量上限，超出后从最旧的交互日志开始删；0 表示不限
    max_total_mb: float = 500


@dataclass
class OptimizerConfig:
    enabled: bool = True
    # k = 重复采样次数：基线与候选各评 k 轮（配对采样，候选须多数胜场、
    # 中位领先），k=1 不增加评测次数、抗噪声靠 margin_checks 地板。
    # margin = 相对基线的最小通过率提升（0-1），与 margin_checks 同时满足
    # 才晋升；margin=0 表示只看 margin_checks 地板与门禁
    k: int = 1
    margin: float = 0.0
    # 晋升须领先的 check 数地板（与 margin 同时满足）；副本保留上限（0 = 不限）
    margin_checks: int = 2
    retention_max_runs: int = 20
    retention_max_rejected: int = 20
    retention_max_pending: int = 20
    retention_days: int = 30
    retention_pending_days: int = 90
    max_rollouts_per_task: int = 4
    max_sessions_per_task: int = 3
    max_tasks_per_run: int = 5
    idle_minutes: int = 30
    min_eval_cases: int = 10       # 回归集少于此数不晋升
    llm_judge: bool = False        # 用当前模型给 llm_judge 检查打分
    # 晋升门禁额外评测集（ADR 0016）：["coding"]、["coding", "browser"]。每个都只许变好；
    # 会调用真实模型，候选与当前 harness 各跑一遍，按 gate_max_cases 限制用例数控制成本
    gate_suites: list[str] = field(default_factory=list)
    gate_max_cases: int = 5        # 每个评测集最多跑几个用例；0 不限
    gate_tolerance: float = 0.0    # 允许的通过率下降（0 = 严格不许掉分）


@dataclass
class CronConfig:
    enabled: bool = True
    # auto: 有渠道回调就发回聊天，否则仅归档；none: 仅归档；channel: 必须发回聊天
    default_delivery: str = "auto"
    timezone: str = ""
    # 可靠性（ADR 0010）
    max_concurrent: int = 2            # 同时执行的定时任务数（仍受 [agent] max_concurrent_turns 约束）
    job_timeout_s: float = 1800        # 单次执行超时，超时取消；0 表示不限
    max_retries: int = 1               # 失败后重试次数（退避 retry_backoff_s 秒）
    retry_backoff_s: float = 300
    misfire_policy: str = "run_once"   # 停机期间错过的触发：run_once（宽限期内补跑一次）| skip
    misfire_grace_s: float = 21600     # 补跑宽限期（秒），默认 6 小时
    alert_after_failures: int = 2      # 连续失败多少次通知创建任务的聊天；0 关闭


@dataclass
class EmbeddingConfig:
    """[memory.embedding] 向量检索的 embedding 服务（默认关闭，纯关键词检索行为不变）。

    ``api_key`` 只接受 ``env:NAME`` 引用或写在 secrets.toml 的同名字段；明文写进
    config.toml 会被 plaintext_secret_fields 检出（键名 api_key）。endpoint 指向
    OpenAI 兼容的 /embeddings 服务。weight 是向量分在混合检索中的权重（与
    [memory.retrieval] 的 vector_weight 二选一，后者优先，见 MemoryConfig）。
    项目 settings 不能改本节（endpoint 会把记忆文本发往别处）。
    """

    enabled: bool = False
    endpoint: str = "https://api.openai.com/v1"
    model: str = "text-embedding-3-small"
    api_key: str = ""
    # [secrets] 里的密钥名（与 api_key 二选一，api_key 优先）
    api_key_secret: str = ""
    weight: float = 1.0
    timeout_s: float = 30.0
    batch_size: int = 32

    @property
    def base_url(self) -> str:
        return self.endpoint


@dataclass
class RetrievalWeightsConfig:
    """[memory.retrieval] 混合检索各信号权重（相对值，检索层归一化；0 = 关闭该信号）。"""

    keyword_weight: float = 1.0
    vector_weight: float = 1.0
    recency_weight: float = 0.2
    importance_weight: float = 0.2


@dataclass
class NotifyConfig:
    """[notify] 主动通知的免打扰与去重（只由用户配置决定，项目 settings 不可改）。

    quiet_hours_start/end 为本地时间 "HH:MM"，可跨午夜（如 23:00-08:00）；
    两者相等或 quiet_hours_enabled=false 表示不免打扰。dedupe_window_s 内
    相同通知（同 key）只发一次；0 = 不去重。urgent 通知是否穿透免打扰由
    urgent_bypasses_quiet_hours 控制。
    """

    enabled: bool = True
    quiet_hours_enabled: bool = False
    quiet_hours_start: str = "23:00"
    quiet_hours_end: str = "08:00"
    timezone: str = ""
    dedupe_window_s: float = 3600.0
    urgent_bypasses_quiet_hours: bool = True
    max_per_hour: int = 0  # 0 = 不限

    @property
    def quiet_start(self) -> str:
        return self.quiet_hours_start if self.quiet_hours_enabled else ""

    @quiet_start.setter
    def quiet_start(self, value: str) -> None:
        self.quiet_hours_start = str(value or "").strip()
        self.quiet_hours_enabled = bool(self.quiet_hours_start)

    @property
    def quiet_end(self) -> str:
        return self.quiet_hours_end if self.quiet_hours_enabled else ""

    @quiet_end.setter
    def quiet_end(self, value: str) -> None:
        self.quiet_hours_end = str(value or "").strip()


@dataclass
class StatsConfig:
    """[stats] 成本估算单价（每 1k token）。-1 = 未配置（不编造价格，成本为 None）。

    全局单价：input_per_1k / output_per_1k / cached_input_per_1k /
    cache_write_per_1k。按模型覆盖写 [stats.models."<model>"] 同名字段，
    未写的字段回退全局。currency 只是展示单位。
    项目 settings 不能改本节（单价影响预算硬停的估算）。
    """

    currency: str = ""
    input_per_1k: float = -1.0
    output_per_1k: float = -1.0
    cached_input_per_1k: float = -1.0
    cache_write_per_1k: float = -1.0
    models: dict[str, Any] = field(default_factory=dict)

    def price_for(self, model: str = "") -> dict[str, Any] | None:
        """某模型的生效单价 dict（只含已配置项）；完全未配置返回 None。"""
        merged: dict[str, Any] = {}
        for key in ("input_per_1k", "output_per_1k",
                    "cached_input_per_1k", "cache_write_per_1k"):
            value = getattr(self, key)
            if isinstance(value, (int, float)) and value >= 0:
                merged[key] = float(value)
        per_model = self.models.get(str(model or "")) if model else None
        if isinstance(per_model, dict):
            for key, value in per_model.items():
                if key in ("input_per_1k", "output_per_1k",
                           "cached_input_per_1k", "cache_write_per_1k") \
                        and isinstance(value, (int, float)) \
                        and not isinstance(value, bool) and value >= 0:
                    merged[key] = float(value)
                elif key == "currency" and isinstance(value, str) and value:
                    merged["currency"] = value
        if not merged:
            return None
        if self.currency and "currency" not in merged:
            merged["currency"] = self.currency
        return merged


@dataclass
class CommitmentsConfig:
    """[commitments] 承诺/待办跟进开关（提取、到期提醒、逾期提醒）。项目 settings 不可改。"""

    enabled: bool = True
    extract_enabled: bool = True
    reminder_enabled: bool = True
    overdue_reminder_enabled: bool = True
    reminder_lead_minutes: int = 60
    max_reminders_per_item: int = 3  # 0 = 不限
    dedupe_window_s: float = 3600.0


@dataclass
class CompactionConfig:
    """[compaction] 上下文压缩预算（kernel.compaction）。

    fixed_overhead_chars 是系统提示+工具定义等每轮固定开销的字符数；
    0 = 未声明，由接线层按实际 payload 测量（compaction.fixed_overhead_chars），
    测不到时用 compaction.DEFAULT_FIXED_OVERHEAD_CHARS。预算下限为固定开销的
    min_budget_multiplier 倍，trigger 先扣固定开销再按比例算历史额度，
    避免未配 context_window 时固定开销本身就超过 trigger 而恒压缩。
    项目 settings 不能改本节。
    """

    fixed_overhead_chars: int = 0
    min_budget_multiplier: float = 2.0
    summary_input_max_chars: int = 60_000
    summary_output_max_chars: int = 8_000
    summary_tool_result_max_chars: int = 2_000


@dataclass
class MemoryConfig:
    enabled: bool = True
    auto_consolidate: bool = True
    # Dream 整理周期（分钟）；0 表示关闭
    idle_minutes: int = 120
    # 长驻会话空闲多久后把快照写入 sessions/（分钟）；0 表示关闭
    idle_archive_minutes: int = 15
    max_sessions_per_run: int = 20
    resident_max_chars: int = 6_000
    index_max_chars: int = 2_000
    search_max_chars: int = 4_096
    notice_compaction: bool = False
    show_stale: bool = True
    # 分节预算（[memory.budget]）：skill_index_max_chars 由 ContextBuilder 使用；
    # 保留为 dict 以兼容把若干预算项写在同一张表里的配置写法。
    budget: dict[str, Any] = field(default_factory=dict)
    # 时效天数（[memory.lifespan] durable_days / ephemeral_days），保留配置形状
    lifespan: dict[str, Any] = field(default_factory=dict)
    # [memory.embedding] / [memory.retrieval]（见对应 dataclass）；
    # 项目 settings 的 memory 白名单不含这两节，endpoint/权重只能由用户配置
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    retrieval: RetrievalWeightsConfig = field(default_factory=RetrievalWeightsConfig)

    # 扁平别名：检索层可直接读 cfg.memory.embedding_enabled 等，不必钻嵌套表
    @property
    def embedding_enabled(self) -> bool:
        return self.embedding.enabled

    @property
    def embedding_endpoint(self) -> str:
        return self.embedding.endpoint

    @property
    def embedding_model(self) -> str:
        return self.embedding.model

    @property
    def embedding_api_key(self) -> str:
        return self.embedding.api_key

    @property
    def embedding_timeout_s(self) -> float:
        return self.embedding.timeout_s

    @property
    def embedding_weight(self) -> float:
        # [memory.retrieval].vector_weight 显式改过时以它为准，否则用 embedding.weight
        if self.retrieval.vector_weight != RetrievalWeightsConfig().vector_weight:
            return self.retrieval.vector_weight
        return self.embedding.weight


@dataclass
class SessionsConfig:
    # 是否继续写派生文件 trajectory.jsonl / compacted.jsonl。默认关闭：两者都能从
    # events.jsonl 完整重建（ADR 0007）。只有外部脚本还在直接读这两个文件时才打开。
    legacy_views: bool = False


@dataclass
class Config:
    agent: AgentConfig = field(default_factory=AgentConfig)
    permissions: PermissionConfig = field(default_factory=PermissionConfig)
    packages: PackagesConfig = field(default_factory=PackagesConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    optimizer: OptimizerConfig = field(default_factory=OptimizerConfig)
    cron: CronConfig = field(default_factory=CronConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    sessions: SessionsConfig = field(default_factory=SessionsConfig)
    shell: ShellConfig = field(default_factory=ShellConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    stats: StatsConfig = field(default_factory=StatsConfig)
    commitments: CommitmentsConfig = field(default_factory=CommitmentsConfig)
    compaction: CompactionConfig = field(default_factory=CompactionConfig)
    dev: DevConfig = field(default_factory=DevConfig)
    efficiency: EfficiencyConfig = field(default_factory=EfficiencyConfig)
    subagents: SubagentConfig = field(default_factory=SubagentConfig)
    # 已登记的项目（名称 -> 路径）：[projects] 小节与 <home>/projects.json 合并（ADR 0013）
    projects: dict[str, str] = field(default_factory=dict)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    web: WebToolConfig = field(default_factory=WebToolConfig)
    secrets: dict[str, str] = field(default_factory=dict)
    home: Path = field(default_factory=markbot_home)
    project_root: Path = field(default_factory=Path.cwd)
    loaded: list[str] = field(default_factory=list)
    # 合并后的原始配置树；供内置扩展读取自身小节（如 [tools.mcp_servers]）
    raw: dict[str, Any] = field(default_factory=dict)
    # 加载期发现的非致命问题（明文密钥、文件权限过宽等），由 Kernel 写入运行日志
    warnings: list[str] = field(default_factory=list)
    # config.toml 里以明文写着的密钥字段名（不含值），供启动时按 [security] 策略拦截
    plaintext_secrets: list[str] = field(default_factory=list)
    plaintext_secrets_path: str = ""


# 密钥文件：与 config.toml 同目录，结构相同（[agent].api_key、[secrets]、
# [channels.feishu].app_secret …），加载时叠加在 config.toml 之上。权限必须是 0600。
SECRETS_FILE = "secrets.toml"
# 取值写成 ``env:NAME`` 时从进程环境变量读取，配置文件里不出现密钥原值
_ENV_PREFIX = "env:"


def resolve_secret_ref(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.startswith(_ENV_PREFIX):
        return os.environ.get(text[len(_ENV_PREFIX):].strip(), "")
    return text


def secrets_path(home: Path) -> Path:
    return Path(home) / SECRETS_FILE


def read_secrets_file(home: Path) -> dict[str, Any]:
    """读取 ``<home>/secrets.toml``；不存在返回空字典，语法错误向上抛出。"""
    path = secrets_path(home)
    if not path.exists():
        return {}
    return _read_toml(path)


def _loose_permissions(path: Path) -> bool:
    if os.name != "posix":
        return False
    try:
        return bool(path.stat().st_mode & 0o077)
    except OSError:
        return False


# 键名像密钥的判定：按 _ / - 分段，避免 tokenizer / max_tokens 这类误报；
# *_env / *_name / *_ref 存的是引用名而不是值，不算。
_SECRET_KEY_SEGMENTS = frozenset({"secret", "token", "password", "passwd", "apikey", "cookie"})
_ENV_REF_FULL = re.compile(r"^env:[A-Za-z_][A-Za-z0-9_]*$")
_VAR_REF = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")


def is_secret_key(key: Any) -> bool:
    name = str(key).strip().lower()
    # api_key_secret 存的是 [secrets] 里的名字引用，不是值
    if name.endswith(("_env", "_name", "_ref")) or name == "api_key_secret":
        return False
    if name in {"authorization", "api_key", "api-key", "x-api-key"} or name.endswith(
        ("_api_key", "-api-key")
    ):
        return True
    return bool(_SECRET_KEY_SEGMENTS & set(re.split(r"[_-]", name)))


def is_plain_secret(value: Any) -> bool:
    """明文密钥判定：纯 ``env:NAME`` / ``${VAR}`` 引用（可带 Bearer 前缀）不算。

    ``${}`` 拼接不能绕过：去掉引用与 Bearer/Basic 前缀后仍剩一截字面量
    （如 ``sk-123456${REST}``）时按明文处理。
    """
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    if _ENV_REF_FULL.match(text):
        return False
    residual = _VAR_REF.sub("", text)
    residual = re.sub(r"^(?:Bearer|Basic)\s+", "", residual, flags=re.IGNORECASE)
    if residual == text:
        return True  # 没有任何引用，整串都是字面量
    # 有引用时只看残留字面量：短前缀（如 sk-）不算，成截的拼接才算
    return len(re.sub(r"[^A-Za-z0-9]", "", residual)) >= 6


def plaintext_secret_fields(data: dict[str, Any]) -> list[str]:
    """列出配置树里以明文写着的密钥字段（纯引用与空值不算）。

    覆盖 agent/fallbacks/roles、[secrets]、channels、transcription，以及任意
    嵌套位置键名像密钥的字段（含 MCP ``headers.Authorization``）。
    """
    found: list[str] = []

    def add(path: str) -> None:
        if path not in found:
            found.append(path)

    if not isinstance(data, dict):
        return found
    agent = data.get("agent") if isinstance(data.get("agent"), dict) else {}
    if is_plain_secret(agent.get("api_key")):
        add("agent.api_key")
    fallbacks = agent.get("fallbacks")
    for index, item in enumerate(fallbacks if isinstance(fallbacks, list) else []):
        if isinstance(item, dict) and is_plain_secret(item.get("api_key")):
            add(f"agent.fallbacks[{index}].api_key")
    roles = agent.get("roles")
    for role, item in (roles if isinstance(roles, dict) else {}).items():
        if isinstance(item, dict) and is_plain_secret(item.get("api_key")):
            add(f"agent.roles.{role}.api_key")
    secrets = data.get("secrets")
    for key, value in (secrets if isinstance(secrets, dict) else {}).items():
        if is_plain_secret(value):
            add(f"secrets.{key}")

    def walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                path = f"{prefix}.{key}" if prefix else str(key)
                if path == "permissions.secret_env":
                    continue  # 这里登记的是密钥名 -> 程序名单，不是密钥值
                if isinstance(value, str) and is_secret_key(key) and is_plain_secret(value):
                    add(path)
                else:
                    walk(value, path)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{prefix}[{index}]")

    walk(data, "")
    return found


def _read_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _type_name(value: Any) -> str:
    return {bool: "布尔", int: "整数", float: "数字", str: "字符串",
            list: "列表", dict: "表"}.get(type(value), type(value).__name__)


def _check_type(name: str, key: str, current: Any, value: Any) -> None:
    """按字段默认值推断期望类型；写错类型直接报错并指出字段，不静默当真值用。"""
    # secret_env 兼容 [NAME, ...] 简写（见 permissions._normalize_secret_env）
    if key == "secret_env" and isinstance(value, (dict, list)):
        return
    if key == "temperature":  # 如 agent.temperature: float | None
        if value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)):
            return
        raise ValueError(
            f"配置项 [{name}].{key} 类型错误：期望数字，收到{_type_name(value)} {value!r}"
        )
    if current is None:  # 如 expose_debug_tools: bool | None
        ok, want = value is None or isinstance(value, bool), "布尔"
    elif isinstance(current, bool):
        ok, want = isinstance(value, bool), "布尔"
    elif isinstance(current, int):
        ok, want = isinstance(value, int) and not isinstance(value, bool), "整数"
    elif isinstance(current, float):
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        want = "数字"
    elif isinstance(current, str):
        ok, want = isinstance(value, str), "字符串"
    elif isinstance(current, list):
        ok, want = isinstance(value, list), "列表"
        if ok and key != "fallbacks" and not all(isinstance(v, str) for v in value):
            ok, want = False, "字符串列表"
    elif isinstance(current, dict):
        ok, want = isinstance(value, dict), "表"
    else:
        return
    if not ok:
        raise ValueError(
            f"配置项 [{name}].{key} 类型错误：期望{want}，收到{_type_name(value)} {value!r}"
        )


def _apply(
    section: Any,
    target: Any,
    *,
    name: str = "",
    warnings: list[str] | None = None,
) -> None:
    if section is None:
        return
    if not isinstance(section, dict):
        raise ValueError(
            f"配置项 [{name}] 类型错误：期望表，收到{_type_name(section)} {section!r}"
        )
    for key, value in section.items():
        if hasattr(target, key):
            _check_type(name, key, getattr(target, key), value)
            setattr(target, key, value)
        elif warnings is not None:
            warnings.append(f"未知配置项 [{name}].{key} 已忽略（请检查拼写或版本）")


# 项目 .markbot/settings.toml 白名单：项目文件随仓库分发，不能改信任边界。
# permissions.*/security.*/shell.*/packages.*/secrets/channels/tools（含 MCP 命令与
# headers）/projects/transcription，以及 agent.base_url/api_key/provider/fallbacks/roles
# （会把用户密钥发往别处）只能写在用户配置里；项目只能改模型名等非安全字段。
# agent.routing 同样不在白名单内：项目文件不能关掉路由、改阈值把复杂任务降级到
# fast 模型，或改角色名把请求引到用户为别的用途配置的模型上。
_PROJECT_ALLOWED: dict[str, frozenset[str]] = {
    "agent": frozenset({
        "model", "max_tokens", "context_window", "max_steps", "tool_timeout_s",
        "request_timeout_s", "max_retries", "retry_backoff_s", "parallel_tools",
        "context_budget_ratio", "max_turn_seconds", "explore_streak_limit",
        "max_tool_calls",
        "tool_result_max_chars", "circuit_failures", "circuit_cooldown_s",
        "prompt_cache", "vision", "vision_max_images", "prompt_style", "thinking",
        "thinking_budget_tokens", "reasoning_effort", "parallel_tool_calls",
        "history_dedupe",
    }),
    "ui": frozenset({"show_progress"}),
    "dev": frozenset({"verify_reminder"}),
    "subagents": frozenset({"max_steps", "max_parallel", "result_max_chars"}),
    "memory": frozenset({
        "resident_max_chars", "index_max_chars", "search_max_chars",
        "notice_compaction", "show_stale", "budget", "lifespan",
    }),
    "sessions": frozenset({"legacy_views"}),
    "cron": frozenset({"timezone"}),
}


def filter_project_settings(
    data: dict[str, Any], *, source: str = "项目配置"
) -> tuple[dict[str, Any], list[str]]:
    """按白名单过滤项目 settings；被忽略的字段逐个进 warnings。"""
    kept: dict[str, Any] = {}
    warnings: list[str] = []
    for section, value in (data or {}).items():
        allowed = _PROJECT_ALLOWED.get(str(section))
        if allowed is None or not isinstance(value, dict):
            if isinstance(value, dict) and value:
                # 枚举到叶子字段（如 channels.feishu.app_secret），便于定位
                def leaves(node: Any, prefix: str) -> None:
                    if isinstance(node, dict) and node:
                        for key, item in node.items():
                            leaves(item, f"{prefix}.{key}")
                    else:
                        warnings.append(f"{source} 的 {prefix} 只能由用户配置，已忽略")

                leaves(value, str(section))
            else:
                warnings.append(f"{source} 的 {section} 只能由用户配置，已忽略")
            continue
        section_kept: dict[str, Any] = {}
        for key, item in value.items():
            if key in allowed:
                section_kept[key] = item
            else:
                warnings.append(f"{source} 的 {section}.{key} 只能由用户配置，已忽略")
        if section_kept:
            kept[str(section)] = section_kept
    return kept, warnings


_ROUTING_EFFORTS = frozenset({"", "minimal", "low", "medium", "high", "xhigh"})
_ROUTING_THINKING = frozenset({"", "off", "enabled", "adaptive"})


def _validate_routing(routing: RoutingConfig) -> None:
    """[agent.routing] 取值校验：写错直接报错，不静默降级（与 model_profile 一致）。"""
    for key in ("simple_max_score", "complex_min_score"):
        value = getattr(routing, key)
        if not 0 <= value <= 100:
            raise ValueError(f"配置项 [agent.routing].{key} 必须在 0-100 之间，收到 {value!r}")
    if routing.simple_max_score >= routing.complex_min_score:
        raise ValueError(
            "配置项 [agent.routing].simple_max_score 必须小于 complex_min_score，"
            f"收到 {routing.simple_max_score} >= {routing.complex_min_score}"
        )
    if routing.long_prompt_chars < 0:
        raise ValueError(
            f"配置项 [agent.routing].long_prompt_chars 不能为负数，收到 {routing.long_prompt_chars!r}"
        )
    for key in ("long_history_chars", "light_task_max_chars"):
        if getattr(routing, key) < 0:
            raise ValueError(
                f"配置项 [agent.routing].{key} 不能为负数，收到 {getattr(routing, key)!r}"
            )
    if routing.failure_high_threshold < 1:
        raise ValueError(
            "配置项 [agent.routing].failure_high_threshold 必须 >= 1，"
            f"收到 {routing.failure_high_threshold!r}"
        )
    if not 0.5 <= routing.chars_per_token <= 10:
        raise ValueError(
            "配置项 [agent.routing].chars_per_token 必须在 0.5-10 之间，"
            f"收到 {routing.chars_per_token!r}"
        )
    for key in ("simple_reasoning_effort", "complex_reasoning_effort",
                "light_reasoning_effort"):
        value = str(getattr(routing, key) or "").strip().lower()
        if value not in _ROUTING_EFFORTS:
            raise ValueError(
                f"配置项 [agent.routing].{key} 非法：{value!r}"
                "（可选 minimal | low | medium | high | xhigh，留空表示不覆盖）"
            )
        setattr(routing, key, value)
    for key in ("simple_thinking", "complex_thinking", "light_thinking"):
        value = str(getattr(routing, key) or "").strip().lower()
        if value not in _ROUTING_THINKING:
            raise ValueError(
                f"配置项 [agent.routing].{key} 非法：{value!r}"
                "（可选 off | enabled | adaptive，留空表示不覆盖）"
            )
        setattr(routing, key, value)
    for key in ("fast_role", "coder_role"):
        setattr(routing, key, str(getattr(routing, key) or "").strip())


_CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_PRICE_KEYS = ("input_per_1k", "output_per_1k",
               "cached_input_per_1k", "cache_write_per_1k")


def _validate_v2_sections(cfg: Config) -> None:
    """v2 新增配置段的取值校验：类型已由 _apply 按默认值核对，这里查范围/形状。"""
    emb = cfg.memory.embedding
    if emb.weight < 0 or emb.timeout_s <= 0 or emb.batch_size < 1:
        raise ValueError(
            "配置项 [memory.embedding] 要求 weight >= 0、timeout_s > 0、batch_size >= 1，"
            f"收到 weight={emb.weight!r} timeout_s={emb.timeout_s!r} "
            f"batch_size={emb.batch_size!r}"
        )
    if emb.enabled:
        if not emb.endpoint.startswith(("http://", "https://")):
            raise ValueError(
                f"配置项 [memory.embedding].endpoint 必须是 http(s) URL，收到 {emb.endpoint!r}"
            )
        if not emb.model.strip():
            raise ValueError("配置项 [memory.embedding].model 不能为空（embedding 已启用）")
    weights = cfg.memory.retrieval
    for key in ("keyword_weight", "vector_weight", "recency_weight", "importance_weight"):
        if getattr(weights, key) < 0:
            raise ValueError(f"配置项 [memory.retrieval].{key} 不能为负数")
    if not any(getattr(weights, key) > 0 for key in
               ("keyword_weight", "vector_weight", "recency_weight", "importance_weight")):
        raise ValueError("配置项 [memory.retrieval] 权重不能全为 0")
    notify = cfg.notify
    for key, default in (("quiet_hours_start", "23:00"), ("quiet_hours_end", "08:00")):
        if not str(getattr(notify, key) or "").strip():
            setattr(notify, key, default)
            continue
        if not _CLOCK.match(str(getattr(notify, key) or "").strip()):
            raise ValueError(
                f"配置项 [notify].{key} 必须是 HH:MM（24 小时制），收到 {getattr(notify, key)!r}"
            )
        setattr(notify, key, str(getattr(notify, key)).strip())
    if notify.dedupe_window_s < 0 or notify.max_per_hour < 0:
        raise ValueError("配置项 [notify].dedupe_window_s / max_per_hour 不能为负数")
    stats = cfg.stats
    for key in _PRICE_KEYS:
        value = getattr(stats, key)
        if value < 0 and value != -1:
            raise ValueError(
                f"配置项 [stats].{key} 必须是 >= 0 的单价（-1 表示未配置），收到 {value!r}"
            )
    for model, item in stats.models.items():
        if not isinstance(item, dict):
            raise ValueError(
                f"配置项 [stats.models] {model!r} 类型错误：期望表，收到{_type_name(item)}"
            )
        for key, value in item.items():
            if key in _PRICE_KEYS:
                if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
                    raise ValueError(
                        f"配置项 [stats.models.{model}].{key} 必须是 >= 0 的数字，收到 {value!r}"
                    )
            elif key != "currency":
                cfg.warnings.append(
                    f"未知配置项 [stats.models.{model}].{key} 已忽略（请检查拼写或版本）"
                )
    commit = cfg.commitments
    if commit.reminder_lead_minutes < 0 or commit.max_reminders_per_item < 0 \
            or commit.dedupe_window_s < 0:
        raise ValueError("配置项 [commitments] 的分钟数/次数/去重窗口不能为负数")
    comp = cfg.compaction
    if comp.fixed_overhead_chars < 0 or comp.min_budget_multiplier < 1 \
            or comp.summary_input_max_chars < 1000 \
            or comp.summary_output_max_chars < 500 \
            or comp.summary_tool_result_max_chars < 100:
        raise ValueError(
            "配置项 [compaction] 要求 fixed_overhead_chars >= 0、"
            "min_budget_multiplier >= 1、summary_input_max_chars >= 1000、"
            "summary_output_max_chars >= 500、summary_tool_result_max_chars >= 100"
        )
    opt = cfg.optimizer
    if opt.k < 1 or not 0 <= opt.margin <= 1 or opt.margin_checks < 1 or any(
        getattr(opt, name) < 0 for name in (
            "retention_max_runs", "retention_max_rejected",
            "retention_max_pending", "retention_days", "retention_pending_days")
    ):
        raise ValueError(
            f"配置项 [optimizer] 要求 k >= 1、margin 在 0-1 之间、"
            f"margin_checks >= 1、retention_* >= 0，收到 k={opt.k!r} "
            f"margin={opt.margin!r} margin_checks={opt.margin_checks!r}"
        )
    agent = cfg.agent
    if (
        isinstance(agent.max_tool_calls, bool)
        or not isinstance(agent.max_tool_calls, int)
        or agent.max_tool_calls < 1
    ):
        raise ValueError(
            "配置项 [agent].max_tool_calls 必须是 >= 1 的整数，"
            f"收到 {agent.max_tool_calls!r}"
        )
    if agent.turn_token_budget < 0 or agent.turn_cost_budget < 0 \
            or agent.daily_cost_budget < 0 or agent.daily_token_budget < 0:
        raise ValueError("配置项 [agent] 的 token/成本预算不能为负数（0 表示不限）")

    def _check_temperature(value: Any, path: str) -> None:
        if value is None:
            return
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"配置项 {path} 类型错误：期望数字，收到 {value!r}")
        if not 0.0 <= float(value) <= 2.0:
            raise ValueError(f"配置项 {path} 必须在 0-2 之间，收到 {value!r}")

    _check_temperature(agent.temperature, "[agent].temperature")
    for index, item in enumerate(agent.fallbacks):
        if isinstance(item, dict):
            _check_temperature(item.get("temperature"),
                               f"[agent].fallbacks[{index}].temperature")
    # 角色硬约束字段（routing 用）：写了就必须是合法类型，写错不静默忽略
    for role, item in (agent.roles or {}).items():
        if not isinstance(item, dict):
            continue
        _check_temperature(item.get("temperature"), f"[agent.roles.{role}].temperature")
        window = item.get("context_window")
        if window is not None and (
            not isinstance(window, int) or isinstance(window, bool) or window < 0
        ):
            raise ValueError(
                f"配置项 [agent.roles.{role}].context_window 必须是非负整数（token）"
            )
        for key in ("vision", "supports_vision"):
            if key in item and not isinstance(item[key], bool):
                raise ValueError(f"配置项 [agent.roles.{role}].{key} 必须是布尔")


def load_config(
    *,
    home: Path | None = None,
    project_root: Path | None = None,
    require: bool = False,
) -> Config:
    """读取用户配置并叠加项目覆盖。TOML 语法错误会向上抛出。"""
    home = Path(home) if home else markbot_home()
    project_root = Path(project_root) if project_root else Path.cwd()
    cfg = Config(home=home, project_root=project_root)

    user_path = home / "config.toml"
    secret_path = secrets_path(home)
    project_path = project_root / ".markbot" / "settings.toml"
    merged: dict[str, Any] = {}
    for path in (user_path, secret_path, project_path):
        if not path.exists():
            if require and path == user_path:
                raise FileNotFoundError(f"找不到配置文件: {path}")
            continue
        data = _read_toml(path)
        # 项目 .markbot/settings.toml 合并后同样进入 cfg.secrets / agent.api_key，只查
        # config.toml 等于给明文密钥留了一条绕开 ADR 0009 的后门
        if path in (user_path, project_path):
            plain = plaintext_secret_fields(data)
            if plain:
                cfg.plaintext_secrets = list(dict.fromkeys([*cfg.plaintext_secrets, *plain]))
                cfg.plaintext_secrets_path = ", ".join(
                    filter(None, [cfg.plaintext_secrets_path, str(path)])
                )
                cfg.warnings.append(
                    f"{path} 含明文密钥（{', '.join(plain)}）；"
                    "运行 `markbot secrets migrate` 迁移到 secrets.toml，并尽快轮换这些密钥"
                )
        if path in (user_path, secret_path) and _loose_permissions(path):
            cfg.warnings.append(f"{path} 权限过宽，建议执行: chmod 600 {path}")
        if path == project_path:
            # 白名单过滤在合并前：被忽略的安全字段不进入 cfg，也不进入 cfg.raw
            # （扩展 config 读 raw）。明文密钥上面已按原文检测，仍会拦截启动。
            data, ignored = filter_project_settings(data, source=str(path))
            cfg.warnings.extend(ignored)
        merged = _merge(merged, data)
        cfg.loaded.append(str(path))

    # [agent.routing] 是嵌套表：从 agent 小节里取出单独 _apply 到 RoutingConfig，
    # 否则 _apply 会把 dict 直接塞进 cfg.agent.routing。cfg.raw 保留原始树不变。
    agent_section = merged.get("agent", {})
    routing_section: Any = {}
    if isinstance(agent_section, dict) and "routing" in agent_section:
        agent_section = dict(agent_section)
        routing_section = agent_section.pop("routing")
    # [memory.embedding] / [memory.retrieval] 同理是嵌套表；也接受扁平别名
    # embedding_enabled / embedding_endpoint / embedding_model / embedding_weight
    memory_section = merged.get("memory", {})
    embedding_section: Any = {}
    retrieval_section: Any = {}
    if isinstance(memory_section, dict):
        memory_section = dict(memory_section)
        embedding_section = memory_section.pop("embedding", {})
        retrieval_section = memory_section.pop("retrieval", {})
        if isinstance(embedding_section, dict):
            embedding_section = dict(embedding_section)
        if isinstance(retrieval_section, dict):
            retrieval_section = dict(retrieval_section)
        for flat, nested in (
            ("embedding_enabled", "enabled"),
            ("embedding_endpoint", "endpoint"),
            ("embedding_model", "model"),
            ("embedding_api_key", "api_key"),
            ("embedding_weight", "weight"),
        ):
            if flat in memory_section and isinstance(embedding_section, dict):
                embedding_section.setdefault(nested, memory_section.pop(flat))
    for section_name, target in (
        ("agent", cfg.agent),
        ("permissions", cfg.permissions),
        ("packages", cfg.packages),
        ("ui", cfg.ui),
        ("logging", cfg.logging),
        ("optimizer", cfg.optimizer),
        ("cron", cfg.cron),
        ("memory", cfg.memory),
        ("sessions", cfg.sessions),
        ("shell", cfg.shell),
        ("notify", cfg.notify),
        ("stats", cfg.stats),
        ("commitments", cfg.commitments),
        ("compaction", cfg.compaction),
        ("dev", cfg.dev),
        ("efficiency", cfg.efficiency),
        ("subagents", cfg.subagents),
        ("security", cfg.security),
    ):
        _apply(
            agent_section if section_name == "agent"
            else memory_section if section_name == "memory"
            else merged.get(section_name, {}),
            target,
            name=section_name,
            warnings=cfg.warnings,
        )
    _apply(routing_section, cfg.agent.routing, name="agent.routing", warnings=cfg.warnings)
    _apply(embedding_section, cfg.memory.embedding,
           name="memory.embedding", warnings=cfg.warnings)
    _apply(retrieval_section, cfg.memory.retrieval,
           name="memory.retrieval", warnings=cfg.warnings)
    _validate_routing(cfg.agent.routing)
    _validate_v2_sections(cfg)
    _validate_dev_efficiency(cfg, merged)
    for index, item in enumerate(cfg.agent.fallbacks):
        if not isinstance(item, dict):
            raise ValueError(
                f"配置项 [agent].fallbacks[{index}] 类型错误：期望表，收到{_type_name(item)}"
            )
    for role, item in cfg.agent.roles.items():
        if not isinstance(item, dict):
            raise ValueError(
                f"配置项 [agent].roles.{role} 类型错误：期望表，收到{_type_name(item)}"
            )
    cfg.projects = load_projects(home, merged.get("projects"))
    if "tools" in merged and not isinstance(merged["tools"], dict):
        raise ValueError(
            f"配置项 [tools] 类型错误：期望表，收到{_type_name(merged['tools'])}"
        )
    tools = merged.get("tools") if isinstance(merged.get("tools"), dict) else {}
    _apply(tools.get("web", {}), cfg.web, name="tools.web", warnings=cfg.warnings)
    cfg.agent.api_key = resolve_secret_ref(cfg.agent.api_key)
    if not cfg.agent.context_window:
        # 未配 context_window 时只能按输出上限 max_tokens 估算窗口：固定开销
        # （系统提示+工具定义）可能本身就超过压缩 trigger，导致恒压缩。
        # 压缩预算已有固定开销下限兜底（kernel.compaction），但仍应补上真实窗口
        cfg.warnings.append(
            "[agent] context_window 未配置：压缩预算按 max_tokens="
            f"{cfg.agent.max_tokens}（输出上限）估算并以固定开销下限兜底；"
            "请补上 context_window（模型上下文窗口，例如 200000）"
        )
    raw_secrets = merged.get("secrets") or {}
    if not isinstance(raw_secrets, dict):
        raise ValueError(
            f"配置项 [secrets] 类型错误：期望表，收到{_type_name(raw_secrets)}"
        )
    for key, value in raw_secrets.items():
        if not isinstance(value, str):
            raise ValueError(
                f"配置项 [secrets].{key} 类型错误：期望字符串，收到{_type_name(value)}"
            )
    cfg.secrets = {
        str(key): resolve_secret_ref(value) for key, value in raw_secrets.items()
    }
    emb = cfg.memory.embedding
    emb.api_key = resolve_secret_ref(emb.api_key)
    if not emb.api_key and emb.api_key_secret:
        emb.api_key = cfg.secrets.get(emb.api_key_secret, "")
    cfg.raw = merged
    return cfg


PROJECTS_FILE = "projects.json"
_PROJECT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def valid_project_name(name: str) -> bool:
    return bool(_PROJECT_NAME.match(str(name or "")))


def load_projects(home: Path, section: Any = None) -> dict[str, str]:
    """项目登记表：``<home>/projects.json``（``markbot project add`` 写入）叠加 config 的 ``[projects]``。

    只接受合法名称与存在的目录；路径统一为绝对路径。登记表在受保护的 MarkBot home 里，
    模型和工具都不能修改，所以聊天里只能在已登记的项目之间切换。
    """
    import json

    raw: dict[str, Any] = {}
    path = Path(home) / PROJECTS_FILE
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for name, entry in (data.get("projects") or {}).items():
                raw[str(name)] = entry.get("path") if isinstance(entry, dict) else entry
        except (OSError, ValueError, AttributeError):
            pass
    if isinstance(section, dict):
        raw.update({str(k): v for k, v in section.items()})
    out: dict[str, str] = {}
    for name, value in raw.items():
        if not valid_project_name(name) or not isinstance(value, str) or not value.strip():
            continue
        target = Path(value).expanduser()
        try:
            target = target.resolve()
        except OSError:
            continue
        if target.is_dir():
            out[name] = str(target)
    return dict(sorted(out.items()))


def save_project(home: Path, name: str, path: Path | None) -> None:
    """写入（path 为 None 时删除）``<home>/projects.json`` 里的一个项目。"""
    import json
    from datetime import datetime

    file = Path(home) / PROJECTS_FILE
    data: dict[str, Any] = {"version": 1, "projects": {}}
    if file.exists():
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
            data.setdefault("projects", {})
        except (OSError, ValueError):
            pass
    if path is None:
        data["projects"].pop(name, None)
    else:
        data["projects"][name] = {
            "path": str(Path(path).expanduser().resolve()),
            "added_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


ALLOW_PLAINTEXT_ENV = "MARKBOT_ALLOW_PLAINTEXT_SECRETS"


class PlaintextSecretsError(RuntimeError):
    """config.toml 含明文密钥且未显式放行。"""


def enforce_secret_policy(cfg: Config, *, allow: bool = False) -> None:
    """长驻/对话入口启动前调用：config.toml 含明文密钥时拒绝启动（ADR 0009）。

    放行方式（任一）：``allow=True``（命令行 ``--allow-plaintext-secrets``）、
    ``[security] allow_plaintext_secrets = true``、环境变量 ``MARKBOT_ALLOW_PLAINTEXT_SECRETS=1``。
    错误信息只含字段名，不含任何密钥值。
    """
    if not cfg.plaintext_secrets:
        return
    env_allow = os.environ.get(ALLOW_PLAINTEXT_ENV, "").strip().lower() in {"1", "true", "yes"}
    if allow or cfg.security.allow_plaintext_secrets or env_allow:
        return
    raise PlaintextSecretsError(
        f"{cfg.plaintext_secrets_path or 'config.toml'} 含明文密钥"
        f"（{', '.join(cfg.plaintext_secrets)}），已拒绝启动。\n"
        "请运行 `markbot secrets migrate --dry-run` 预览，再 `markbot secrets migrate` 迁移到 "
        "secrets.toml，并到对应平台轮换这些密钥。\n"
        "临时放行：加 --allow-plaintext-secrets，或设置 "
        f"{ALLOW_PLAINTEXT_ENV}=1，或在 config.toml 写 [security] allow_plaintext_secrets = true。"
    )


def normalize_list(value: Any) -> list[str]:
    """配置里的字符串列表：接受单个字符串或列表，去空白与空项。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def secret_values(cfg: Config) -> list[str]:
    """收集配置里所有密钥取值，供 ``register_secrets`` 做按值脱敏。

    覆盖 ``[agent].api_key``、``[secrets]`` 全部值、键名像密钥的任意字段，以及
    配置里 ``${VAR}`` 引用到的环境变量（MCP headers 在运行期才展开）。
    """
    values: list[str] = [cfg.agent.api_key, *cfg.secrets.values()]

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, str):
                    if is_secret_key(key):
                        values.append(resolve_secret_ref(value))
                    for name in _ENV_REF.findall(value):
                        values.append(os.environ.get(name, ""))
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, str):
                    for name in _ENV_REF.findall(item):
                        values.append(os.environ.get(name, ""))
                else:
                    walk(item)

    walk(cfg.raw)
    # ``${VAR}`` 占位符本身不是密钥
    return [v for v in values if isinstance(v, str) and v.strip() and "${" not in v]


def strip_secrets_from_config(
    raw: dict[str, Any], known_values: Iterable[str] = ()
) -> dict[str, Any]:
    """给扩展看的公开配置：递归剥离密钥值，只保留纯引用。

    ``[secrets]`` 整表去掉；键名像密钥的字段若是明文值则去掉，若是纯
    ``env:NAME`` / ``${VAR}`` 引用（可带 Bearer 前缀，如 MCP headers）则保留
    ——引用本身不是密钥，扩展运行期才展开。任何位置出现已知密钥值的字符串
    同样去掉。``permissions.secret_env`` 登记的是名字，保留。
    """
    known = [v for v in known_values if isinstance(v, str) and len(v) >= 6]

    def clean(node: Any, path: str) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for key, value in node.items():
                child = f"{path}.{key}" if path else str(key)
                if child == "secrets":
                    continue
                if child == "permissions.secret_env":
                    out[key] = value  # 登记的是密钥名 -> 程序名单，不是值
                    continue
                if is_secret_key(key) and not (
                    isinstance(value, str) and not is_plain_secret(value)
                ):
                    continue
                out[key] = clean(value, child)
            return out
        if isinstance(node, list):
            return [clean(item, path) for item in node]
        if isinstance(node, str) and any(v in node for v in known):
            return ""
        return node

    return clean(raw or {}, "")


def resolve_provider_kind(cfg: Config) -> str:
    explicit = cfg.agent.provider
    if explicit:
        return explicit.strip()
    name = cfg.agent.model.lower()
    if name.startswith("claude") or name.startswith("anthropic"):
        return "anthropic"
    return "openai_compat"


def with_agent(cfg: Config, **changes: Any) -> Config:
    return replace(cfg, agent=replace(cfg.agent, **changes))


__all__ = [
    "ALLOW_PLAINTEXT_ENV",
    "SECRETS_FILE",
    "AgentConfig",
    "CommitmentsConfig",
    "CompactionConfig",
    "Config",
    "CronConfig",
    "DevConfig",
    "EfficiencyConfig",
    "EmbeddingConfig",
    "MemoryConfig",
    "NotifyConfig",
    "OptimizerConfig",
    "PackagesConfig",
    "PermissionConfig",
    "PlaintextSecretsError",
    "RetrievalWeightsConfig",
    "RoutingConfig",
    "SecurityConfig",
    "StatsConfig",
    "SessionsConfig",
    "ShellConfig",
    "SubagentConfig",
    "WebToolConfig",
    "enforce_secret_policy",
    "filter_project_settings",
    "is_plain_secret",
    "is_secret_key",
    "load_config",
    "load_projects",
    "markbot_home",
    "normalize_list",
    "plaintext_secret_fields",
    "read_secrets_file",
    "resolve_provider_kind",
    "resolve_secret_ref",
    "save_project",
    "secret_values",
    "secrets_path",
    "strip_secrets_from_config",
    "valid_project_name",
    "with_agent",
]
