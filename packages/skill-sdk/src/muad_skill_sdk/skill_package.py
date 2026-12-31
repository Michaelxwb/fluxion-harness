from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from muad_contracts import SkillExecutionMode, SkillInvocationContract
from muad_contracts.skill_results import SkillResultContract
from muad_logging import get_logger
from pydantic import ValidationError

from .skill_resources import MAX_INSTRUCTION_BYTES

logger = get_logger(__name__)

FRONTMATTER_FENCE = "---"
SKILL_FILE_NAME = "SKILL.md"
SCRIPTS_DIR = "scripts"
RESOURCE_DIRS = ("references", "assets")
SCRIPT_EXTENSIONS = frozenset({".py", ".js", ".mjs", ".cjs"})

# 目录条目字段的上限（UTF-8 字节，口径同 `harness-skill` 的「阈值一律按字节判定」，边界为
# **严格大于**）。`name`/`platform_label` 取 128：`control.skill` 的同名列是 varchar(128)
# （字符），字节口径更严——列宽只保证能落库，这里要保证目录条目本身不失控。`description`
# description 容纳历史中文 Skill 的路由说明；单条仍有字节上限，目录总预算由
# bounded_catalog 独立控制，不能让一条长描述打破整轮上下文预算。
MAX_NAME_BYTES = 128
MAX_PLATFORM_LABEL_BYTES = 128
MAX_DESCRIPTION_BYTES = 1024


def is_script_path(path: Path) -> bool:
    """这个路径是不是可执行脚本？**扩展名判定只有这一处**。

    **大小写不敏感**：Console 的导入白名单用 `path.suffix.lower()` 判定
    （`skill_validator.py`），执行侧若用精确比较，`UP.JS` 就会**能导入、却在执行时被判成
    "不支持的扩展名"**——同一类"两侧规则不同源"的错位。以**门禁侧（Console）为准**：
    它能放行的，下游必须能执行。
    """
    return path.suffix.lower() in SCRIPT_EXTENSIONS


class SkillPackageError(ValueError):
    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


def wrapped_package_root(
    directories: Collection[str], is_file: Callable[[str], bool]
) -> str | None:
    if len(directories) != 1:
        return None
    directory = next(iter(directories))
    return directory if is_file(f"{directory}/{SKILL_FILE_NAME}") else None


def locate_package_root(base: str | Path) -> tuple[Path, str]:
    """定位包根：→ `(包根, 包装目录名)`；`SKILL.md` 在 base 根下时包装名为空串。

    两种合法形状：
    - **平铺**：`base/SKILL.md`（`cd <包目录> && zip -r x.zip .` 的产物）；
    - **单层包装**：`base/<name>/SKILL.md`（zip 一个文件夹的产物，也是 macOS Finder 压缩的
      形状）。

    ⚠️ **校验侧（导入）与运行时（加载）必须用同一套定位规则**。两边各自实现会错位：导入按
    包装层解析通过、运行时按平坦根找不到 `SKILL.md` ⇒ 用户侧表现为「导入成功但 load_skill
    报 `SKILL_PACKAGE_INVALID: missing SKILL.md`」（2026-10-01 实测事故，夹具默认打平铺包
    故测试未覆盖包装层）。故本函数是唯一定义处，两侧共用。

    定位失败抛 `SkillPackageError`，由调用方翻译成各自的错误码。
    """
    root = Path(base)
    if (root / SKILL_FILE_NAME).is_file():
        return root, ""
    # 只数**目录**：运行时的缓存目录里还躺着 `READY` 这类元数据文件，若按"恰好一个条目"
    # 判定，带包装层的包会被这个标记文件挤掉（2026-10-01 实测）。根下多几个非目录文件
    # 不影响包根判定；但出现第二个目录仍视为无法定位。
    wrapper = wrapped_package_root(
        [entry.name for entry in root.iterdir() if entry.is_dir()],
        lambda path: (root / path).is_file(),
    )
    if wrapper is not None:
        return root / wrapper, wrapper
    raise SkillPackageError(f"missing {SKILL_FILE_NAME}")


