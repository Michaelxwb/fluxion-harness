import json
import re
from collections.abc import Iterable
from enum import StrEnum
from typing import ClassVar, cast

# 通道名的**唯一**声明处。契约字段是**开放的 string**（新增通道只写适配器，不改这里：
# 路由由 `ChannelRegistry` 的适配器名决定）；下面列出的是内建通道名，供默认值/文档与
# 机检（一处声明）使用。放在 leaves 模块（仅依赖标准库），避免 channel ↔ tasks 的循环导入。
# 机检：tests/test_attachment_contract.py::test_b07_channel_enum_is_defined_in_exactly_one_place
BUILTIN_CHANNEL_NAMES: tuple[str, ...] = ("WECOM", "WEBCHAT", "MSSWWEB")
#: Web 对话面的**内建基线**：同一 user + Agent 的会话在 WebChat/MSSWWEB 之间共享；企微不进入
#: Web 会话列表。外部 JWT 平台（如 MSSPWEB）在运行时按其 `channel` 追加（见
#: `web_surface_channels`），因此读取面用的 allowlist 必须走该函数、不要再直读本常量。
#: 顺序稳定，供默认值、测试断言与机检复用。
WEB_SURFACE_CHANNELS: tuple[str, ...] = ("WEBCHAT", "MSSWWEB")
#: 兼容别名：类型上是开放 string（WECOM=企微机器人；WEBCHAT=通用网页稳定入口）。
ChannelName = str

#: 外部断言平台未显式配置 `channel` 时的缺省通道名（与 Console 平台配置解析、Gateway
#: 注册表解析同源）。存量单平台部署不写 `channel` 也落到这个值。
DEFAULT_EXTERNAL_CHANNEL: ChannelName = "MSSWWEB"

#: 外部通道名规则：**以 `web` 结尾、其余字母数字**（大小写不限）。这是 Console/Gateway
#: 平台配置解析期的单一校验口径（RULE-im-013）。理由：Gateway 路由前缀取自
#: `channel.lower()`（`/api/v1/<channel 小写>`），nginx 用一条 `^/api/v1/[a-z0-9]+web`
#: 正则覆盖所有外部平台前缀、又不误吞 Console 的 `/api/v1/*`；名字若不合规（下划线、横线、
#: 非 web 结尾），路由装配后 nginx 匹配不到 → 运行期静默 404，所以在解析期就显式失败。
#: 大小写不敏感（通道名实际以大写下发，如 `MSSWWEB`），结尾必须是 `web`（任意大小写）。
EXTERNAL_CHANNEL_NAME_PATTERN = r"^[A-Za-z0-9]+[wW][eE][bB]$"
_EXTERNAL_CHANNEL_NAME_RE = re.compile(EXTERNAL_CHANNEL_NAME_PATTERN)


def is_valid_external_channel_name(channel: ChannelName | None) -> bool:
    """外部通道名是否满足 `^[A-Za-z0-9]+web$`（RULE-im-013）。"""
    return channel is not None and bool(_EXTERNAL_CHANNEL_NAME_RE.match(channel))


def external_platform_channels(platforms_json: str | None) -> tuple[ChannelName, ...]:
    """从 `EXTERNAL_ASSERTION_PLATFORMS_JSON` 解析当前启用的外部平台通道名（去重保序）。

    这是**跨进程共享的单一解析口径**：Console（验签/身份）、Gateway（路由挂载）、Runtime
    （会话读取面的 `channel_types` 白名单校验）都需要知道「当前配置了哪些外部平台通道」。
    放在 leaves 模块里，Runtime 不必反向 import Gateway。

    - 空值/空对象 → 空元组（一个平台都没配，合法状态）；
    - 非对象或 JSON 损坏 → 空元组（等价"未配置"，由调用方各自的 503/回退路径处理，不静默放行）；
    - 单个平台项非对象 → 跳过该平台；
    - `channel` 缺失/空白 → 落 `DEFAULT_EXTERNAL_CHANNEL`（与解析 header 的路径同源）。
    """
    if not platforms_json or not platforms_json.strip():
        return ()
    try:
        payload = json.loads(platforms_json)
    except ValueError:
        return ()
    if not isinstance(payload, dict):
        return ()
    seen: dict[ChannelName, None] = {}
    for item in payload.values():
        if not isinstance(item, dict):
            continue
        channel = str(item.get("channel") or DEFAULT_EXTERNAL_CHANNEL).strip()
        if channel:
            seen.setdefault(channel, None)
    return tuple(seen)


