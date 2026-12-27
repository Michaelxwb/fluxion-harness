#!/usr/bin/env python3
"""发布前预检（B-304）：渲染正式清单，按 typed 容量配置校验资源与连接/FD/内存缓冲预算。

口径（design §3.7 配置契约与生效边界 / §4.1 部署与容量 / §4.2 发布与迁移）：
- **渲染正式清单**：优先 `kubectl kustomize deploy/k8s/base`（与 `kubectl apply -k` 同一条
  渲染路径）；kustomize 不可用时退回仓库自身的收集清单展开，且只接受无变换项的
  kustomization（表达不了的变换显式失败，绝不静默给出错误清单）。没被 kustomization
  收集的清单不生效，也不参与判定。
- **真实 typed 配置**：`tests/capacity/profile.py` 的 `resources`（requests/limits、进程/副本
  计数、PG/FD 预算）与 `SharedSettings` 启动预算；清单里的预算键必须等于 typed 值。
- **真实源码依赖图**：PG 每进程连接上限取自持库单元的真实 engine 工厂
  （`pool_size + max_overflow`），不是按未接线的环境键声称。
- **阻断发布**：资源声明/总连接/FD/内存缓冲/排空/迁移任一违规 → 非零退出。
- **不接触凭据**：只报告预算数字与单元名；不连库、不读 Secret 值，输出不含 DSN/密钥。

用法（发布流程见 deploy/k8s/README.md）：

    uv run python scripts/check_agent_capacity_deployment.py [--base deploy/k8s/base] [--profile <path>]

退出码：0 全部通过；1 存在阻断发布的违规；2 渲染/配置读取失败（预检无法给出结论）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from decimal import Decimal
from math import isfinite
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    # `tests.capacity.profile` 是 typed 容量 profile 的唯一实现（TASK-105），预检直接消费它。
    sys.path.insert(0, str(ROOT))

# ruff: noqa: E402 —— 下面的导入必须在上面的 sys.path 前置之后（其余规则照常生效）。
try:
    # 三个应用包未提供 py.typed（与 aibot/openpyxl 同一口径：显式忽略未类型化依赖）。
    import muad_agent_runtime.infrastructure.db as runtime_db  # type: ignore[import-untyped, unused-ignore]
    import muad_agent_worker.infrastructure.db as worker_db  # type: ignore[import-untyped, unused-ignore]
    import muad_console_platform.infrastructure.db as console_db  # type: ignore[import-untyped, unused-ignore]
    from muad_api.metrics import MULTIPROC_ENV
    from muad_common import SharedSettings
    from muad_im_connector.settings import ConnectorSettings  # type: ignore[import-untyped, unused-ignore]
    from sqlalchemy.ext.asyncio import AsyncEngine
    from sqlalchemy.pool import QueuePool

    from tests.capacity.profile import (
        SLOT_KEYS,
        CapacityProfile,
        HardwareSpec,
        ProfileError,
        ResourceProfile,
        load_profile,
    )
except ModuleNotFoundError as exc:
    # 用错解释器时给出可执行的提示，而不是让调用方对着一串 traceback 猜。
    print(
        "预检必须在项目环境里运行：uv run python scripts/check_agent_capacity_deployment.py"
        f"（当前解释器缺依赖 {exc.name!r}）",
        file=sys.stderr,
    )
    raise SystemExit(2) from None

#: 四个核心逻辑业务单元（harness-arch#RULE-arch-001）；单元集合由 profile 声明，可+connector/+console-web。
DEPLOY_UNITS = ("console-platform", "agent-runtime", "agent-worker", "im-gateway")
LIVE_KINDS = "deployments,pods,hpa,configmaps,pvc,services,pdb"
#: 持库单元（Gateway/Connector 不持库）：PG 总连接按它们求和。
DB_UNITS = ("console-platform", "agent-runtime", "agent-worker")
#: 每单元 DB 池的清单键（允许按单元覆盖全局 typed 池；env 名与 SQLAlchemy 接线同源）。
AGENT_DB_KEYS = ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT_SEC")
CONSOLE_DB_KEYS = tuple(f"CONSOLE_{key}" for key in AGENT_DB_KEYS)
DB_KEYS = AGENT_DB_KEYS + CONSOLE_DB_KEYS
#: Runtime 每进程准入闸门的上界（代码常量 `run_service.ADMISSION_CONCURRENCY_LIMIT` 的
#: 预检侧同值；`test_capacity_webchat_deployment_preflight` 断言两者一致，避免各写一份漂移）。
RUNTIME_ADMISSION_CONCURRENCY_LIMIT = 64
#: Connector 租约下界（`ConnectorSettings` 校验：TTL ≥ 5 秒且 renew < TTL/2）。
CONNECTOR_MIN_LEASE_TTL_SEC = 5
#: 进程级 SSE 缓冲的持有单元 → 入站订阅上限的 typed 字段（服务端长连接占 FD 与内存缓冲）。
SSE_BUFFER_UNITS: Mapping[str, str] = {
    "im-gateway": "gateway_max_sse_subscribers",
    "agent-runtime": "runtime_max_sse_subscribers",
}
#: 持库单元的 engine 工厂：PG 每进程连接上限的唯一事实来源。
ENGINE_FACTORIES: Mapping[str, Callable[[SharedSettings], AsyncEngine]] = {
    "console-platform": console_db.build_engine,
    "agent-runtime": runtime_db.build_engine,
    "agent-worker": worker_db.build_engine,
}

#: 渲染器（`kubectl kustomize` 与 `kubectl apply -k` 同源）。
KUSTOMIZE_BIN = "kubectl"
#: 收集展开只认这些键；其余键（patches/namePrefix/...）表达不了 ⇒ 显式失败。
COLLECTION_KEYS = frozenset({"apiVersion", "kind", "metadata", "resources"})

#: 终止宽限起始值（design §3.7）：readiness 先停新受理/领取，再有界排空。
TERMINATION_GRACE_SEC = 60
#: PG 预算里给维护/迁移留的最小余量（§3.7「另留维护/迁移保留量」）。
PG_MAINTENANCE_RESERVE = 1
#: SSE 总缓冲最多占进程内存上限的比例：缓冲不能占满内存上限（发布闸门，起始值）。
SSE_BUFFER_MEMORY_SHARE_MAX = 0.5
#: engine 工厂的 typed 必填校验需要 DSN；预检只读池参数、不建立连接（AsyncEngine 惰性建池），
#: 调用方未提供 DATABASE_URL 时用无凭据的不可达占位 DSN。
PLACEHOLDER_DSN = "postgresql+asyncpg://127.0.0.1:1/preflight"

DEFAULT_BASE = ROOT / "deploy/k8s/base"
DEFAULT_PROFILE = ROOT / "tests/capacity/profiles/agent-capacity-webchat.example.yml"

_POOL_KEY = re.compile(r"[A-Z]+_HTTP_MAX_CONNECTIONS")
_LITERAL_NUMBER = re.compile(r"[0-9]+(\.[0-9]+)?")


class PreflightError(RuntimeError):
    """预检无法给出结论（渲染失败/清单结构不完整/typed 配置不可读）：阻断发布。"""


@dataclass(frozen=True, slots=True)
class Violation:
    """一项阻断发布的违规：`check` 是稳定的检查 ID，`message` 必须可执行。"""

    check: str
    message: str


@dataclass(frozen=True, slots=True)
class DeploymentView:
    """渲染后的一个部署单元事实：容器、基线副本与真实副本上界（有 HPA 时取 HPA）。"""

    name: str
    replicas: int
    max_replicas: int
    container: Mapping[str, Any]
    pod_spec: Mapping[str, Any]
    shared_config: Mapping[str, str] = dataclass_field(default_factory=dict)

    def env(self) -> dict[str, Mapping[str, Any]]:
        return {str(item["name"]): item for item in self.container.get("env", [])}

    def effective(self) -> dict[str, str]:
        values = dict(self.shared_config)
        for key, item in self.env().items():
            if "value" in item:
                values[key] = str(item["value"])
            else:
                values.pop(key, None)
        return values

    def env_value(self, key: str) -> str:
        item = self.env().get(key)
        if item is None and key in self.shared_config:
            return self.shared_config[key]
        if item is None or "value" not in item:
            raise PreflightError(f"{self.name}: 缺字面量预算键 {key}（生产清单必须列出有效值）")
        return str(item["value"])


@dataclass(frozen=True, slots=True)
class PreflightReport:
    """一次预检的完整结果：渲染来源、渲染集合、违规与可核对的预算数字。"""

    renderer: str
    documents: tuple[Mapping[str, Any], ...]
    units: tuple[DeploymentView, ...]
    violations: tuple[Violation, ...]
    summary: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.violations


# --------------------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------------------


def _documents_from(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PreflightError(f"无法读取清单 {path}：{exc}") from exc
    try:
        return [doc for doc in yaml.safe_load_all(text) if isinstance(doc, dict)]
    except yaml.YAMLError:
        # 不链接原始异常：PyYAML 的报错会带出源码片段（清单可能含内部内容）。
        raise PreflightError(f"清单 YAML 解析失败：{path}（不回带原文）") from None


def _kustomization_document(base_dir: Path) -> Mapping[str, Any]:
    path = base_dir / "kustomization.yaml"
    if not path.is_file():
        raise PreflightError(f"{path} 不存在：没有清单入口，无法渲染")
    matches = [doc for doc in _documents_from(path) if doc.get("kind") == "Kustomization"]
    if len(matches) != 1:
        raise PreflightError(f"{path} 应有且仅有一个 Kustomization，实际 {len(matches)}")
    return matches[0]


def render_by_collection(base_dir: Path) -> list[dict[str, Any]]:
    """按 kustomization 的收集清单展开渲染；表达不了的变换项显式失败（不静默给错清单）。"""
    kustomization = _kustomization_document(base_dir)
    unsupported = sorted(set(kustomization) - COLLECTION_KEYS)
    if unsupported:
        raise PreflightError(
            f"{base_dir / 'kustomization.yaml'} 含收集展开无法表达的键 {unsupported}："
            f"安装 {KUSTOMIZE_BIN}（内置 kustomize）后重跑，或去掉这些变换项"
        )
    resources = kustomization.get("resources")
    if not isinstance(resources, list) or not resources:
        raise PreflightError("kustomization.resources 必须是非空列表（渲染集合由收集清单决定）")
    documents: list[dict[str, Any]] = []
    for entry in resources:
        path = base_dir / str(entry)
        if path.is_dir():
            documents.extend(render_by_collection(path))
            continue
        if not path.is_file():
            raise PreflightError(f"kustomization 收集了不存在的清单：{entry}")
        documents.extend(_documents_from(path))
    return documents


def render_manifests(base_dir: Path) -> tuple[str, list[dict[str, Any]]]:
    """渲染正式清单：优先真实 kustomize（与 `kubectl apply -k` 同路径），否则收集展开。"""
    if shutil.which(KUSTOMIZE_BIN) is None:
        return "collection", render_by_collection(base_dir)
    try:
        completed = subprocess.run(
            [KUSTOMIZE_BIN, "kustomize", str(base_dir)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PreflightError(f"无法执行 {KUSTOMIZE_BIN} kustomize：{exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip().splitlines()[:3]
        raise PreflightError(
            f"kustomize 渲染失败（{KUSTOMIZE_BIN} kustomize {base_dir}，退出码 "
            f"{completed.returncode}）：{' / '.join(detail)}"
        )
    documents = [doc for doc in yaml.safe_load_all(completed.stdout) if isinstance(doc, dict)]
    if not documents:
        raise PreflightError("kustomize 渲染结果为空：清单入口可能配置错误")
    return "kubectl kustomize", documents


# --------------------------------------------------------------------------------------
# 渲染集合 → 部署单元事实
# --------------------------------------------------------------------------------------


def _named(documents: Sequence[Mapping[str, Any]], kind: str, name: str) -> Mapping[str, Any]:
    matches = [
        doc for doc in documents if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name
    ]
    if len(matches) != 1:
        raise PreflightError(f"渲染集合里 {kind}/{name} 应有且仅有一份，实际 {len(matches)}")
    return matches[0]


def _hpa_for(documents: Sequence[Mapping[str, Any]], unit: str) -> Mapping[str, Any] | None:
    matches = [
        doc
        for doc in documents
        if doc.get("kind") == "HorizontalPodAutoscaler"
        and doc.get("spec", {}).get("scaleTargetRef", {}).get("name") == f"muad-{unit}"
    ]
    if len(matches) > 1:
        raise PreflightError(f"{unit}: 重复声明 HPA（副本上界不唯一）")
    return matches[0] if matches else None


def _hpa_bounds(
    documents: Sequence[Mapping[str, Any]], units: Sequence[str]
) -> dict[str, int]:
    bounds: dict[str, int] = {}
    for unit in units:
        hpa = _hpa_for(documents, unit)
        if hpa is None:
            continue
        max_replicas = hpa["spec"].get("maxReplicas")
        if not isinstance(max_replicas, int) or isinstance(max_replicas, bool) or max_replicas < 1:
            raise PreflightError(f"{unit}: HPA 的 maxReplicas 必须是正整数")
        bounds[unit] = max_replicas
    return bounds


def _shared_config(
    documents: Sequence[Mapping[str, Any]], container: Mapping[str, Any]
) -> dict[str, str]:
    """按 envFrom 声明顺序提取配置，后面的 ConfigMap 覆盖同名键。"""
    result: dict[str, str] = {}
    for source in container.get("envFrom", []):
        ref = source.get("configMapRef")
        if ref is None:
            continue
        data = _named(documents, "ConfigMap", ref["name"]).get("data", {})
        for key, value in data.items():
            name = source.get("prefix", "") + key
            result[name] = value
    return result


def build_units(
    documents: Sequence[Mapping[str, Any]], units: Sequence[str]
) -> tuple[DeploymentView, ...]:
    """从渲染集合取 profile 声明的部署单元：单容器、基线副本与真实副本上界（有 HPA 取 HPA）。"""
    hpa_bounds = _hpa_bounds(documents, units)
    views: list[DeploymentView] = []
    for name in units:
        deployment = _named(documents, "Deployment", f"muad-{name}")
        try:
            pod_spec = deployment["spec"]["template"]["spec"]
        except (KeyError, TypeError) as exc:
            raise PreflightError(f"{name}: Deployment 清单结构不完整（缺 spec.template.spec）") from exc
        containers = pod_spec.get("containers")
        if not isinstance(containers, list) or len(containers) != 1:
            raise PreflightError(f"{name}: 预期单容器（多进程共享预算的前提）")
        replicas = deployment["spec"].get("replicas")
        if not isinstance(replicas, int) or isinstance(replicas, bool) or replicas < 1:
            raise PreflightError(f"{name}: 基线副本数必须是正整数")
        views.append(
            DeploymentView(
                name=name,
                replicas=replicas,
                max_replicas=hpa_bounds.get(name, replicas),
                container=containers[0],
                pod_spec=pod_spec,
                shared_config=_shared_config(documents, containers[0]),
            )
        )
    return tuple(views)


# --------------------------------------------------------------------------------------
# 检查：结构 / 资源声明 / 清单与 typed 一致
# --------------------------------------------------------------------------------------


def check_shape(
    units: Sequence[DeploymentView],
    documents: Sequence[Mapping[str, Any]],
    resources: ResourceProfile,
) -> list[Violation]:
    violations: list[Violation] = []
    expected = {f"muad-{name}" for name in _targets(resources)}
    for kind in ("Deployment", "Service"):
        actual = [d.get("metadata", {}).get("name") for d in documents if d.get("kind") == kind]
        if set(actual) != expected or len(actual) != len(expected):
            violations.append(Violation("shape", f"{kind} 必须恰好等于 profile 声明单元和入口"))
    for name, count in _targets(resources).items():
        deployment = _named(documents, "Deployment", f"muad-{name}")
        if deployment.get("spec", {}).get("replicas") != count:
            violations.append(Violation("shape", f"{name} 基线副本必须为 {count}"))
        if not _valid_hpa(documents, name, resources):
            violations.append(Violation("shape", f"{name} HPA 与 profile 固定目标或上界不符"))
    for unit in units:
        args = [*unit.container.get("command", []), *unit.container.get("args", [])]
        workers = unit.effective().get("WEB_CONCURRENCY", "1")
        if "--workers" in args:
            workers = (args + [""])[args.index("--workers") + 1]
        if str(workers) != str(resources.process_counts[unit.name]):
            violations.append(Violation("shape", f"{unit.name} 进程数与 profile 不一致"))
        if unit.name in SLOT_KEYS:
            key = SLOT_KEYS[unit.name]
            if unit.effective().get(key) != str(resources.slots_per_process[unit.name]):
                violations.append(Violation("shape", f"{unit.name} {key} 与 profile 不一致"))
    return violations


def _targets(resources: ResourceProfile) -> dict[str, int]:
    targets = dict(resources.replica_counts)
    if resources.nginx_replicas:
        targets["nginx"] = resources.nginx_replicas
    return targets


def _valid_hpa(documents: Sequence[Mapping[str, Any]], unit: str, resources: ResourceProfile) -> bool:
    hpa = _hpa_for(documents, unit)
    if unit not in SLOT_KEYS:
        return hpa is None and resources.replica_counts.get(unit) == resources.max_replica_counts.get(unit)
    if not hpa:
        return False
    spec = hpa["spec"]
    return bool(spec["scaleTargetRef"].get("kind", "Deployment") == "Deployment"
            and spec.get("minReplicas") == resources.replica_counts[unit]
            and spec.get("maxReplicas") == resources.max_replica_counts[unit])


def check_mounts(units: Sequence[DeploymentView], documents: Sequence[Mapping[str, Any]]) -> list[Violation]:
    failures: list[Violation] = []
    claims: dict[str, str] = {}
    for unit in units:
        if unit.name not in DEPLOY_UNITS:
            continue
        volumes = {v["name"]: v for v in unit.pod_spec.get("volumes", [])}
        mounts = {v["name"]: v for v in unit.container.get("volumeMounts", [])}
        if unit.name == "console-platform":
            directory = unit.effective().get(MULTIPROC_ENV)
            if not directory or not any(
                mount.get("mountPath") == directory and not mount.get("readOnly")
                and "emptyDir" in volumes.get(name, {}) for name, mount in mounts.items()
            ):
                failures.append(Violation("storage", f"Console {MULTIPROC_ENV} 要求可写的 Pod 独立 emptyDir"))
        if unit.name in SLOT_KEYS and ("emptyDir" not in volumes.get("skill-cache", {})
                                      or "skill-cache" not in mounts):
            failures.append(Violation("storage", f"{unit.name} 必须使用本地 Skill 缓存"))
        for key in (("artifacts",) if unit.name == "im-gateway" else ("artifacts", "workspaces")):
            claim = volumes.get(key, {}).get("persistentVolumeClaim", {}).get("claimName")
            mount = mounts.get(key, {})
            if not claim or claims.setdefault(key, claim) != claim or not mount or mount.get("readOnly"):
                failures.append(Violation("storage", f"{unit.name} 缺少同一可写的 {key} 卷"))
                continue
            pvc = _named(documents, "PersistentVolumeClaim", claim)
            if ("ReadWriteMany" not in pvc["spec"]["accessModes"]
                    or "status" in pvc and pvc["status"].get("phase") != "Bound"):
                failures.append(Violation("storage", f"{unit.name} {key} 必须是可用的 RWX 卷"))
    return failures


def _cpu_millicores(value: object) -> int:
    if not isinstance(value, str) or not value:
        raise PreflightError(f"CPU 数量必须是字符串，收到 {value!r}")
    if value.endswith("m"):
        digits = value[:-1]
        if not digits.isdigit():
            raise PreflightError(f"CPU 数量 {value!r} 的数值部分必须是整数毫核")
        return int(digits)
    try:
        millicores = Decimal(value) * 1000
    except ArithmeticError as exc:
        raise PreflightError(f"CPU 数量 {value!r} 不是合法数量") from exc
    if millicores != millicores.to_integral_value():
        raise PreflightError(f"CPU 数量 {value!r} 不是整毫核")
    return int(millicores)


def _memory_mebibytes(value: object) -> int:
    if not isinstance(value, str) or not value:
        raise PreflightError(f"内存数量必须是字符串，收到 {value!r}")
    for suffix, factor in (("Mi", 1), ("Gi", 1024)):
        if value.endswith(suffix):
            digits = value[: -len(suffix)]
            if not digits.isdigit():
                raise PreflightError(f"内存数量 {value!r} 的数值部分必须是整数")
            return int(digits) * factor
    raise PreflightError(f"内存数量 {value!r} 必须带 Mi/Gi 后缀")


def _hardware_from_manifest(container: Mapping[str, Any]) -> HardwareSpec:
    declared = container.get("resources")
    if not isinstance(declared, Mapping):
        raise PreflightError("缺 resources（requests/limits 必须显式声明）")
    requests, limits = declared.get("requests"), declared.get("limits")
    if not isinstance(requests, Mapping) or not isinstance(limits, Mapping):
        raise PreflightError("缺显式 requests/limits（生产资源声明必填）")
    return HardwareSpec(
        cpu_request_millicores=_cpu_millicores(requests.get("cpu")),
        cpu_limit_millicores=_cpu_millicores(limits.get("cpu")),
        memory_request_mb=_memory_mebibytes(requests.get("memory")),
        memory_limit_mb=_memory_mebibytes(limits.get("memory")),
    )


def check_resource_declarations(
    units: Sequence[DeploymentView], resources: ResourceProfile
) -> list[Violation]:
    """渲染清单的 requests/limits 必须与 typed `resources.hardware` 一致。"""
    violations: list[Violation] = []
    for unit in units:
        hardware = resources.hardware[unit.name]
        try:
            actual = _hardware_from_manifest(unit.container)
        except PreflightError as exc:
            violations.append(Violation("resources", f"{unit.name}: {exc}"))
            continue
        if actual != hardware:
            violations.append(
                Violation(
                    "resources",
                    f"{unit.name}: 渲染清单 requests/limits={actual} 与容量 profile 的 "
                    f"resources.hardware.{unit.name}={hardware} 不一致 —— 发布前同步两者",
                )
            )
    return violations


def _literal_number(label: str, key: str, raw: object) -> float:
    if not isinstance(raw, str) or _LITERAL_NUMBER.fullmatch(raw) is None:
        raise PreflightError(f"{label}.{key} 必须是字面数字：{raw!r}")
    value = float(raw)
    if not isfinite(value):
        raise PreflightError(f"{label}.{key} 必须是有限数字")
    return value


def _typed_values(unit: str | None, settings: SharedSettings) -> dict[str, object]:
    """本单元真正消费的 typed 字段 → 默认值。

    Connector 有自己的 `ConnectorSettings`（lease 节拍/流上限）：把它的字段并入该单元的
    白名单，否则租约/上限这类真实生效的键会被误判成"不写不生效的键"。
    """
    values: dict[str, object] = {
        name: getattr(settings, name) for name in SharedSettings.model_fields
    }
    if unit == "console-platform":
        # MetricsRegistry 直接读取环境变量，对应路径和存储类型由 check_mounts 核验。
        values[MULTIPROC_ENV.lower()] = None
    if unit == "connector":
        connector = ConnectorSettings(_env_file=None)  # type: ignore[call-arg]
        values.update(
            {name: getattr(connector, name) for name in ConnectorSettings.model_fields}
        )
    return values


def _check_budget_map(
    label: str, values: Mapping[str, Any], declared_fields: Mapping[str, object]
) -> list[Violation]:
    violations: list[Violation] = []
    for key in sorted(values):
        field = key.lower()
        if field not in declared_fields:
            violations.append(
                Violation(
                    "typed-config",
                    f"{label}.{key} 不是本单元的 typed 字段（不写不生效的键）",
                )
            )
            continue
        # PG 池支持按组独立调参，按实际声明校验范围及总量。
        if key in DB_KEYS or key in SLOT_KEYS.values():
            continue
        declared = declared_fields[field]
        if isinstance(declared, bool) or not isinstance(declared, (int, float)):
            continue  # 字符串键（URL/目录/租户）由应用解析，预检只核预算数字
        try:
            number = _literal_number(label, key, values[key])
        except PreflightError as exc:
            violations.append(Violation("typed-config", str(exc)))
            continue
        if number != float(declared):
            violations.append(
                Violation(
                    "typed-config",
                    f"{label}.{key}={values[key]!r} 与 typed 设置 {field}={declared} 不一致 —— "
                    "改默认要同步清单（清单值必须等于 typed 值）",
                )
            )
    return violations


def check_manifest_typed_consistency(
    documents: Sequence[Mapping[str, Any]], settings: SharedSettings
) -> list[Violation]:
    """清单预算键必须是 typed 字段且值一致：否则预算核算基于错误数字。"""
    violations: list[Violation] = []
    for document in documents:
        kind = document.get("kind")
        name = document.get("metadata", {}).get("name")
        if kind == "ConfigMap":
            data = document.get("data")
            if isinstance(data, Mapping):
                violations.extend(
                    _check_budget_map(f"ConfigMap/{name}", data, _typed_values(None, settings))
                )
        elif kind == "Deployment":
            containers = (
                document.get("spec", {}).get("template", {}).get("spec", {}).get("containers")
            )
            if not isinstance(containers, list) or not containers:
                raise PreflightError(f"Deployment/{name}: 清单结构不完整（缺 containers）")
            literals = {
                str(item["name"]): item["value"]
                for item in containers[0].get("env", [])
                if "value" in item
            }
            unit = str(name).removeprefix("muad-")
            violations.extend(
                _check_budget_map(f"Deployment/{name}", literals, _typed_values(unit, settings))
            )
    return violations


# --------------------------------------------------------------------------------------
# 检查：总连接 / FD / 内存缓冲 / 下游扇入
# --------------------------------------------------------------------------------------


def _literal_int(label: str, raw: object) -> int:
    if not isinstance(raw, str) or not raw.isdigit():
        raise PreflightError(f"{label} 必须是字面非负整数：{raw!r}")
    return int(raw)


def _db_keys(unit: DeploymentView) -> tuple[str, ...]:
    return CONSOLE_DB_KEYS if unit.name == "console-platform" else AGENT_DB_KEYS


def _pool_overrides(unit: DeploymentView) -> dict[str, int | float]:
    """Deployment.env 优先于 envFrom；只接受可离线核实的数值。"""
    env = unit.env()
    overrides: dict[str, int | float] = {}
    for key in _db_keys(unit):
        if key not in env and key not in unit.shared_config:
            continue
        raw = env[key].get("value") if key in env else unit.shared_config[key]
        if key.endswith("TIMEOUT_SEC"):
            value: int | float = _literal_number(unit.name, key, raw)
        else:
            value = _literal_int(f"{unit.name}.{key}", raw)
        if value == 0 and not key.endswith("MAX_OVERFLOW"):
            raise PreflightError(f"{unit.name}.{key} 必须大于 0")
        overrides[key.lower()] = value
    return overrides


def _effective_pool(
    unit: DeploymentView, pg_per_process: Mapping[str, int], settings: SharedSettings
) -> tuple[int, int]:
    """无逐容器覆盖时，使用已载入 ConfigMap 的真实引擎上限。"""
    if not set(_db_keys(unit)).intersection(unit.env()):
        if unit.name not in pg_per_process:
            raise PreflightError(f"{unit.name}: 缺真实 engine 池上限（预检无法核算 PG 总连接）")
        return pg_per_process[unit.name], 0
    values = settings.model_copy(update=_pool_overrides(unit))
    if unit.name == "console-platform":
        return values.console_db_pool_size, values.console_db_max_overflow
    return values.db_pool_size, values.db_max_overflow


def _pg_per_unit(
    units: Sequence[DeploymentView],
    resources: ResourceProfile,
    pg_per_process: Mapping[str, int],
    settings: SharedSettings,
) -> dict[str, tuple[int, int, int]]:
    """持库单元 → (进程数, 最大副本数, 每进程 pool+overflow)。"""
    per_unit: dict[str, tuple[int, int, int]] = {}
    for unit in units:
        if unit.name not in DB_UNITS:
            continue
        pool, overflow = _effective_pool(unit, pg_per_process, settings)
        per_unit[unit.name] = (
            resources.process_counts[unit.name],
            unit.max_replicas,
            pool + overflow,
        )
    return per_unit


def _pg_total(
    units: Sequence[DeploymentView],
    resources: ResourceProfile,
    pg_per_process: Mapping[str, int],
    settings: SharedSettings,
) -> int:
    """PG 总连接 = Σ 进程数 × 最大副本数 × (pool + overflow)（清单覆盖优先，否则真实 engine）。"""
    return sum(
        processes * replicas * per_process
        for processes, replicas, per_process in _pg_per_unit(
            units, resources, pg_per_process, settings
        ).values()
    )


def check_pg_budget(
    units: Sequence[DeploymentView],
    resources: ResourceProfile,
    pg_per_process: Mapping[str, int],
    settings: SharedSettings,
) -> list[Violation]:
    """最大副本下 PG 总连接必须留维护/迁移余量并落在 typed `pg_connection_budget` 内。"""
    per_unit = _pg_per_unit(units, resources, pg_per_process, settings)
    total = sum(processes * replicas * per_process for processes, replicas, per_process in per_unit.values())
    budget = resources.pg_connection_budget
    if total + PG_MAINTENANCE_RESERVE > budget:
        details = ", ".join(
            f"{name}={processes}进程×{replicas}副本×{per_process}={processes * replicas * per_process}"
            for name, (processes, replicas, per_process) in per_unit.items()
        )
        return [
            Violation(
                "pg-budget",
                f"最大副本下 PG 总连接 {total} + 维护余量 {PG_MAINTENANCE_RESERVE} 超出 "
                f"pg_connection_budget={budget} —— 明细 {details}；提高预算或降低副本数/池上限"
                "（进程×副本×(pool+overflow)）",
            )
        ]
    return []


def _db_gate(unit: DeploymentView, settings: SharedSettings, capacity: int) -> int:
    """本单元 DB 池必须覆盖的并发闸门（每单元各自的事实，不再共用一个全局数）。

    - Runtime：准入闸门 `min(ADMISSION_CONCURRENCY_LIMIT, pool+overflow)` 与 SSE 打开段闸门
      （`pool+overflow-1`）都由池推导，闸门不能超过池；
    - Worker：执行槽 `worker_execution_concurrency` 的每次 claim/写库都要占连接；
    - Console：请求级会话（1 条即够）。
    """
    if unit.name == "agent-runtime":
        return min(RUNTIME_ADMISSION_CONCURRENCY_LIMIT, capacity)
    if unit.name == "agent-worker":
        return settings.worker_execution_concurrency
    return 1


def check_db_pools(
    units: Sequence[DeploymentView],
    settings: SharedSettings,
    pg_per_process: Mapping[str, int],
) -> list[Violation]:
    """每单元 DB 池：只在持库单元声明；`pool+overflow ≥ gate`。"""
    violations: list[Violation] = []
    for unit in units:
        declared = [key for key in DB_KEYS if key in unit.env()]
        if unit.name not in DB_UNITS:
            if declared:
                violations.append(
                    Violation(
                        "db-pool",
                        f"{unit.name}: 不持库，却声明了 {declared}（不写不生效的键）",
                    )
                )
            continue
        unused = sorted(set(declared).difference(_db_keys(unit)))
        if unused:
            violations.append(Violation("db-pool", f"{unit.name}: 未使用的连接池参数 {unused}"))
        try:
            pool, overflow = _effective_pool(unit, pg_per_process, settings)
        except PreflightError as exc:
            violations.append(Violation("db-pool", f"{unit.name}: {exc}"))
            continue
        capacity = pool + overflow
        gate = _db_gate(unit, settings, capacity)
        if capacity < gate or gate < 1:
            violations.append(
                Violation(
                    "db-pool",
                    f"{unit.name}: pool+overflow={pool}+{overflow}={capacity} "
                    f"小于本单元并发闸门 {gate} —— 超出闸门的请求会堆在连接池里排队到超时",
                )
            )
    return violations


def _connector_lease_floor(unit: DeploymentView) -> list[Violation]:
    """Connector 的 lease 节拍必须显式且满足 TTL ≥ 5 秒、renew < TTL/2（否则会互相抢连接）。"""
    env = unit.env()

    def number(key: str) -> float | None:
        item = env.get(key)
        if item is None or "value" not in item:
            return None
        raw = str(item["value"])
        try:
            return float(raw)
        except ValueError:
            return None

    ttl = number("CONNECTOR_LEASE_TTL_SEC")
    renew = number("CONNECTOR_LEASE_RENEW_SEC")
    if ttl is None or renew is None or ttl < CONNECTOR_MIN_LEASE_TTL_SEC or renew >= ttl / 2:
        return [
            Violation(
                "connector-lease",
                f"connector: CONNECTOR_LEASE_TTL_SEC/CONNECTOR_LEASE_RENEW_SEC 必须显式声明"
                f"（TTL ≥ {CONNECTOR_MIN_LEASE_TTL_SEC} 秒、renew < TTL/2），"
                f"实际 ttl={ttl!r} renew={renew!r}",
            )
        ]
    return []


def check_connector(
    units: Sequence[DeploymentView], documents: Sequence[Mapping[str, Any]]
) -> list[Violation]:
    """Connector：PDB + lease 节拍；它没有公开入口（Ingress 不得指向它）。"""
    connector = next((unit for unit in units if unit.name == "connector"), None)
    if connector is None:
        return []
    violations: list[Violation] = []
    pdbs = [
        doc
        for doc in documents
        if doc.get("kind") == "PodDisruptionBudget"
        and doc.get("metadata", {}).get("name") == "muad-connector"
    ]
    if len(pdbs) != 1:
        violations.append(
            Violation(
                "connector-pdb",
                "connector: 渲染集合里必须有唯一 PodDisruptionBudget/muad-connector"
                "（有状态 bot 连接迁移要有显式中断预算）",
            )
        )
    else:
        spec = pdbs[0].get("spec", {})
        if spec.get("maxUnavailable") in (None, 0) and spec.get("minAvailable") in (None, 0):
            violations.append(
                Violation(
                    "connector-pdb",
                    "connector: PDB 必须允许一次有界中断（maxUnavailable ≥ 1 或 minAvailable ≥ 1）",
                )
            )
    violations.extend(_connector_lease_floor(connector))
    ingress_backends = {
        str(((entry.get("backend") or {}).get("service") or {}).get("name"))
        for document in documents
        if document.get("kind") == "Ingress"
        for rule in (document.get("spec", {}).get("rules") or [])
        for entry in ((rule.get("http") or {}).get("paths") or [])
    }
    if "muad-connector" in ingress_backends:
        violations.append(
            Violation(
                "connector-edge",
                "connector: 不得有公开入口（Ingress 指向 muad-connector = 把有状态连接暴露到边缘）",
            )
        )
    return violations


def _pool_keys(unit: DeploymentView) -> list[str]:
    return sorted(key for key in unit.env() if _POOL_KEY.fullmatch(key) is not None)


def _fd_totals(
    units: Sequence[DeploymentView],
    resources: ResourceProfile,
    settings: SharedSettings,
    pg_per_process: Mapping[str, int],
) -> dict[str, tuple[int, int]]:
    """每 Pod FD = 进程数 × (出站池 + PG + Redis + 入站订阅)；返回 (每 Pod, 每进程)。

    多 worker 时 nofile 按进程计、但 Pod 的资源声明按整个 Pod 核算：预算必须乘 `process_counts`。
    """
    totals: dict[str, tuple[int, int]] = {}
    for unit in units:
        outbound = sum(int(unit.env_value(key)) for key in _pool_keys(unit))
        pg = sum(_effective_pool(unit, pg_per_process, settings)) if unit.name in DB_UNITS else 0
        inbound = 0
        if unit.name in SSE_BUFFER_UNITS:
            inbound = int(getattr(settings, SSE_BUFFER_UNITS[unit.name]))
        per_process = outbound + pg + int(settings.redis_max_connections) + inbound
        totals[unit.name] = (
            resources.process_counts[unit.name] * per_process,
            per_process,
        )
    return totals


def check_fd_budget(
    units: Sequence[DeploymentView],
    resources: ResourceProfile,
    settings: SharedSettings,
    pg_per_process: Mapping[str, int],
) -> list[Violation]:
    """每 Pod（进程数 × 每进程）FD 预算必须落在 typed `fd_budget` 内。"""
    totals = _fd_totals(units, resources, settings, pg_per_process)
    budget = resources.fd_budget
    return [
        Violation(
            "fd-budget",
            f"{unit.name}: 每 Pod FD 上限 {totals[unit.name][0]}"
            f"（{resources.process_counts[unit.name]} 进程 × {totals[unit.name][1]}）"
            f"超出 fd_budget={budget}（出站池+PG+Redis+入站订阅；把变量写大不算容量足够）"
            "—— 降低池/订阅上限或提高预算",
        )
        for unit in units
        if totals[unit.name][0] > budget
    ]


def check_memory_buffers(
    units: Sequence[DeploymentView], resources: ResourceProfile, settings: SharedSettings
) -> list[Violation]:
    """进程级 SSE 总缓冲必须受 typed 内存上限约束（不超过其约定份额）。"""
    violations: list[Violation] = []
    per_process_buffer = int(settings.sse_total_buffer_bytes)
    for unit in units:
        if unit.name not in SSE_BUFFER_UNITS:
            continue
        buffer_bytes = resources.process_counts[unit.name] * per_process_buffer
        limit_bytes = resources.hardware[unit.name].memory_limit_mb * 1024 * 1024
        if buffer_bytes > limit_bytes * SSE_BUFFER_MEMORY_SHARE_MAX:
            violations.append(
                Violation(
                    "memory-buffer",
                    f"{unit.name}: Pod 内 SSE 总缓冲 {buffer_bytes} 字节"
                    f"（{resources.process_counts[unit.name]} 进程 × 每进程预算）超过 typed 内存上限 "
                    f"{limit_bytes} 字节的 {SSE_BUFFER_MEMORY_SHARE_MAX:.0%}（缓冲受内存预算约束）"
                    f"—— 降低缓冲预算/进程数或提高 resources.hardware.{unit.name}.memory_limit_mb",
                )
            )
    return violations


def check_outbound_concurrency(
    units: Sequence[DeploymentView], profile: CapacityProfile
) -> list[Violation]:
    """单 Pod 的 Gateway 业务出站池必须覆盖目标并发。

    每个用户建会话与提交消息各占一条 Gateway→Runtime 连接；池小于并发时多出的请求只能在池里
    排队（实测 800 用户、64 连接：874 次 `PoolTimeout` → 500 → 会话/受理被拒）。
    """
    gateway = next(unit for unit in units if unit.name == "im-gateway")
    bound = int(gateway.env_value("EGRESS_HTTP_MAX_CONNECTIONS")) * gateway.max_replicas
    target = profile.workload.users * profile.workload.active_runs_per_user
    if bound >= target:
        return []
    return [
        Violation(
            "outbound-concurrency",
            f"im-gateway egress 池上界 {bound}（EGRESS_HTTP_MAX_CONNECTIONS×max_replicas）"
            f" < 目标并发 {target}（workload.users×active_runs_per_user）—— 提高出站池"
            "或核对 workload 目标：池等待超时会把正常突发误报成 500",
        )
    ]


def _fan_in(units: Sequence[DeploymentView], settings: SharedSettings) -> tuple[int, int]:
    """Gateway 流池上界（扇入）与 Runtime 上界订阅容量。"""
    gateway = next(unit for unit in units if unit.name == "im-gateway")
    runtime = next(unit for unit in units if unit.name == "agent-runtime")
    bound = int(gateway.env_value("STREAM_HTTP_MAX_CONNECTIONS")) * gateway.max_replicas
    capacity = int(settings.runtime_max_sse_subscribers) * runtime.max_replicas
    return bound, capacity


def check_downstream_fan_in(
    units: Sequence[DeploymentView], settings: SharedSettings
) -> list[Violation]:
    """下游总并发（静态部分）：Gateway 流池扇入必须被 Runtime 上界订阅容量覆盖。"""
    bound, capacity = _fan_in(units, settings)
    if bound > capacity:
        return [
            Violation(
                "downstream-fan-in",
                f"im-gateway 流池扇入上界 {bound} 超过 agent-runtime 订阅容量 {capacity}"
                "（runtime_max_sse_subscribers×max_replicas）—— 提高 Runtime 订阅/副本或降低流池",
            )
        ]
    return []


# --------------------------------------------------------------------------------------
# 检查：排空 / 探针 / 迁移
# --------------------------------------------------------------------------------------


def check_drain(
    units: Sequence[DeploymentView], documents: Sequence[Mapping[str, Any]]
) -> list[Violation]:
    """排空预算：终止宽限显式且 ≥ 起始值；HPA 缩容稳定化窗口必须覆盖终止宽限。"""
    violations: list[Violation] = []
    for unit in units:
        grace = unit.pod_spec.get("terminationGracePeriodSeconds")
        if not isinstance(grace, int) or isinstance(grace, bool) or grace < TERMINATION_GRACE_SEC:
            violations.append(
                Violation(
                    "drain",
                    f"{unit.name}: terminationGracePeriodSeconds={grace!r} 必须显式且 ≥ 排空预算 "
                    f"{TERMINATION_GRACE_SEC} 秒（readiness 先停新受理/领取，再有界排空）",
                )
            )
        hpa = _hpa_for(documents, unit.name)
        if hpa is None:
            continue
        scale_down = hpa["spec"].get("behavior", {}).get("scaleDown", {})
        window = scale_down.get("stabilizationWindowSeconds")
        if not isinstance(window, int) or isinstance(window, bool) or window < TERMINATION_GRACE_SEC:
            violations.append(
                Violation(
                    "drain",
                    f"{unit.name}: HPA scaleDown.stabilizationWindowSeconds={window!r} 必须 ≥ 终止宽限 "
                    f"{TERMINATION_GRACE_SEC} 秒（缩容不能一次清掉在飞 Run/Task）",
                )
            )
    return violations


def _probe_budget_violations(unit: DeploymentView, probe_name: str) -> list[Violation]:
    """探针预算显式声明：避免突发下 1s 默认超时误杀仍在执行的进程。"""
    probe = unit.container.get(probe_name, {})
    violations: list[Violation] = []
    for field, minimum in (("timeoutSeconds", 5), ("periodSeconds", 10), ("failureThreshold", 3)):
        value = probe.get(field)
        if type(value) is not int or value < minimum:
            violations.append(Violation(
                "probes",
                f"{unit.name}: {probe_name}.{field} 必须显式为 ≥ {minimum} 的整数，实际 {value!r}",
            ))
    return violations


def check_probes(units: Sequence[DeploymentView]) -> list[Violation]:
    """readiness 接依赖就绪口径、liveness 接存活：依赖抖动不得重启全部 Pod。"""
    violations: list[Violation] = []
    for unit in units:
        for probe_name in ("readinessProbe", "livenessProbe"):
            violations.extend(_probe_budget_violations(unit, probe_name))
        container = unit.container
        readiness = container.get("readinessProbe", {}).get("httpGet", {}).get("path")
        liveness = container.get("livenessProbe", {}).get("httpGet", {}).get("path")
        if readiness != "/readyz":
            violations.append(
                Violation(
                    "probes",
                    f"{unit.name}: readiness 必须接 /readyz（依赖缺失回 503，不往这种 Pod 转发流量），"
                    f"实际 {readiness!r}",
                )
            )
        if liveness != "/healthz":
            violations.append(
                Violation(
                    "probes",
                    f"{unit.name}: liveness 必须接 /healthz（存活口径），实际 {liveness!r} —— "
                    "依赖抖动（PG/Redis）不得重启全部 Pod",
                )
            )
    return violations


def check_migration(documents: Sequence[Mapping[str, Any]]) -> list[Violation]:
    """schema 变更入口必须在渲染集合里：迁移 Job 被收集且真的调用迁移脚本。"""
    jobs = [
        doc
        for doc in documents
        if doc.get("kind") == "Job" and doc.get("metadata", {}).get("name") == "muad-migrate"
    ]
    if not jobs:
        return [
            Violation(
                "migration",
                "渲染集合里缺 muad-migrate Job：schema 变更入口没被 kustomize 收集"
                "（维护窗口先迁移再发布，见 deploy/k8s/README.md）",
            )
        ]
    containers = jobs[0]["spec"]["template"]["spec"]["containers"]
    args = " ".join(str(arg) for container in containers for arg in container.get("args", []))
    if "db_migrate.py" not in args:
        return [
            Violation("migration", "muad-migrate Job 没有调用 migrations/db_migrate.py：迁移入口不可执行")
        ]
    return []


# --------------------------------------------------------------------------------------
# 编排 / 报告 / CLI
# --------------------------------------------------------------------------------------


def _pg_limits(units: Sequence[DeploymentView], settings: SharedSettings) -> dict[str, int]:
    """用渲染后的配置构建惰性引擎，不读本机 .env、不连接数据库、不污染进程缓存。"""
    limits: dict[str, int] = {}
    for unit in units:
        if unit.name not in DB_UNITS:
            continue
        values = settings.model_copy(update={"database_url": PLACEHOLDER_DSN, **_pool_overrides(unit)})
        pool = ENGINE_FACTORIES[unit.name](values).pool
        if not isinstance(pool, QueuePool):
            raise PreflightError(f"{unit.name}: 无法核算非 QueuePool 的数据库连接上限")
        limits[unit.name] = pool.size() + pool._max_overflow
    return limits


def _load_profile(profile_path: Path) -> CapacityProfile:
    try:
        return load_profile(profile_path)
    except ProfileError as exc:
        raise PreflightError(str(exc)) from exc


def _summary(
    units: Sequence[DeploymentView],
    resources: ResourceProfile,
    settings: SharedSettings,
    pg_per_process: Mapping[str, int],
    profile: CapacityProfile,
) -> tuple[str, ...]:
    """可核对的预算数字（证据行）：预检通过时把它们打出来，便于报告引用。"""
    total = _pg_total(units, resources, pg_per_process, settings)
    budget = resources.pg_connection_budget
    fd_totals = _fd_totals(units, resources, settings, pg_per_process)
    fd_rendered = ", ".join(
        f"{unit.name}={fd_totals[unit.name][0]}（{resources.process_counts[unit.name]}进程×"
        f"{fd_totals[unit.name][1]}）"
        for unit in units
    )
    buffer_bytes = int(settings.sse_total_buffer_bytes)
    limits = ", ".join(
        f"{unit.name}={resources.hardware[unit.name].memory_limit_mb}MiB"
        for unit in units
        if unit.name in SSE_BUFFER_UNITS
    )
    bound, capacity = _fan_in(units, settings)
    gateway = next(unit for unit in units if unit.name == "im-gateway")
    egress = int(gateway.env_value("EGRESS_HTTP_MAX_CONNECTIONS")) * gateway.max_replicas
    units_rendered = ", ".join(unit.name for unit in units)
    return (
        f"单元集合（profile 声明）：{units_rendered}",
        f"PG 总连接（进程×最大副本）：{total} ≤ pg_connection_budget={budget}"
        f"（维护余量 {budget - total} ≥ {PG_MAINTENANCE_RESERVE}）",
        f"FD 每 Pod 上限（进程数×(出站池+PG+Redis+入站订阅)）：{fd_rendered} ≤ "
        f"fd_budget={resources.fd_budget}",
        f"SSE 每进程缓冲 {buffer_bytes} 字节；Pod 内按进程数相乘 ≤ 内存上限的 "
        f"{SSE_BUFFER_MEMORY_SHARE_MAX:.0%}（{limits}）",
        f"下游扇入：im-gateway 流池上界 {bound} ≤ agent-runtime 订阅容量 {capacity}",
        f"业务出站并发：im-gateway egress 上界 {egress} ≥ 目标并发 "
        f"{profile.workload.users * profile.workload.active_runs_per_user}",
        f"排空：终止宽限 ≥ {TERMINATION_GRACE_SEC} 秒",
    )


def run_preflight(
    base_dir: Path = DEFAULT_BASE,
    profile_path: Path = DEFAULT_PROFILE,
    *,
    profile: CapacityProfile | None = None,
    settings: SharedSettings | None = None,
    pg_per_process: Mapping[str, int] | None = None,
    helm_rendered: Path | None = None,
    migration_versions: Sequence[str] = (),
) -> PreflightReport:
    """渲染正式清单并做全部发布前检查；返回报告（不打印、不退出，便于测试与复用）。"""
    resolved = profile if profile is not None else _load_profile(profile_path)
    if resolved.resources is None:
        raise PreflightError(
            "容量 profile 缺 resources：正式发布预检必须声明资源预算（requests/limits、"
            "进程/副本计数、PG/FD/存储预算）"
        )
    # 发布门禁对照的是 **typed 默认值**：本机 `.env` 的开发小池（egress=16 等）不能
    # 改变正式清单的容量判定；环境差异只能通过显式 profile/部署 env 表达。
    settings_factory: Any = SharedSettings
    resolved_settings = (
        settings if settings is not None else settings_factory(_env_file=None)
    )
    documents: Sequence[Mapping[str, Any]]
    if helm_rendered is None:
        renderer, documents = render_manifests(base_dir)
        migration = check_migration(documents)
    else:
        renderer, documents = "helm template", _read_helm(helm_rendered)
        migration = _manual_migration(migration_versions)
    return _evaluate(renderer, documents, resolved, resolved_settings, pg_per_process, migration)


def _read_helm(path: Path) -> list[Mapping[str, Any]]:
    try:
        documents = [doc for doc in yaml.safe_load_all(path.read_text()) if doc is not None]
    except (OSError, yaml.YAMLError, UnicodeError):
        raise PreflightError("无法读取 Helm 渲染清单") from None
    if any(not isinstance(doc, dict) or doc.get("kind") == "Secret" for doc in documents):
        raise PreflightError("仅接受不含 Secret 的渲染清单")
    return documents


def _manual_migration(versions: Sequence[str]) -> list[Violation]:
    from scripts.run_required_pytest import _migration_heads

    if len(versions) != 1 or set(versions) != _migration_heads():
        return [Violation("migration", "实际数据库版本须与唯一迁移 head 一致")]
    return []


def _evaluate(
    renderer: str, documents: Sequence[Mapping[str, Any]], resolved: CapacityProfile,
    resolved_settings: SharedSettings, pg_per_process: Mapping[str, int] | None,
    migration: Sequence[Violation],
) -> PreflightReport:
    assert resolved.resources is not None
    resolved_settings = resolved_settings.model_copy(update={
        SLOT_KEYS[unit].lower(): count for unit, count in resolved.resources.slots_per_process.items()
    })
    units = build_units(documents, tuple(resolved.resources.hardware))
    limits = pg_per_process if pg_per_process is not None else _pg_limits(units, resolved_settings)
    violations = [
        *check_shape(units, documents, resolved.resources),
        *check_resource_declarations(units, resolved.resources),
        *check_manifest_typed_consistency(documents, resolved_settings),
        *check_db_pools(units, resolved_settings, limits),
        *check_pg_budget(units, resolved.resources, limits, resolved_settings),
        *check_fd_budget(units, resolved.resources, resolved_settings, limits),
        *check_memory_buffers(units, resolved.resources, resolved_settings),
        *check_downstream_fan_in(units, resolved_settings),
        *check_outbound_concurrency(units, resolved),
        *check_connector(units, documents),
        *check_drain(units, documents),
        *check_probes(units),
        *check_mounts(units, documents),
        *migration,
    ]
    if renderer == "helm template":
        for unit in units:
            config = unit.effective()
            if config.get("REDIS_MODE") != "cluster" or not config.get("REDIS_CLUSTER_SEEDS", "").strip():
                violations.append(Violation("redis", f"{unit.name} 缺少内网 Cluster 配置"))
    return PreflightReport(
        renderer=renderer,
        documents=tuple(documents),
        units=units,
        violations=tuple(violations),
        summary=(*_summary(units, resolved.resources, resolved_settings, limits, resolved),
                 "实际版本与单一 head 核验" if renderer == "helm template" else "迁移 Job 在渲染集合里"),
    )


def _active_pods(documents: Sequence[Mapping[str, Any]], unit: str) -> list[Mapping[str, Any]]:
    return [d for d in documents if d.get("kind") == "Pod"
            and d["metadata"].get("labels", {}).get("app") == f"muad-{unit}"
            and d.get("status", {}).get("phase") not in ("Succeeded", "Failed")]


def _ready(pod: Mapping[str, Any]) -> bool:
    return (not pod["metadata"].get("deletionTimestamp") and pod["status"].get("phase") == "Running"
            and any(c.get("type") == "Ready" and c.get("status") == "True"
                    for c in pod["status"].get("conditions", [])))


def check_live_topology(
    documents: Sequence[Mapping[str, Any]], resources: ResourceProfile,
) -> list[Violation]:
    violations: list[Violation] = []
    for unit, expected in _targets(resources).items():
        try:
            dep = _named(documents, "Deployment", f"muad-{unit}")
            hpa_ok = _valid_hpa(documents, unit, resources)
        except PreflightError as exc:
            violations.append(Violation("live-topology", str(exc)))
            continue
        status = dep.get("status", {})
        generation = dep["metadata"].get("generation")
        counts = [dep["spec"].get("replicas"), *(status.get(k) for k in
                  ("replicas", "updatedReplicas", "availableReplicas", "readyReplicas"))]
        pods = _active_pods(documents, unit)
        if (type(generation) is not int or status.get("observedGeneration") != generation
                or any(type(n) is not int or n != expected for n in counts)
                or len(pods) != expected or not all(_ready(p) for p in pods) or not hpa_ok):
            violations.append(Violation("live-topology", f"{unit} 代次、副本、就绪或 HPA 不符合目标"))
    return violations


@dataclass(frozen=True, slots=True)
class Member:
    uid: str
    container: str
    restarts: int
    processes: tuple[tuple[int, int], ...]
    config: str


def window_identity(before: Mapping[str, Member], after: Mapping[str, Member]) -> str:
    if not before or before != after or len({m.uid for m in before.values()}) != len(before):
        raise PreflightError("采样成员、进程或配置漂移，窗口无效")
    return _digest(sorted((p, str(m)) for p, m in before.items()))


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def check_processes(
    unit: str, processes: tuple[tuple[int, int], ...], published: Sequence[int], target: ResourceProfile,
) -> None:
    expected = target.process_counts[unit]
    pids = {pid for pid, _ in processes}
    if (len(pids) != expected or len(processes) != expected
            or (expected > 1 or published) and sorted(pids) != sorted(published)):
        raise PreflightError(f"{unit} 服务进程与指标覆盖不完整")


# 在容器内读取服务进程和 cgroup，配置值只在容器内计算摘要。
_INSPECT = r"""
import json, os, re, hashlib, sys, urllib.request
from pathlib import Path
port, slot, keys = sys.argv[1:]
processes = []
for path in Path('/proc').glob('[0-9]*/cmdline'):
    pid = int(path.parent.name)
    if pid == os.getpid():
        continue
    try:
        args = path.read_bytes().split(b'\0')
        start = int((path.parent/'stat').read_text().rsplit(')', 1)[1].split()[19])
    except (FileNotFoundError, ProcessLookupError):
        continue
    if any(a.endswith(b'uvicorn') or a.startswith(b'from multiprocessing.spawn import spawn_main')
           for a in args):
        processes.append((pid, start, b'--workers' in args))