@dataclass(frozen=True, slots=True)
class SkillManifest:
    name: str
    description: str
    execution: SkillExecutionMode = SkillExecutionMode.SYNC
    platform_label: str | None = None
    platforms: tuple[str, ...] = ()
    #: ``muad.skill.json`` 的 version；缺省时由导入侧给默认值。
    version: str | None = None
    #: 默认入口的调用契约；缺失表示该 Skill 不具备可校验的调用契约。
    invocation_contract: SkillInvocationContract | None = None
    result_contract: SkillResultContract | None = None
    #: ``read_only_actions``：不产生远端写副作用的动作名（如 list/result）。
    #: runtime 据此把这类调用登记为读操作，避免被未验证写门禁连带拦截；
    #: 动作值由 ``invocation_contract.action_field`` 指定的参数承载。
    read_only_actions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SkillPackage:
    root: Path
    manifest: SkillManifest
    instructions: str = ""
    instructions_truncated: bool = False

    @classmethod
    def load(cls, root: str | Path) -> SkillPackage:
        base = Path(root)
        skill_md = base / SKILL_FILE_NAME
        if not skill_md.is_file():
            raise SkillPackageError(f"missing {SKILL_FILE_NAME}")
        try:
            with skill_md.open("rb") as stream:
                raw = stream.read(MAX_INSTRUCTION_BYTES + 1)
        except OSError as exc:
            raise SkillPackageError(f"{SKILL_FILE_NAME} is not readable") from exc
        truncated = len(raw) > MAX_INSTRUCTION_BYTES
        try:
            text = raw[:MAX_INSTRUCTION_BYTES].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SkillPackageError(f"{SKILL_FILE_NAME} is not valid UTF-8") from exc
        frontmatter, body = _split_frontmatter(text)
        entrypoint = declared_entrypoint(base)
        frontmatter = dict(frontmatter)
        legacy_manifest = base / "muad.skill.json"
        if legacy_manifest.is_file():
            try:
                legacy = json.loads(legacy_manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise SkillPackageError("muad.skill.json must be valid UTF-8 JSON") from exc
            if isinstance(legacy, dict):
                if "platforms" not in frontmatter and "platforms" in legacy:
                    frontmatter["platforms"] = legacy["platforms"]
                if "version" not in frontmatter and "version" in legacy:
                    frontmatter["version"] = legacy["version"]
        manifest = _build_manifest(frontmatter)
        if manifest.result_contract is not None and entrypoint is None:
            raise SkillPackageError("result_contract requires a declared, existing entrypoint")
        return cls(
            root=base,
            manifest=manifest,
            instructions=body.strip(),
            instructions_truncated=truncated,
        )

    def scripts(self) -> tuple[Path, ...]:
        directory = self.root / SCRIPTS_DIR
        if not directory.is_dir():
            return ()
        return tuple(
            sorted(
                path for path in directory.iterdir() if path.is_file() and is_script_path(path)
            )
        )

    def resources(self) -> tuple[Path, ...]:
        found: list[Path] = []
        for name in RESOURCE_DIRS:
            directory = self.root / name
            if directory.is_dir():
                found.extend(path for path in directory.rglob("*") if path.is_file())
        return tuple(sorted(found))


def declared_entrypoint(root: Path) -> Path | None:
    """Validate the optional script manifest identically at import and execution."""
    manifest = root / "muad.skill.json"
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SkillPackageError("muad.skill.json must be valid UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise SkillPackageError("muad.skill.json must be an object")
    if data.get("runtime", "script") != "script":
        raise SkillPackageError("unsupported skill runtime")
    if "entrypoint" not in data:
        return None
    entrypoint = data["entrypoint"]
    resolved = resolve_entrypoint(root, entrypoint)
    if not resolved.is_file():
        # **声明了入口但文件不在 ⇒ 降级，而不是把整个包判死**（2026-10-03）。
        # 旧行为是直接抛 `SKILL_PACKAGE_INVALID`，于是一个同时带着**可用的** `scripts/main.py`
        # 和一份过时/写错的清单入口的包，会**从"能跑"整个变成不可用**——而清单过去是被忽略的。
        # 降级的安全性：候选脚本都在**同一个包内**、同一作者、同一信任域，回退不等于越权。
        # 但要**留痕**：静默忽略一个声明会掩盖作者的笔误，所以按 WARNING 记下两个路径。
        logger.warning(
            "skill_entrypoint_missing declared=%s root=%s action=fallback_to_search_order",
            entrypoint,
            root,
        )
        return None
    return resolved


def resolve_entrypoint(root: Path, entrypoint: object) -> Path:
    """Validate a package-relative script path before applying the caller's missing-file policy."""
    if not isinstance(entrypoint, str) or not entrypoint.strip():
        raise SkillPackageError("entrypoint must be a non-empty relative path")
    if "\x00" in entrypoint:
        # NUL 通不过下面任何一条检查，却会让 `(root / path).resolve()` 抛 **ValueError**
        # （`lstat: embedded null character in path`）。那不是 `SkillPackageError`，于是它
        # 以未捕获异常逸出：runtime 侧被兜底成 `COMMON_INTERNAL_ERROR`，Console 导入侧直接
        # 逸出成 500。错误码必须由这里给出（2026-10-03 review）。
        raise SkillPackageError("entrypoint must not contain null bytes")
    path = Path(entrypoint)
    if path.is_absolute() or ".." in path.parts or "\\" in entrypoint or re.match(r"^[A-Za-z]:", entrypoint):
        raise SkillPackageError("entrypoint escapes the skill package")
    resolved = (root / path).resolve()
    if root.resolve() not in resolved.parents:
        raise SkillPackageError("entrypoint escapes the skill package")
    if not is_script_path(path):
        raise SkillPackageError("unsupported entrypoint extension")
    return resolved


def _split_frontmatter(text: str) -> tuple[Mapping[str, Any], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != FRONTMATTER_FENCE:
        raise SkillPackageError(f"{SKILL_FILE_NAME} must start with YAML frontmatter")
    for index in range(1, len(lines)):
        if lines[index].strip() == FRONTMATTER_FENCE:
            frontmatter = _parse_yaml("\n".join(lines[1:index]))
            return frontmatter, "\n".join(lines[index + 1 :])
    raise SkillPackageError(f"{SKILL_FILE_NAME} frontmatter is not terminated")


def _parse_yaml(raw: str) -> Mapping[str, Any]:
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise SkillPackageError(f"{SKILL_FILE_NAME} frontmatter is not valid YAML") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SkillPackageError(f"{SKILL_FILE_NAME} frontmatter must be a mapping")
    return data


def _catalog_field(value: str, field: str, max_bytes: int) -> str:
    """目录条目字段必须是**单行且有界**——它们会被逐字插进系统提示的目录行。

    多行不是排版问题：`description: |` 后面跟一段任意文本，就等于让上传 SKILL.md 的人往
    **系统提示**里写一个"段落"，而系统提示落在压缩的受保护前缀里、任何层都不会动它。
    实测（2026-10-07）：多行 description 让装配出的提示里出现了伪造的 `## 新规则` 段。

    长度按 UTF-8 字节、边界为**严格大于**（同 `harness-skill` 的阈值规则）。
    """
    text = value.strip()
    if "\n" in text or "\r" in text:
        raise SkillPackageError(f"frontmatter '{field}' must be a single line")
    if len(text.encode("utf-8")) > max_bytes:
        raise SkillPackageError(f"frontmatter '{field}' must not exceed {max_bytes} UTF-8 bytes")
    return text


def _build_manifest(frontmatter: Mapping[str, Any]) -> SkillManifest:
    name = frontmatter.get("name")
    description = frontmatter.get("description")
    if not isinstance(name, str) or not name.strip():
        raise SkillPackageError("frontmatter requires a non-empty 'name'")
    if not isinstance(description, str) or not description.strip():
        raise SkillPackageError("frontmatter requires a non-empty 'description'")
    platform_label = frontmatter.get("platform_label")
    if platform_label is not None and not isinstance(platform_label, str):
        raise SkillPackageError("frontmatter 'platform_label' must be a string")
    platforms = frontmatter.get("platforms", [])
    if not isinstance(platforms, list) or any(
        not isinstance(key, str) or not key or key != key.strip() for key in platforms
    ):
        raise SkillPackageError("frontmatter 'platforms' must be a list of platform keys")
    version = frontmatter.get("version")
    if version is not None and (
        not isinstance(version, str) or not version.strip() or len(version.strip()) > 64
    ):
        raise SkillPackageError("'version' must be a non-empty string of at most 64 characters")
    raw_contract = frontmatter.get("invocation_contract")
    invocation_contract: SkillInvocationContract | None = None
    if raw_contract is not None:
        try:
            invocation_contract = SkillInvocationContract.model_validate(raw_contract)
        except ValidationError as exc:
            first = exc.errors()[0]
            location = ".".join(str(part) for part in first.get("loc", ()))
            message = str(first.get("msg", "invalid contract"))
            detail = f"{location}: {message}" if location else message
            raise SkillPackageError(
                f"frontmatter 'invocation_contract' is invalid: {detail}"
            ) from exc
    read_only_actions = _read_only_actions(frontmatter, invocation_contract)
    return SkillManifest(
        name=_catalog_field(name, "name", MAX_NAME_BYTES),
        description=_catalog_field(description, "description", MAX_DESCRIPTION_BYTES),
        execution=_execution_mode(frontmatter.get("execution")),
        platforms=tuple(dict.fromkeys(platforms)),
        version=None if version is None else version.strip(),
        platform_label=(
            None
            if platform_label is None
            else _catalog_field(platform_label, "platform_label", MAX_PLATFORM_LABEL_BYTES)
        ),
        invocation_contract=invocation_contract,
        result_contract=_read_result_contract(frontmatter),
        read_only_actions=read_only_actions,
    )


def _read_only_actions(
    frontmatter: Mapping[str, Any], invocation_contract: SkillInvocationContract | None
) -> tuple[str, ...]:
    """解析 ``read_only_actions``：动作名列表，必须配合调用契约声明（否则无法定位动作参数）。"""
    raw = frontmatter.get("read_only_actions", [])
    if not isinstance(raw, list) or any(
        not isinstance(action, str) or not action.strip() or action != action.strip()
        for action in raw
    ):
        raise SkillPackageError(
            "frontmatter 'read_only_actions' must be a list of action names"
        )
    actions = tuple(dict.fromkeys(action.lower() for action in raw))
    if actions and invocation_contract is None:
        raise SkillPackageError(
            "frontmatter 'read_only_actions' requires 'invocation_contract' "
            "to locate the action parameter"
        )
    return actions


def _read_result_contract(frontmatter: Mapping[str, Any]) -> SkillResultContract | None:
    if "result_contract" not in frontmatter:
        return None
    try:
        return SkillResultContract.model_validate(frontmatter["result_contract"])
    except ValidationError as exc:
        raise SkillPackageError("frontmatter 'result_contract' is invalid") from exc


def _execution_mode(value: Any) -> SkillExecutionMode:
    if value is None:
        return SkillExecutionMode.SYNC
    if not isinstance(value, str):
        raise SkillPackageError("frontmatter 'execution' must be a string")
    try:
        return SkillExecutionMode(value.strip().upper())
    except ValueError as exc:
        raise SkillPackageError(f"unsupported execution mode: {value}") from exc