def web_surface_channels(
    external_channels: "Iterable[ChannelName]" = (),
) -> tuple[ChannelName, ...]:
    """合成 Web 对话面的通道 allowlist：内建基线 + 当前启用的外部 JWT 平台通道。

    外部平台（`EXTERNAL_ASSERTION_PLATFORMS_JSON` 里配置的每个 `channel`）与内建 Web 面同属
    「站内入口」——同一 user + Agent 跨入口共享会话、产物走本进程持久流。读取面的
    `channel_types` allowlist 必须包含它们，否则新建的会话能写入却读不出（列表/详情出现
    「聊得了但看不到历史」）。按配置动态合成，新增平台无需改代码。

    `external_channels` 由调用方从平台配置解析后传入（gateway: 注册的 surface 通道；
    runtime/worker: 平台配置的 channel 集合）。去重保序，内建在前。
    """
    seen: dict[ChannelName, None] = {}
    for channel in (*WEB_SURFACE_CHANNELS, *external_channels):
        if channel:
            seen.setdefault(channel, None)
    return tuple(seen)


def is_web_surface_channel(
    channel: ChannelName | None,
    external_channels: "Iterable[ChannelName]" = (),
) -> bool:
    """`channel` 是否属于 Web 对话面（内建基线 ∪ 已启用的外部平台通道）。

    所有「是不是网页面」的判断都必须走这里，**不要再直接与 `WEB_SURFACE_CHANNELS`
    比成员或写死 `== "WEBCHAT"`**：新增外部平台只改平台配置（Secret 的 `channel`），
    续聊/归档/产物写入/确认回执/投递等各条路径自动跟进，无需改代码。
    """
    if not channel:
        return False
    return channel in web_surface_channels(external_channels)


def is_local_stream_channel(
    channel: ChannelName | None,
    external_channels: "Iterable[ChannelName]" = (),
) -> bool:
    """`channel` 是否走本进程持久会话流（站内入口）。

    与 `is_web_surface_channel` 同义：Web 面（含外部平台）的产物不经过 IM 出站管道，
    直接落目标会话的 canonical 流。保留独立函数名是为了让调用点表达意图（写入面 vs
    读取面），实现共用同一份合成逻辑。
    """
    return is_web_surface_channel(channel, external_channels)


def web_surface_channels_from_settings(
    settings: object,
) -> tuple[ChannelName, ...]:
    """从进程设置对象读取 Web 面对外通道集合（内建基线 ∪ 外部平台通道）。

    Runtime / Worker 拿到的是同一个 `SharedSettings`（字段 `external_assertion_platforms_json`），
    用本函数一次算出集合再传给各判定函数，避免每个调用点各自 `json.loads`。对不具备该属性的
    对象退化为仅内建基线（等价"未配置外部平台"），不抛错——配置缺失是合法状态。
    """
    platforms_json = getattr(settings, "external_assertion_platforms_json", "") or ""
    return web_surface_channels(external_platform_channels(platforms_json))


class RunStatus(StrEnum):
    CREATED = "CREATED"
    RUNNING = "RUNNING"
    WAITING_TOOL = "WAITING_TOOL"
    WAITING_INPUT = "WAITING_INPUT"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class TaskStatus(StrEnum):
    """Task Execution 状态（`task.task_execution.status`）。

    外部等待不再是单一 `WAITING`：`WAITING_EXTERNAL`（异步操作/外部轮询/子任务聚合，
    细类见 `WaitKind`）与 `WAITING_HUMAN`（等待用户回答）语义不同，取消与续接规则也不同。
    """

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    WAITING_EXTERNAL = "WAITING_EXTERNAL"
    WAITING_HUMAN = "WAITING_HUMAN"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class CompletionMode(StrEnum):
    JOIN = "JOIN"
    DETACH = "DETACH"