if any(not parent for _, _, parent in processes):
    processes = [p for p in processes if not p[2]]
body = urllib.request.urlopen('http://127.0.0.1:'+port+'/metrics',timeout=6).read().decode()
published = re.findall(r'^muad_process_up\{pid="(\d+)"\} 1(?:\.0+)?$', body, re.M)
slots = int(os.environ[slot]) if slot else None
if slot == 'RUNTIME_EXECUTION_CONCURRENCY':
    slots = int(float(re.search(r'^runtime_execution_slots (\S+)',body,re.M)[1]))
cg = Path('/sys/fs/cgroup')
quota, period = map(int,(cg/'cpu.max').read_text().split())
config = {k:os.environ.get(k) for k in json.loads(keys)}
print(json.dumps(dict(processes=sorted((p,t) for p,t,_ in processes), published=list(map(int,published)),
    slots=slots,cpu=quota*1000/period,memory=int((cg/'memory.max').read_text()),
    config=hashlib.sha256(json.dumps(config,sort_keys=True).encode()).hexdigest())))
"""


def _inspect(
    namespace: str, pod: str, view: DeploymentView, target: ResourceProfile,
) -> tuple[tuple[int, int], ...]:
    unit = view.name
    config = view.effective()
    port = view.container["ports"][0]["containerPort"]
    try:
        command = ["kubectl", "--namespace", namespace, "exec", pod, "--", "python", "-c", _INSPECT,
                   str(port), SLOT_KEYS.get(unit, ""), json.dumps(sorted(config))]
        result = subprocess.run(command, text=True, capture_output=True, check=True, timeout=20)
        info = json.loads(result.stdout)
        processes = tuple((int(pid), int(start)) for pid, start in info["processes"])
        check_processes(unit, processes, info["published"], target)
        hardware = _hardware_from_manifest(view.container)
        if (info["cpu"] != hardware.cpu_limit_millicores
                or info["memory"] != hardware.memory_limit_mb * 1024**2
                or info["slots"] != target.slots_per_process.get(unit)
                or info["config"] != _digest(config)):
            raise PreflightError(f"{pod} cgroup、槽或生效配置与声明不一致")
        return processes
    except (KeyError, IndexError, ValueError, TypeError, OSError, subprocess.SubprocessError):
        raise PreflightError(f"{pod} 无法核实进程或资源") from None


def capture_members(
    namespace: str, documents: Sequence[Mapping[str, Any]], resources: ResourceProfile,
) -> dict[str, Member]:
    errors = check_live_topology(documents, resources)
    if errors:
        raise PreflightError("，".join(e.message for e in errors))
    views = build_units(documents, tuple(_targets(resources)))

    def member(pair: tuple[DeploymentView, Mapping[str, Any]]) -> tuple[str, Member]:
        unit, pod = pair
        meta = pod["metadata"]
        name = meta["name"]
        status = pod["status"].get("containerStatuses", [])
        if (len(status) != 1 or not status[0].get("ready") or not status[0].get("containerID")
                or not status[0].get("imageID") or not meta.get("uid")):
            raise PreflightError(f"{name} 容器身份缺失")
        processes = () if unit.name == "nginx" else _inspect(namespace, name, unit, resources)
        deployment = _named(documents, "Deployment", f"muad-{unit.name}")
        digest = _digest([deployment["metadata"]["generation"], deployment["spec"],
                          unit.effective(), status[0]["imageID"]])
        return name, Member(
            meta["uid"], status[0]["containerID"], status[0]["restartCount"], processes, digest,
        )

    pairs = [(u, p) for u in views for p in _active_pods(documents, u.name)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        members = dict(pool.map(member, pairs))
    if len(members) != len(pairs):
        raise PreflightError("Pod 身份重复")
    window_identity(members, members)
    return members


def live_snapshot(
    namespace: str, profile: CapacityProfile, rendered: Sequence[DeploymentView],
) -> dict[str, Member]:
    resources = profile.resources
    if resources is None:
        raise PreflightError("实况检查需要资源目标")
    documents = _read_live_resources(namespace)
    views = build_units(documents, tuple(resources.hardware))
    violations = [*check_resource_declarations(views, resources), *check_mounts(views, documents),
                  *check_probes(views), *check_drain(views, documents), *check_connector(views, documents)]
    for view, expected in zip(views, rendered, strict=True):
        if (view.name != expected.name or view.effective() != expected.effective()
                or view.container.get("image") != expected.container.get("image")):
            violations.append(Violation("config", f"{view.name} 生效配置或镜像与渲染不一致"))
    if violations:
        raise PreflightError("，".join(e.message for e in violations))
    return capture_members(namespace, documents, resources)


def _read_live_resources(namespace: str) -> list[dict[str, Any]]:
    try:
        result = subprocess.run(
            ["kubectl", "--namespace", namespace, "get", LIVE_KINDS, "-o", "json"],
            capture_output=True, text=True, timeout=30, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise PreflightError("kubectl 实时拓扑读取失败，不能给出压测拓扑通过结论") from None
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        raise PreflightError("kubectl 实时拓扑返回非法 JSON") from None
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise PreflightError("kubectl 实时拓扑缺少资源列表")
    return items


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="发布前预检（B-304）：渲染正式清单，按 typed 容量配置校验预算与排空/迁移前置。"
    )
    parser.add_argument("--base", type=Path, default=DEFAULT_BASE, help="kustomize base 目录")
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE, help="typed 容量 profile")
    parser.add_argument("--live-namespace", help="按 profile 核对实际副本及进程")
    parser.add_argument("--helm-rendered", type=Path, help="已合并共享配置、Redis 补丁及 PVC 的 Helm 清单")
    parser.add_argument("--migration-version", action="append", default=[], help="每条实际迁移版本传一次")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI：0 通过；1 存在阻断发布的违规；2 无法给出结论（渲染/配置读取失败）。"""
    args = _parse_args(argv)
    try:
        profile = _load_profile(args.profile)
        report = run_preflight(args.base, profile=profile, helm_rendered=args.helm_rendered,
                               migration_versions=args.migration_version)
        violations = list(report.violations)
        if args.live_namespace:
            live_snapshot(args.live_namespace, profile, report.units)
    except PreflightError as exc:
        print(f"预检无法给出结论（阻断发布）：{exc}", file=sys.stderr)
        return 2
    print("发布前预检（B-304）：渲染正式清单 → typed 容量配置")
    print(f"渲染：{report.renderer}（{len(report.documents)} 个文档）")
    for line in report.summary:
        print(f"  {line}")
    if violations:
        print(f"预检失败：{len(violations)} 项阻断发布", file=sys.stderr)
        for violation in violations:
            print(f"  [{violation.check}] {violation.message}", file=sys.stderr)
        return 1
    if args.live_namespace:
        print(
            f"实时拓扑通过（{args.live_namespace}）：副本、进程、执行槽与目标一致"
        )
    print("预检通过：可以发布")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
