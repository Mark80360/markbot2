"""扩展与分发包加载：暂存提交、能力上限、失败隔离。"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from markbot._resources import bundled_path
from markbot.api.extension import Command
from markbot.api.tool import Tool
from markbot.api.ui import UI, NullUI
from markbot.kernel.config import Config, secret_values, strip_secrets_from_config
from markbot.kernel.permissions import (
    Capability,
    CapabilityError,
    parse_capabilities,
    unchecked_capabilities,
    uncovered_capabilities,
)
from markbot.kernel.runtime_view import (
    DEFAULT_GUARDRAILS,
    DEFAULT_SYSTEM_PROMPT,
    RuntimeView,
    SourceSet,
    Strategy,
    build_runtime_view,
    load_strategy_dir,
)
from markbot.kernel.trust import TrustStore
from markbot.schema.models import PackageManifest, PackagePermissions
from markbot.schema.version import API_VERSION

PRIORITY_BUILTIN = 500
PRIORITY_LEARNED = 1000
PRIORITY_USER = 2000
PRIORITY_REPO = 3000
PRIORITY_PROJECT = 4000

def _inside(base: Path, target: Path) -> Path:
    """解析后的 target 必须在 base 内（含符号链接指向），否则抛 CapabilityError。"""
    resolved = Path(target).resolve()
    try:
        resolved.relative_to(Path(base).resolve())
    except ValueError:
        raise CapabilityError(f"资源路径越界: {target}") from None
    return resolved


CONVENTION_DIRS = ("extensions", "skills")
# 无 manifest 的约定目录包使用保守默认能力：只允许读写包内相对路径。
CONVENTION_CAPABILITIES = ["fs.read:./**", "fs.write:./**"]


@dataclass
class PackageInfo:
    id: str
    path: Path
    scope: str
    manifest: PackageManifest | None = None
    digest: str = ""
    trusted: bool = False
    loaded: bool = False
    error: str = ""
    # 信任来源：trust.json（hash 已批准）| git（仓库内置包、已提交且无未提交改动）
    trust_source: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "path": str(self.path),
            "scope": self.scope,
            "version": self.manifest.version if self.manifest else "",
            "digest": self.digest,
            "trusted": self.trusted,
            "loaded": self.loaded,
            "error": self.error,
            "trust_source": self.trust_source,
        }


class StagedExtensionAPI:
    """扩展的注册先写入暂存区，setup 成功后才一次性提交。"""

    version = API_VERSION

    def __init__(
        self,
        ext_id: str,
        *,
        source: SourceSet,
        ui: UI,
        ceiling: list[Capability] | None = None,
        config: Mapping[str, Any] | None = None,
        package_dir: Path | None = None,
        package_digest: str = "",
    ) -> None:
        self.id = ext_id
        self._source = source
        self._ui = ui
        self._ceiling = ceiling
        self.config: Mapping[str, Any] = config or {}
        # 包/项目扩展的技能根必须在包内，且刷新时按批准 hash 复核
        self._package_dir = Path(package_dir) if package_dir else None
        self._package_digest = package_digest
        self._tools: list[Tool] = []
        self._commands: list[Command] = []
        self._providers: list[Any] = []
        self._skill_roots: list[Path] = []
        self._skill_guards: dict[str, tuple[Path, str]] = {}
        self._subscriptions: list[tuple[str, str, Any]] = []
        self._entries: dict[str, list[Any]] = {}

    def on(self, event: str, handler) -> Any:
        self._subscriptions.append((event, self.id, handler))

        def unsubscribe() -> None:
            entry = (event, self.id, handler)
            if entry in self._subscriptions:
                self._subscriptions.remove(entry)

        return unsubscribe

    def register_tool(self, tool: Tool) -> None:
        if not tool.capabilities and not getattr(tool, "safe_readonly", False):
            # fail-closed 机制在 PermissionPolicy.check；这里先提示作者补声明，
            # 否则工具注册成功却每次调用都被拒绝。
            self._source.warnings.append(
                f"工具 {tool.name} 未声明 capabilities 且未声明 safe_readonly，"
                "调用时会被权限策略拒绝；请补能力声明或 safe_readonly=True"
            )
        if self._ceiling is not None:
            missing = uncovered_capabilities(tool.capabilities, self._ceiling)
            if missing:
                raise CapabilityError(
                    f"工具 {tool.name} 声明了包能力之外的能力: {', '.join(missing)}"
                )
        unchecked = unchecked_capabilities(tool)
        if unchecked:
            # 不拒绝加载（兼容旧扩展），但权限检查对这些能力会落空：提示作者声明参数角色
            self._source.warnings.append(
                f"工具 {tool.name} 声明了 {', '.join(unchecked)}，但参数里没有可识别的"
                "路径/URL 字段；请用 Field(json_schema_extra={'x-markbot-role': 'path'|'url'})"
                " 或 Tool(arg_roles=...) 标注"
            )
        self._tools.append(tool)

    def register_command(self, name: str, description: str, handler) -> None:
        self._commands.append(Command(name=name, description=description, handler=handler))

    def register_provider(self, provider: Any) -> None:
        self._providers.append(provider)

    def register_skill_root(self, path: Path) -> None:
        root = Path(path)
        if self._package_dir is not None:
            root = _inside(self._package_dir, root)
            if self._package_digest:
                self._skill_guards[str(root)] = (self._package_dir, self._package_digest)
        # workspace 是模型可写区，绝不能成为技能根：否则模型（或被注入的
        # 内容）把技能写进 workspace/skills 就能让下一会话加载未审查的
        # 第三方指令。外部技能只能经 `markbot skills import` 进 learned
        # 并记录 provenance（见 capabilities/clawhub）。
        parts = root.resolve().parts if root.is_absolute() else root.parts
        if parts and (parts[-1] == "workspace" or parts[-2:] == ("workspace", "skills")):
            self._source.warnings.append(
                f"拒绝把 workspace 注册为技能根: {root}；"
                "外部技能请用 markbot skills import 导入 learned"
            )
            return
        self._skill_roots.append(root)

    def append_entry(self, key: str, value: Any) -> None:
        self._entries.setdefault(key, []).append(value)

    def ui(self) -> UI:
        return self._ui

    def commit(self) -> None:
        for tool in self._tools:
            self._source.tools.append(
                replace(tool, source=self._source.origin) if tool.source == "builtin" else tool
            )
        self._source.commands.extend(self._commands)
        self._source.providers.extend(self._providers)
        self._source.skill_roots.extend(self._skill_roots)
        self._source.skill_guards.update(self._skill_guards)
        self._source.subscriptions.extend(self._subscriptions)
        for key, values in self._entries.items():
            self._source.entries.setdefault(key, []).extend(values)


def _import_from_path(path: Path):
    file = path / "__init__.py" if path.is_dir() else path
    if not file.exists():
        raise FileNotFoundError(f"扩展文件不存在: {file}")
    token = hashlib.sha1(str(file).encode("utf-8")).hexdigest()[:10]
    module_name = f"markbot_ext_{file.stem}_{token}"
    spec = importlib.util.spec_from_file_location(module_name, str(file))
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载扩展: {file}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def load_extension(
    path: Path,
    *,
    ext_id: str,
    source: SourceSet,
    ui: UI,
    ceiling: list[Capability] | None = None,
    config: Mapping[str, Any] | None = None,
    package_dir: Path | None = None,
    package_digest: str = "",
) -> bool:
    api = StagedExtensionAPI(
        ext_id, source=source, ui=ui, ceiling=ceiling, config=config,
        package_dir=package_dir, package_digest=package_digest,
    )
    try:
        module = _import_from_path(Path(path))
        setup = getattr(module, "setup", None)
        if setup is None:
            raise TypeError(f"{Path(path).name} 缺少 setup(api) 函数")
        setup(api)
    except CapabilityError as exc:
        source.warnings.append(f"能力越界，扩展已跳过: {path} -> {exc}")
        source.entries.setdefault("__capability_violation__", []).append(str(exc))
        return False
    except Exception as exc:  # noqa: BLE001 - 失败只影响该扩展
        source.warnings.append(f"扩展加载失败，已跳过: {path} -> {exc}")
        return False
    api.commit()
    source.entries.setdefault("extensions", []).append(
        {"id": ext_id, "path": str(Path(path))}
    )
    return True


def load_extensions_from_dir(
    directory: Path,
    *,
    source: SourceSet,
    ui: UI,
    ceiling: list[Capability] | None = None,
    config: Mapping[str, Any] | None = None,
    package_dir: Path | None = None,
    package_digest: str = "",
) -> None:
    directory = Path(directory)
    if not directory.exists():
        return
    candidates: list[Path] = []
    for child in sorted(directory.iterdir()):
        if child.name.startswith((".", "_")):
            continue
        if (child.is_dir() and (child / "__init__.py").exists()) or (child.suffix == ".py" and child.name != "__init__.py"):
            candidates.append(child)
    for candidate in candidates:
        ext_id = f"{source.origin}:{candidate.stem}"
        load_extension(
            candidate,
            ext_id=ext_id,
            source=source,
            ui=ui,
            ceiling=ceiling,
            config=config,
            package_dir=package_dir,
            package_digest=package_digest,
        )


def is_convention_package(directory: Path) -> bool:
    """无 manifest 时按约定目录发现：含 extensions/ 或 skills/ 即视为包。"""
    directory = Path(directory)
    return any((directory / name).is_dir() for name in CONVENTION_DIRS)


def discover_packages(roots: list[tuple[Path, str]]) -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    for root, scope in roots:
        root = Path(root)
        if not root.exists():
            continue
        if (root / "markbot.toml").exists() or is_convention_package(root):
            found.append((root, scope))
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            if (child / "markbot.toml").exists() or is_convention_package(child):
                found.append((child, scope))
    return found


def package_manifest(directory: Path) -> PackageManifest:
    """读取显式 manifest；缺失时合成约定目录包的保守默认清单。"""
    directory = Path(directory)
    manifest_path = directory / "markbot.toml"
    if manifest_path.exists():
        return read_manifest(manifest_path)
    return PackageManifest(
        name=directory.name,
        version="0.0.0",
        description="约定目录包（无 manifest）",
        permissions=PackagePermissions(capabilities=list(CONVENTION_CAPABILITIES)),
    )


def read_manifest(path: Path) -> PackageManifest:
    import tomllib

    with path.open("rb") as fh:
        data = tomllib.load(fh)
    # 兼容 [package] 包裹写法与顶层键写法
    payload: dict[str, Any] = {}
    if isinstance(data.get("package"), dict):
        payload.update(data["package"])
    payload.update({k: v for k, v in data.items() if k != "package"})
    return PackageManifest.model_validate(payload)


def _read_prompts(
    package_dir: Path, patterns: list[str], warnings: list[str] | None = None
) -> list[str]:
    """包内 prompts：模式不能是绝对路径或含 ``..``，命中文件（含链接）须在包内。"""
    prompts: list[str] = []
    for pattern in patterns:
        parts = Path(str(pattern)).parts
        if Path(str(pattern)).is_absolute() or ".." in parts:
            if warnings is not None:
                warnings.append(f"包 prompts 路径越界，已跳过: {pattern}")
            continue
        for path in sorted(package_dir.glob(pattern)):
            if not path.is_file() or path.suffix.lower() not in {".md", ".txt"}:
                continue
            try:
                resolved = _inside(package_dir, path)
            except CapabilityError:
                if warnings is not None:
                    warnings.append(f"包 prompts 路径越界，已跳过: {path}")
                continue
            text = resolved.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                prompts.append(text)
    return prompts


def _load_sub_agents(package_dir: Path, source: SourceSet) -> None:
    directory = package_dir / "sub_agents"
    if not directory.exists():
        return
    try:
        directory = _inside(package_dir, directory)
    except CapabilityError:
        source.warnings.append(f"sub_agents 路径越界，已跳过: {directory}")
        return
    for path in sorted(directory.glob("*.md")):
        try:
            resolved = _inside(package_dir, path)
        except CapabilityError:
            continue
        source.sub_agents[path.stem] = resolved.read_text(
            encoding="utf-8", errors="replace"
        )


class RuntimeAssembler:
    def __init__(
        self,
        config: Config,
        *,
        trust: TrustStore | None = None,
        ui: UI | None = None,
        include_packages: bool = True,
        learned_dir: Path | None = None,
        inject_failure: str | None = None,
    ) -> None:
        self.config = config
        self.home = Path(config.home)
        self.project_root = Path(config.project_root)
        self.ui = ui or NullUI()
        self.include_packages = include_packages
        self.learned_dir = Path(learned_dir) if learned_dir else self.home / "learned"
        self.trust = trust or TrustStore(self.home, self.project_root)
        self.inject_failure = inject_failure
        self.packages: list[PackageInfo] = []
        self.warnings: list[str] = []

    def build(self) -> RuntimeView:
        sources: list[SourceSet] = [self._builtin_source(), self._learned_source()]
        if self.include_packages:
            sources.extend(self._package_sources())
        view = build_runtime_view(sources, learned_dir=self.learned_dir)
        view.packages = [pkg.as_dict() for pkg in self.packages]
        view.warnings.extend(self.warnings)
        view.warnings.extend(self.trust.warnings)
        return view

    def _builtin_source(self) -> SourceSet:
        source = SourceSet(
            name="builtin",
            origin="builtin",
            priority=0,
            strategy=Strategy(
                system_prompt=DEFAULT_SYSTEM_PROMPT,
                guardrails=DEFAULT_GUARDRAILS,
            ),
        )
        extensions = Path(__file__).resolve().parents[1] / "extensions"
        load_extensions_from_dir(
            extensions,
            source=source,
            ui=self.ui,
            config=self._extension_config(),
        )
        return source

    def _extension_config(self) -> dict[str, Any]:
        """传给内置扩展的公开配置；密钥只能经 ctx.secret() 获取。

        递归剥离：agent.api_key、channels 凭据、MCP headers 明文值等都不进
        扩展 config；纯 ``${VAR}``/``env:`` 引用保留（MCP 运行期展开）。
        """
        return strip_secrets_from_config(self.config.raw, secret_values(self.config))

    def _learned_source(self) -> SourceSet:
        source = SourceSet(name="learned", origin="learned", priority=PRIORITY_LEARNED)
        strategy_dir = self.learned_dir / "strategy"
        source.strategy = load_strategy_dir(strategy_dir)
        # 目录可能尚未创建：学习层会在运行期写入技能，索引靠目录指纹自动刷新。
        source.skill_roots.append(self.learned_dir / "skills")
        _load_sub_agents(self.learned_dir, source)
        return source

    def _package_sources(self) -> list[SourceSet]:
        roots = [
            (self.home / "packages", "user"),
            (self.project_root / "capabilities", "repo"),
        ]
        # 随包分发的内置能力（仓库 capabilities/ 或 wheel 的 _bundled/capabilities）：
        # 与用户项目自己的 capabilities/ 区分——前者是产品的一部分、默认信任，
        # 后者是不可信仓库代码、走 hash trust。project_root 恰为仓库根时两者相同，不重复加载。
        bundled_caps = bundled_path("capabilities")
        if bundled_caps.is_dir() and bundled_caps.resolve() != (self.project_root / "capabilities").resolve():
            roots.append((bundled_caps, "builtin"))
        elif bundled_caps.is_dir():
            roots = [(p, "builtin" if s == "repo" else s) for p, s in roots]
        sources: list[SourceSet] = []
        for directory, scope in discover_packages(roots):
            source = self._load_package(directory, scope)
            if source is not None:
                sources.append(source)
        project = self._project_source()
        if project is not None:
            sources.append(project)
        return sources

    def _project_source(self) -> SourceSet | None:
        directory = self.project_root / ".markbot"
        if not directory.exists():
            return None
        if not self.config.packages.allow_project_packages:
            self.warnings.append("项目级扩展未启用（packages.allow_project_packages = false）")
            return None
        if not self.trust.is_trusted("project", directory):
            self.warnings.append("项目级扩展未信任，已跳过；运行 markbot trust project --project")
            return None
        source = SourceSet(
            name="project", origin="project", priority=PRIORITY_PROJECT, strategy=Strategy()
        )
        digest = self.trust.hash_of(directory)
        load_extensions_from_dir(
            directory / "extensions", source=source, ui=self.ui,
            package_dir=directory, package_digest=digest,
        )
        # 项目技能刷新时复核批准 hash：内容变了跳过，需重新 trust（与包一致）
        skills_root = directory / "skills"
        source.skill_roots.append(skills_root)
        source.skill_guards[str(skills_root)] = (directory, digest)
        return source

    def _load_package(self, directory: Path, scope: str) -> SourceSet | None:
        try:
            manifest = package_manifest(directory)
        except Exception as exc:  # noqa: BLE001
            self.packages.append(
                PackageInfo(id=directory.name, path=directory, scope=scope, error=str(exc))
            )
            self.warnings.append(f"包 manifest 不合法，已跳过: {directory} -> {exc}")
            return None
        info = PackageInfo(id=manifest.name, path=directory, scope=scope, manifest=manifest)
        self.packages.append(info)
        if self.inject_failure == manifest.name:
            info.error = "inject-failure"
            self.warnings.append(f"注入故障，已跳过: {manifest.name}")
            return None
        try:
            info.digest = self.trust.hash_of(directory)
            info.trusted = self.trust.is_trusted(manifest.name, directory)
        except OSError as exc:
            info.error = str(exc)
            self.warnings.append(f"包哈希失败，已跳过: {manifest.name} -> {exc}")
            return None
        if scope == "builtin":
            # 内置包随产品分发（与 kernel 代码同等信任）；用户/项目包仍走 hash trust。
            info.trusted = True
            info.trust_source = "builtin"
        elif info.trusted:
            info.trust_source = "trust.json"
        elif (
            scope == "repo"
            and getattr(self.config.packages, "trust_repo_from_git", False)
            and self.trust.git_clean(directory)
        ):
            # 开发模式：仓库内置包已被 git 跟踪且没有未提交改动 -> 信任（ADR 0009）。
            # 未提交的改动仍需显式 `markbot trust`，避免工作区里的临时修改被直接加载。
            info.trusted = True
            info.trust_source = "git"
        if not info.trusted:
            hint = (
                "；或提交改动后由 git 状态自动信任"
                if scope == "repo" and getattr(self.config.packages, "trust_repo_from_git", False)
                else ""
            )
            self.warnings.append(
                f"包未信任，已跳过: {manifest.name}（运行 markbot trust {manifest.name}{hint}）"
            )
            return None

        base = {
            "builtin": PRIORITY_BUILTIN,
            "user": PRIORITY_USER,
            "repo": PRIORITY_REPO,
            "project": PRIORITY_PROJECT,
        }.get(scope, PRIORITY_USER)
        # priority 只在所属 scope 的带宽内排序（各 scope 相隔 1000）：包不能靠
        # 写一个大 priority 跨 scope 覆盖 project/learned/builtin 的工具与技能。
        priority = max(0, min(int(manifest.priority or 0), 999))
        if priority != manifest.priority:
            self.warnings.append(
                f"包 {manifest.name} 的 priority={manifest.priority} 超出 scope 内范围，"
                f"已钳制为 {priority}"
            )
        source = SourceSet(
            name=f"package:{manifest.name}",
            origin=f"package:{manifest.name}",
            priority=base + priority,
            strategy=Strategy(),
        )
        ceiling = parse_capabilities(manifest.permissions.capabilities)
        try:
            for entry in manifest.resources.extensions:
                # relative_to 而不是字符串前缀：``../foo-evil/x`` 会解析成兄弟目录，
                # 前缀匹配放得过
                target = _inside(directory, directory / entry)
                if target.is_dir():
                    load_extensions_from_dir(
                        target, source=source, ui=self.ui, ceiling=ceiling,
                        package_dir=directory, package_digest=info.digest,
                    )
                elif target.suffix == ".py":
                    load_extension(
                        target,
                        ext_id=f"{source.origin}:{target.stem}",
                        source=source,
                        ui=self.ui,
                        ceiling=ceiling,
                        package_dir=directory,
                        package_digest=info.digest,
                    )
            if source.entries.get("__capability_violation__"):
                raise CapabilityError("; ".join(source.entries["__capability_violation__"]))
            for entry in manifest.resources.skills:
                target = _inside(directory, directory / entry)
                if target.is_dir():
                    source.skill_roots.append(target)
                    source.skill_guards[str(target)] = (directory, info.digest)
            prompts = _read_prompts(
                directory, list(manifest.resources.prompts), self.warnings
            )
            if prompts:
                source.strategy.prompts.extend(prompts)
            _load_sub_agents(directory, source)
        except Exception as exc:  # noqa: BLE001 - 包加载失败只跳过该包
            info.error = str(exc)
            source = SourceSet(name=f"package:{manifest.name}", origin=f"package:{manifest.name}")
            source.warnings.append(f"包加载失败，已跳过: {manifest.name} -> {exc}")
        info.loaded = not info.error
        return source


__all__ = [
    "CONVENTION_CAPABILITIES",
    "PackageInfo",
    "RuntimeAssembler",
    "StagedExtensionAPI",
    "discover_packages",
    "is_convention_package",
    "load_extension",
    "load_extensions_from_dir",
    "package_manifest",
    "read_manifest",
]