class TerminalStatus(StrEnum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class OperationStatus(StrEnum):
    SUBMIT_PENDING = "SUBMIT_PENDING"
    SUBMITTED = "SUBMITTED"
    TASK_ACCEPTED = "TASK_ACCEPTED"
    RUNNING = "RUNNING"
    RESULT_RECEIVED = "RESULT_RECEIVED"
    MATERIALIZED = "MATERIALIZED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    LATE = "LATE"


class OperationKind(StrEnum):
    TASK = "TASK"
    LOCAL_SKILL = "LOCAL_SKILL"


class ControlOutboxStatus(StrEnum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"


class ControlCommand(StrEnum):
    SUBMIT = "SUBMIT"
    CANCEL_OPERATION = "CANCEL_OPERATION"


class InboxMaterializationState(StrEnum):
    PENDING = "PENDING"
    RECEIVED = "RECEIVED"
    MATERIALIZED = "MATERIALIZED"
    LATE = "LATE"
    FAILED = "FAILED"


class WaitReason(StrEnum):
    SUBMISSION = "SUBMISSION"
    TASK_RESULT = "TASK_RESULT"
    RESUME_READY = "RESUME_READY"


class OperationErrorPhase(StrEnum):
    SUBMIT = "SUBMIT"
    EXECUTE = "EXECUTE"


class TaskType(StrEnum):
    """执行类型。BATCH 是**单次执行内部**的父子扇出类型，不是 Schedule 模式。"""

    SKILL = "SKILL"
    REMINDER = "REMINDER"
    AGENTIC = "AGENTIC"
    BATCH = "BATCH"


class TriggerType(StrEnum):
    IMMEDIATE = "IMMEDIATE"
    SCHEDULED = "SCHEDULED"


class ScheduleStatus(StrEnum):
    """Schedule 生命周期。终态只有 `ENDED`/`CANCELLED`，原因在 `end_reason`。"""

    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    NEEDS_ATTENTION = "NEEDS_ATTENTION"
    ENDED = "ENDED"
    CANCELLED = "CANCELLED"


class ScheduleEndReason(StrEnum):
    """ENDED 的原因（`task.task_schedule.end_reason`）。"""

    #: ONCE 已执行 / CRON 到达 until。
    COMPLETED = "COMPLETED"
    #: ONCE 错过触发时间，不补发。
    MISSED = "MISSED"
    #: max_occurrences 用尽。
    EXHAUSTED = "EXHAUSTED"
    #: 恢复时的 Admission 判定为永久失败。
    ADMISSION_FAILED = "ADMISSION_FAILED"
    USER_CANCELLED = "USER_CANCELLED"


class ScheduleMode(StrEnum):
    """内部派生模式；用户/模型从不选择它，只选择 PayloadKind。"""

    REMINDER = "REMINDER"
    SKILL = "SKILL"
    AGENTIC = "AGENTIC"


class PayloadKind(StrEnum):
    """定时任务的执行载荷种类（design §10.2 / §10.3）。"""

    REMINDER = "REMINDER"
    SKILL_PLAN = "SKILL_PLAN"
    AGENT_TURN = "AGENT_TURN"


class RecurrenceKind(StrEnum):
    CRON = "CRON"
    ONCE = "ONCE"


class ConcurrencyPolicy(StrEnum):
    #: 上一次根执行未结束时跳过本次 occurrence。
    SKIP_IF_RUNNING = "SKIP_IF_RUNNING"
    #: 排队等待，按 scheduled_at FIFO 领取。
    QUEUE = "QUEUE"
    #: 允许并行，上限由 max_concurrency 决定。
    ALLOW_PARALLEL = "ALLOW_PARALLEL"


class DstGapPolicy(StrEnum):
    #: P0 唯一策略：本地壁钟落在 gap 里的 occurrence 跳过并发事件。
    SKIP = "SKIP"


class DstFoldPolicy(StrEnum):
    #: P0 唯一策略：fold 的重复本地时刻只按第一次触发。
    FIRST = "FIRST"


class DstResolution(StrEnum):
    """Fire 的 DST 解析结果（`schedule_fire.dst_resolution`）。"""

    FOLD_FIRST = "FOLD_FIRST"


class DstEventType(StrEnum):
    """不产生 Fire 的 DST 事件（写 SCHEDULE 事件，由 Fire 历史接口一并返回）。"""

    DST_GAP_SKIPPED = "DST_GAP_SKIPPED"
    DST_FOLD_SECOND_SKIPPED = "DST_FOLD_SECOND_SKIPPED"


class FireStatus(StrEnum):
    """一次 occurrence 的处理结果（`task.schedule_fire.status`）。"""

    #: 已写 Fire，尚未创建 Execution。
    CREATED = "CREATED"
    EXECUTION_CREATED = "EXECUTION_CREATED"
    SKIPPED = "SKIPPED"
    FAILED_ADMISSION = "FAILED_ADMISSION"
    CANCELLED = "CANCELLED"


class SkipReason(StrEnum):
    """跳过本次 occurrence 的原因（`skip_reason`）。"""

    #: SKIP_IF_RUNNING 且有未结束的根执行。
    OVERLAP = "OVERLAP"
    #: 错过区间：只处理最近一次，其余计入 missed_count。
    MISFIRE = "MISFIRE"
    QUOTA = "QUOTA"
    #: 更新时取消了尚未开始的 occurrence。
    PAUSED_BY_UPDATE = "PAUSED_BY_UPDATE"
    #: workday_only 且本地日期不是工作日。
    NON_WORKDAY = "NON_WORKDAY"
    #: workday_only 但日历不可用；fail-closed，不猜。
    CALENDAR_UNAVAILABLE = "CALENDAR_UNAVAILABLE"


class WaitKind(StrEnum):
    """WAITING_EXTERNAL 的细类（`wait_kind`；WAITING_HUMAN 不用本枚举）。"""

    ASYNC_OPERATION = "ASYNC_OPERATION"
    EXTERNAL_POLL = "EXTERNAL_POLL"
    BATCH_FANIN = "BATCH_FANIN"


class FailureClass(StrEnum):
    BUSINESS = "BUSINESS"
    CONFIG = "CONFIG"
    TIMEOUT = "TIMEOUT"
    HUMAN_TIMEOUT = "HUMAN_TIMEOUT"
    ASYNC_FAILED = "ASYNC_FAILED"
    ATTEMPTS_EXHAUSTED = "ATTEMPTS_EXHAUSTED"


class CancelScope(StrEnum):
    """取消范围：只停未来，或终止全部（含进行中/等待中）。"""

    FUTURE_ONLY = "FUTURE_ONLY"
    ALL_ACTIVE = "ALL_ACTIVE"


class DraftKind(StrEnum):
    CREATE = "CREATE"
    UPDATE = "UPDATE"


class DraftStatus(StrEnum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    REJECTED = "REJECTED"


class ConfirmationSurface(str):
    """Draft 的确认来源 surface（一次用户动作只能确认一个 Draft）。

    `WEBCHAT`/`WECOM` 是内置平台，取值固定不变；此外任何**合法的外部平台通道名**
    （满足 `is_valid_external_channel_name`，即 `^[A-Za-z0-9]+web$`，如 `MSSWWEB`、
    `MSSPWEB`）都自动合法——外部平台的确认/任务中心按配置扩展，不需要改这份清单。
    """

    WEBCHAT: ClassVar["ConfirmationSurface"] = cast("ConfirmationSurface", "WEBCHAT")
    WECOM: ClassVar["ConfirmationSurface"] = cast("ConfirmationSurface", "WECOM")
    MSSWWEB: ClassVar["ConfirmationSurface"] = cast("ConfirmationSurface", "MSSWWEB")

    def __new__(cls, value: str) -> "ConfirmationSurface":
        normalized = (value or "").strip().upper()
        if normalized not in _BUILTIN_CONFIRMATION_SURFACES and not is_valid_external_channel_name(
            normalized
        ):
            raise ValueError(f"invalid confirmation surface: {value!r}")
        return super().__new__(cls, normalized)

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type: object, handler: object) -> object:
        """让 pydantic 按 str 校验再走 `__new__` 规范化/拒绝，开放取值。"""
        from pydantic_core import core_schema

        return core_schema.no_info_after_validator_function(
            cls, core_schema.str_schema()
        )


#: 内置确认来源（固定不变）；其余合法值必须是外部平台通道名。
_BUILTIN_CONFIRMATION_SURFACES = frozenset({"WEBCHAT", "WECOM"})


class DeliveryIntent(StrEnum):
    """Revision 的投递意图；WebChat/MSSWWEB 为 NONE（只 pull）。"""

    PUSH = "PUSH"
    NONE = "NONE"


class MemoryMode(StrEnum):
    """定时任务只读记忆：准入时冻结注入块，任务不得写长期记忆。"""

    READ_ONLY = "READ_ONLY"


class OwnerType(StrEnum):
    """Runtime 内部资源的 owner：交互式 Run 或 Task Execution。"""

    RUN = "RUN"
    TASK = "TASK"


class HumanInteractionStatus(StrEnum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"
    TIMED_OUT = "TIMED_OUT"
    CANCELLED = "CANCELLED"


class DeliveryMode(StrEnum):
    FINAL_ONLY = "FINAL_ONLY"
    NONE = "NONE"


class DeliveryStatus(StrEnum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    NONE = "NONE"


class SkillExecutionMode(StrEnum):
    SYNC = "SYNC"
    ASYNC = "ASYNC"
    AUTO = "AUTO"


class SkillSource(StrEnum):
    SYSTEM = "SYSTEM"
    ADMIN = "ADMIN"
    USER = "USER"


class SkillReviewStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"


class UserScope(StrEnum):
    ALL = "ALL"
    SELECTED = "SELECTED"


class CredentialMode(StrEnum):
    USER_ONLY = "USER_ONLY"
    SHARED_ONLY = "SHARED_ONLY"
    USER_THEN_SHARED = "USER_THEN_SHARED"
    NONE = "NONE"


class CredentialStatus(StrEnum):
    ACTIVE = "ACTIVE"
    INVALID = "INVALID"


class InterruptStatus(StrEnum):
    WAITING = "WAITING"
    RESOLVED = "RESOLVED"
    CANCELLED = "CANCELLED"


class ArtifactValidationStatus(StrEnum):
    READY = "READY"
    REJECTED = "REJECTED"


#: 通道缺省值：与 `control.bot_account.channel` 的历史默认（server_default 'WECOM'）同源。
#: 共享形状（如 `BotSnapshotItem`）用它兜底；生产者（Console）仍必须按实际通道输出。
DEFAULT_CHANNEL: ChannelName = "WECOM"

#: 有真实主动投递能力的机器人通道（渠道词表属类型定义处，见
#: `tests/architecture/test_channel_neutrality.py` 的 `ALLOWED_SURFACES`）：Run 终态/待确认在这类
#: 通道写 `PENDING` 出站意图，其余（站内入口）写 `NOT_REQUIRED`。Runtime 只消费本常量，不在
#: 核心域按通道分支。
OUTBOUND_CHANNELS: frozenset[ChannelName] = frozenset({"WECOM"})

#: 安全展示标签：渠道词表只在此定义处出现，核心域只读映射，不写渠道字面量。
CHANNEL_DISPLAY_LABELS: dict[ChannelName, str] = {
    "WECOM": "企微",
    "WEBCHAT": "Web",
    "MSSWWEB": "MSSWWeb",
}

#: 本地化目录键（只在这里出现渠道字样；业务只读映射）。
CHANNEL_DISPLAY_KEYS: dict[str, str] = {
    "WECOM": "schedule_target_display_wecom",
    "WEBCHAT": "schedule_target_display_webchat",
}

#: 出站由**本进程的持久会话流**完成的通道（站内入口）：产物不经过 IM 出站管道，直接落目标
#: 会话的 canonical 流（`artifact.created`），由该会话的订阅面与历史面读取同一事实。
#: 与 `OUTBOUND_CHANNELS` 一起覆盖内建通道；不属于任一组的未知通道必须显式拒绝，不猜。
LOCAL_STREAM_CHANNELS: frozenset[ChannelName] = frozenset(WEB_SURFACE_CHANNELS)
