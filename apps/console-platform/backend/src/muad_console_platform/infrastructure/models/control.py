import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, StandardColumnsMixin


class PlatformUser(StandardColumnsMixin, Base):
    __tablename__ = "platform_user"
    __table_args__ = (
        sa.Index(
            "uq_platform_user_tenant_user_code",
            "tenant_id",
            "user_code",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index("ix_platform_user_tenant_status", "tenant_id", "status"),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    user_code: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    display_name: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        sa.String(32),
        nullable=False,
        server_default=sa.text("'ACTIVE'"),
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=sa.text("'{}'::jsonb"),
    )
    #: 认证版本号：任何影响该用户可访问性的事件（授权增删、停用、身份变更）都要 +1。
    #: 认证缓存与外部断言结果按它做失效判定，保证撤权秒级生效。
    auth_revision: Mapped[int] = mapped_column(
        sa.BigInteger(),
        nullable=False,
        server_default=sa.text("1"),
    )


class ModelDefinition(StandardColumnsMixin, Base):
    """逻辑模型定义（设计 §3.3）：只有声明字段，连接与密钥的权威归属是 ``model_credential``。

    `provider_key` 是供方标识（创建时原样保存；迁移清单规范化后为小写串）。空串表示
    "尚无可用成员"的存量行，成员（`model_deployment`）的 credential.provider_key 必须与本列
    一致。旧的 `base_url` / `api_key` 执行列在末段 revision（0027）已物理删除：执行入口只剩
    成员凭据一条路，逻辑模型既写不了也读不到连接与密钥。

    `(tenant_id, id)` 的唯一约束只为让 `model_deployment` 能在**数据库层**用复合 FK
    锁定同租户归属（PG 要求 FK 目标列上有唯一约束）；它不与主键冲突，也不参与业务查询。
    """

    __tablename__ = "model_definition"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "id", name="uq_model_definition_tenant_id_id"),
        sa.Index(
            "uq_model_definition_tenant_key",
            "tenant_id",
            "key",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    protocol: Mapped[str] = mapped_column(
        sa.String(32),
        nullable=False,
        server_default=sa.text("'OPENAI'"),
    )
    model_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    #: 供方标识（创建时原样保存）；空串 = 尚未声明供方（待成员绑定前显式声明）
    provider_key: Mapped[str] = mapped_column(
        sa.String(128),
        nullable=False,
        server_default=sa.text("''"),
    )
    params_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=sa.text("'{}'::jsonb"),
    )
    revision: Mapped[int] = mapped_column(
        sa.BigInteger(),
        nullable=False,
        server_default=sa.text("1"),
    )
    enabled: Mapped[bool] = mapped_column(
        sa.Boolean(),
        nullable=False,
        server_default=sa.text("true"),
    )
    last_test_status: Mapped[str] = mapped_column(
        sa.String(16),
        nullable=False,
        server_default=sa.text("'UNTESTED'"),
    )
    last_test_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class AgentAccessGrant(StandardColumnsMixin, Base):
    __tablename__ = "agent_access_grant"
    __table_args__ = (
        sa.Index(
            "uq_agent_access_grant_user_agent",
            "user_id",
            "agent_id",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index("ix_agent_access_grant_agent_user", "agent_id", "user_id"),
        {"schema": "control"},
    )

    user_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(),
        sa.ForeignKey("control.agent_definition.id"),
        nullable=False,
    )
    granted_by: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    granted_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("now()"),
    )


class Skill(StandardColumnsMixin, Base):
    __tablename__ = "skill"
    __table_args__ = (
        sa.Index(
            "uq_skill_tenant_key",
            "tenant_id",
            "key",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index("ix_skill_tenant_source", "tenant_id", "source"),
        sa.Index("ix_skill_owner", "owner_user_id"),
        sa.Index("ix_skill_user_scope_enabled", "user_scope", "enabled"),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    description: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    platform_label: Mapped[str | None] = mapped_column(sa.String(128))
    user_scope: Mapped[str] = mapped_column(
        sa.String(16),
        nullable=False,
        server_default=sa.text("'SELECTED'"),
    )
    source: Mapped[str] = mapped_column(
        sa.String(16),
        nullable=False,
        server_default=sa.text("'ADMIN'"),
    )
    author: Mapped[str | None] = mapped_column(sa.String(128))
    #: USER Skill 的鉴权归属；ADMIN/SYSTEM Skill 为空。
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    current_artifact_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    enabled: Mapped[bool] = mapped_column(
        sa.Boolean(),
        nullable=False,
        server_default=sa.text("true"),
    )
    #: 审核风险标记（high/normal）：高危 skill 进入 Run 后触发强制送审；存量默认 normal。
    risk_level: Mapped[str] = mapped_column(
        sa.String(16),
        nullable=False,
        server_default=sa.text("'normal'"),
    )


class SkillArtifact(StandardColumnsMixin, Base):
    __tablename__ = "skill_artifact"
    __table_args__ = (
        sa.Index(
            "uq_skill_artifact_skill_version",
            "skill_id",
            "version",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index(
            "uq_skill_artifact_skill_checksum",
            "skill_id",
            "checksum",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index(
            "uq_skill_artifact_one_pending",
            "skill_id",
            unique=True,
            postgresql_where=sa.text("review_status = 'PENDING' AND is_deleted = false"),
        ),
        sa.Index("ix_skill_artifact_review", "review_status"),
        sa.Index("ix_skill_artifact_submitter", "submitted_by_user_id"),
        sa.Index("ix_skill_artifact_skill_create_time", "skill_id", sa.text("create_time DESC")),
        {"schema": "control"},
    )

    skill_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(),
        sa.ForeignKey("control.skill.id"),
        nullable=False,
    )
    version: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    checksum: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    storage_key: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    frontmatter_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=sa.text("'{}'::jsonb"),
    )
    manifest_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=sa.text("'{}'::jsonb"),
    )
    execution_mode: Mapped[str] = mapped_column(
        sa.String(16),
        nullable=False,
        server_default=sa.text("'SYNC'"),
    )
    instructions: Mapped[str] = mapped_column(
        sa.Text(),
        nullable=False,
        server_default=sa.text("''"),
    )
    default_script: Mapped[str | None] = mapped_column(sa.String(256))
    package_size: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    validation_status: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    validation_message: Mapped[str | None] = mapped_column(sa.Text())
    created_by: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    review_status: Mapped[str] = mapped_column(
        sa.String(16),
        nullable=False,
        server_default=sa.text("'APPROVED'"),
    )
    review_note: Mapped[str | None] = mapped_column(sa.Text())
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    reviewed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    submitted_by_user_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    submitted_agent_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    submitted_channel: Mapped[str | None] = mapped_column(sa.String(16))
    #: 冗余自 Skill，快照/执行时避免回查漂移。
    source: Mapped[str] = mapped_column(
        sa.String(16),
        nullable=False,
        server_default=sa.text("'ADMIN'"),
    )


class SkillDraft(StandardColumnsMixin, Base):
    """用户草稿元数据；文件内容在 Draft Store/PVC，revision 承担 CAS。"""

    __tablename__ = "skill_draft"
    __table_args__ = (
        sa.Index(
            "uq_skill_draft_tenant_owner_agent_key",
            "tenant_id",
            "owner_user_id",
            "agent_id",
            "key",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    #: 草稿归属的 Agent：存储路径按 tenant/user/agent 隔离，随 workspace 统一清理。
    agent_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    revision: Mapped[int] = mapped_column(
        sa.BigInteger(),
        nullable=False,
        server_default=sa.text("1"),
    )
    last_submitted_artifact_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    last_submitted_revision: Mapped[int | None] = mapped_column(sa.BigInteger())
    file_count: Mapped[int] = mapped_column(
        sa.Integer(),
        nullable=False,
        server_default=sa.text("0"),
    )
    total_size: Mapped[int] = mapped_column(
        sa.BigInteger(),
        nullable=False,
        server_default=sa.text("0"),
    )
    #: Draft Shell 测试占用（Console PG 行短事务权威；不参与 revision CAS/内容语义）。
    test_lease_owner_token: Mapped[str | None] = mapped_column(sa.String(128))
    test_execution_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    test_run_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    test_lease_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class AgentSkillBinding(StandardColumnsMixin, Base):
    __tablename__ = "agent_skill_binding"
    __table_args__ = (
        sa.Index(
            "uq_agent_skill_binding_agent_skill",
            "agent_id",
            "skill_id",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        {"schema": "control"},
    )

    agent_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(),
        sa.ForeignKey("control.agent_definition.id"),
        nullable=False,
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(),
        sa.ForeignKey("control.skill.id"),
        nullable=False,
    )
    sort_order: Mapped[int] = mapped_column(
        sa.Integer(),
        nullable=False,
        server_default=sa.text("0"),
    )


class SkillUserGrant(StandardColumnsMixin, Base):
    __tablename__ = "skill_user_grant"
    __table_args__ = (
        sa.Index(
            "uq_skill_user_grant_skill_user",
            "skill_id",
            "user_id",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index("ix_skill_user_grant_user_skill", "user_id", "skill_id"),
        {"schema": "control"},
    )

    skill_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(),
        sa.ForeignKey("control.skill.id"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(),
        sa.ForeignKey("control.platform_user.id"),
        nullable=False,
    )
    granted_by: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)


class SkillImportIdempotency(StandardColumnsMixin, Base):
    """按 (tenant, Idempotency-Key, endpoint) 记录导入首次结果，供重放返回。"""

    __tablename__ = "skill_import_idempotency"
    __table_args__ = (
        sa.Index(
            "uq_skill_import_idempotency_tenant_key_endpoint",
            "tenant_id",
            "idempotency_key",
            "endpoint",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    endpoint: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    response_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class ConfigAuditLog(StandardColumnsMixin, Base):
    __tablename__ = "config_audit_log"
    __table_args__ = (
        sa.Index(
            "ix_config_audit_log_resource_create_time",
            "resource_type",
            "resource_id",
            sa.text("create_time DESC"),
        ),
        sa.Index(
            "ix_config_audit_log_actor_create_time",
            "actor_user_id",
            sa.text("create_time DESC"),
        ),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    actor_user_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    resource_type: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    resource_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    action: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    before_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    trace_id: Mapped[str | None] = mapped_column(sa.String(64))
    source_ip: Mapped[str | None] = mapped_column(sa.String(64))


class AuditExportJob(StandardColumnsMixin, Base):
    """审计导出任务事实（API-05 创建）。

    `Idempotency-Key` 的唯一性由共享幂等表
    `control.skill_import_idempotency (tenant_id, idempotency_key, endpoint)`
    的 partial unique 承载（RULE-09），本表不重复承担该约束。
    """

    __tablename__ = "audit_export_job"
    __table_args__ = (
        sa.Index(
            "ix_audit_export_job_tenant_status_create_time",
            "tenant_id",
            "status",
            sa.text("create_time"),
        ),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    export_format: Mapped[str] = mapped_column(sa.String(8), nullable=False)
    # 与 API-01 一致的筛选条件（规范化后落库，同一份内容参与指纹）
    filters_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        sa.String(16),
        nullable=False,
        server_default=sa.text("'PENDING'"),
    )
    row_count: Mapped[int | None] = mapped_column(sa.BigInteger())
    artifact_ref: Mapped[str | None] = mapped_column(sa.String(256))
    error_code: Mapped[str | None] = mapped_column(sa.String(64))


class AgentDefinition(StandardColumnsMixin, Base):
    __tablename__ = "agent_definition"
    __table_args__ = (
        sa.Index(
            "uq_agent_definition_tenant_key",
            "tenant_id",
            "key",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index("ix_agent_definition_model_enabled", "model_id", "enabled"),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text())
    instructions: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    model_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(),
        sa.ForeignKey("control.model_definition.id"),
        nullable=False,
    )
    runtime_config: Mapped[dict[str, Any]] = mapped_column(
        "runtime_config_json",
        JSONB,
        nullable=False,
        server_default=sa.text("'{}'::jsonb"),
    )
    revision: Mapped[int] = mapped_column(
        sa.BigInteger(),
        nullable=False,
        server_default=sa.text("1"),
    )
    enabled: Mapped[bool] = mapped_column(
        sa.Boolean(),
        nullable=False,
        server_default=sa.text("true"),
    )


class ProjectPlatform(StandardColumnsMixin, Base):
    __tablename__ = "project_platform"
    __table_args__ = (
        sa.Index(
            "uq_project_platform_tenant_key",
            "tenant_id",
            "key",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index("ix_project_platform_adapter_key_enabled", "adapter_key", "enabled"),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    resolver_type: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    resolver_config_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    adapter_key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    adapter_config_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=sa.text("'{}'::jsonb"),
    )
    adapter_schema_version: Mapped[str] = mapped_column(
        sa.String(32),
        nullable=False,
        server_default=sa.text("'1'"),
    )
    credential_mode: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        sa.Boolean(),
        nullable=False,
        server_default=sa.text("true"),
    )
    auth_secret: Mapped[str | None] = mapped_column(sa.Text())


class UserCredentialRef(StandardColumnsMixin, Base):
    __tablename__ = "user_credential_ref"
    __table_args__ = (
        sa.Index(
            "uq_user_credential_ref_user_platform",
            "user_id",
            "platform_id",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(),
        sa.ForeignKey("control.platform_user.id"),
        nullable=False,
    )
    platform_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(),
        sa.ForeignKey("control.project_platform.id"),
        nullable=False,
    )
    credential_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=sa.text("'{}'::jsonb"),
    )
    credential_schema_version: Mapped[str] = mapped_column(
        sa.String(32),
        nullable=False,
        server_default=sa.text("'1'"),
    )
    status: Mapped[str] = mapped_column(
        sa.String(16),
        nullable=False,
        server_default=sa.text("'ACTIVE'"),
    )
    last_verified_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class SharedCredentialRef(StandardColumnsMixin, Base):
    __tablename__ = "shared_credential_ref"
    __table_args__ = (
        sa.Index(
            "uq_shared_credential_ref_platform_id",
            "platform_id",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index("ix_shared_credential_ref_platform_status", "platform_id", "status"),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    platform_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(),
        sa.ForeignKey("control.project_platform.id"),
        nullable=False,
    )
    credential_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=sa.text("'{}'::jsonb"),
    )
    credential_schema_version: Mapped[str] = mapped_column(
        sa.String(32),
        nullable=False,
        server_default=sa.text("'1'"),
    )
    status: Mapped[str] = mapped_column(
        sa.String(16),
        nullable=False,
        server_default=sa.text("'ACTIVE'"),
    )


class InboundAudit(StandardColumnsMixin, Base):
    """入站事件审计（设计 §3.3 / API-10）：接收 / 拒绝 / 失败各一条。

    **刻意没有自由 JSON 列** —— 字段全部枚举化，取件凭据（`aes_key`、媒体 URL）在结构上
    无处可放。RULE-secret-001 的审计腿因此由类型保证，而不是靠写入前的运行时脱敏。

    幂等由 partial unique `(tenant_id, channel, external_message_id, outcome)` 承载：企微会
    重投（与 E-07 同源），同一条消息的同一结局只留一行（RULE-data-001 的软删唯一口径）。
    索引按"某租户最近的入站事件"与"按消息 id 追一条"两种查法建。
    """

    __tablename__ = "im_inbound_audit"
    __table_args__ = (
        sa.Index(
            "ix_im_inbound_audit_tenant_create_time",
            "tenant_id",
            sa.text("create_time DESC"),
        ),
        sa.Index("ix_im_inbound_audit_external_message_id", "external_message_id"),
        sa.Index(
            "uq_im_inbound_audit_message_outcome",
            "tenant_id",
            "channel",
            "external_message_id",
            "outcome",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    channel: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    bot_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    external_message_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    external_user_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    #: RECEIVED / REJECTED / FAILED（设计 API-10 的三种结局）
    outcome: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    #: 拒绝/失败原因码（接收时为空串）—— 用户可见文案由消息目录取，不落在这里
    reason_code: Mapped[str] = mapped_column(
        sa.String(64), nullable=False, server_default=sa.text("''")
    )
    attachment_count: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, server_default=sa.text("0")
    )
    accepted_count: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, server_default=sa.text("0")
    )
    total_bytes: Mapped[int] = mapped_column(
        sa.BigInteger(), nullable=False, server_default=sa.text("0")
    )
    trace_id: Mapped[str | None] = mapped_column(sa.String(64))


class ArtifactDeliveryAudit(StandardColumnsMixin, Base):
    """交付审计（设计 §3.3 / API-03）："谁在何时把哪个产物交付给哪个路由、结果如何"。

    **与 `InboundAudit` 刻意不同形**：路由用 `(channel, route_key)` 而不是
    `channel + bot_id + external_user_id`。`route_key` 是适配器产出的**可读不透明串**
    （企微 = `{bot_id}:{userid}`，未来 web chat = `session:{id}`）—— 接 web chat 时那一列
    仍然填得出真值，而渠道私有的两列会当场填不出。不一致是**有意的**（上期已归档的表不动）。

    **没有自由 JSON 列**：交付凭据与取件令牌在结构上无处可放（RULE-secret-001 的审计腿）。

    幂等键 = **partial unique `(tenant_id, artifact_id, route_key)`**（设计 §3.3 的权威定义）：
    "同一**产物**对同一**路由**只交付一次"。刻意**不含** `delivery_key`（会话内与后台是两条
    传输路径，但"某产物已交付给某路由"是同一个事实）与 `outcome`（它是该行的**当前状态**：
    失败重试成功 = 更新同一行，而不是新增一行）。
    """

    __tablename__ = "artifact_delivery_audit"
    __table_args__ = (
        sa.Index(
            "ix_artifact_delivery_audit_tenant_time",
            "tenant_id",
            sa.text("create_time DESC"),
        ),
        sa.Index("ix_artifact_delivery_audit_artifact", "artifact_id"),
        sa.Index("ix_artifact_delivery_audit_route", "tenant_id", "channel", "route_key"),
        sa.Index("ix_artifact_delivery_audit_delivery_key", "delivery_key"),
        sa.Index(
            "uq_artifact_delivery_audit_target",
            "tenant_id",
            "artifact_id",
            "route_key",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: 被交付的产物。control 与 runtime 是**不同 Owner Schema** ⇒ 只做逻辑 UUID 引用，不建物理 FK
    artifact_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    channel: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    #: 适配器产出的可读不透明串；**刻意不拆成渠道私有列**（见类文档）
    route_key: Mapped[str] = mapped_column(sa.String(256), nullable=False)
    #: 传输层幂等键（调用方给出）：留痕用，**不参与唯一约束**
    delivery_key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    #: DELIVERED / FAILED / DEGRADED；`DELIVERED` 是终态，不被后续写覆盖
    outcome: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    reason_code: Mapped[str] = mapped_column(
        sa.String(64), nullable=False, server_default=sa.text("''")
    )
    trace_id: Mapped[str | None] = mapped_column(sa.String(64))


class PlatformSetting(StandardColumnsMixin, Base):
    """平台设置版本表（设计 §3.3 / ADR-02）：append-only 的权威设置源。

    每次保存插入一行新版本，当前版本 = 该租户最大 `revision`（`revision` 从 1 起）；
    `settings_json` 存整份设置文档，唯一查询键是独立的 `tenant_id + revision` 两列。

    乐观并发**不用行锁**：落败的 `INSERT (tenant_id, revision=expected+1)` 撞
    `uq_platform_setting_tenant_revision`（partial unique `WHERE is_deleted = false`）
    即返回版本冲突。

    `actor_user_id` 是 `console_account.id` 的**逻辑引用，不建物理 FK**：版本行不可变、
    永不清理，物理 FK 会把保存过设置的管理员账号永久钉住；同 Schema 的既有先例为
    ``ConfigAuditLog.actor_user_id``。
    """

    __tablename__ = "platform_setting"
    __table_args__ = (
        sa.Index(
            "uq_platform_setting_tenant_revision",
            "tenant_id",
            "revision",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        # 读当前版本 / 版本历史分页；`sa.column` 形式的 DESC 让 model 与迁移建出的
        # `(tenant_id, revision DESC)` 在反射下同形（`sa.text` 形式会被比对丢掉该列）。
        sa.Index("ix_platform_setting_tenant_revision_desc", "tenant_id", sa.desc(sa.column("revision"))),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    revision: Mapped[int] = mapped_column(sa.BigInteger(), nullable=False)
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: 保存者（`console_account.id` 的逻辑引用；未认证写入路径留空）
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())


class PlatformSettingIdempotency(StandardColumnsMixin, Base):
    """按 (tenant, Idempotency-Key, endpoint) 记录平台设置首次提交结果，供重放返回。

    与 `SkillImportIdempotency` 同形；`endpoint` 存路由路径（save/restore），partial unique
    `(tenant_id, idempotency_key, endpoint) WHERE is_deleted = false` 兜底并发提交。
    """

    __tablename__ = "platform_setting_idempotency"
    __table_args__ = (
        sa.Index(
            "uq_platform_setting_idempotency_tenant_key_endpoint",
            "tenant_id",
            "idempotency_key",
            "endpoint",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    endpoint: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    response_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class ModelQuotaGroup(StandardColumnsMixin, Base):
    """共享账号额度组（设计 §3.3）：**多个物理 Key 共用一个供方账号额度**。

    额度按账号归属声明，不按 Key 数乘算——同账号加 Key 不增加预算，多个部署共享本行的
    rpm/tpm/max_inflight。`rpm`/`tpm` 为 `NULL` 表示该窗口不设上限（不是"零额度"）。

    `(tenant_id, id)` 唯一约束是 `model_credential` 复合 FK 的目标（PG 要求 FK 目标列唯一）。
    """

    __tablename__ = "model_quota_group"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "id", name="uq_model_quota_group_tenant_id_id"),
        sa.Index(
            "uq_model_quota_group_tenant_key",
            "tenant_id",
            "key",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.CheckConstraint("max_inflight > 0", name="max_inflight"),
        sa.CheckConstraint("rpm IS NULL OR rpm > 0", name="rpm"),
        sa.CheckConstraint("tpm IS NULL OR tpm > 0", name="tpm"),
        sa.CheckConstraint("revision >= 1", name="revision"),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    #: 保守滚动 60 秒窗口的请求数上限；`None` = 不设上限
    rpm: Mapped[int | None] = mapped_column(sa.BigInteger())
    #: 同一窗口的 token 上限；`None` = 不设上限
    tpm: Mapped[int | None] = mapped_column(sa.BigInteger())
    max_inflight: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    revision: Mapped[int] = mapped_column(
        sa.BigInteger(),
        nullable=False,
        server_default=sa.text("1"),
    )


class ModelCredential(StandardColumnsMixin, Base):
    """物理模型凭据（设计 §3.3）：**一把真实 Key 一行**，身份不随模型/用量拆分。

    去重身份 = `(tenant_id, provider_key, api_key_digest)`（partial unique）。`api_key_digest`
    只是 SHA-256 摘要，用于识别"同一把物理 Key 被登记两次"；明文仍在 `api_key`，仅受信解析
    进入调用内存。轮换更新同一身份（本行），旧计量不因为换值而清零。

    `api_key` 带自定义 `__repr__`：`repr()`/异常文本不会带出密钥（RULE-secret-001 的类型腿）。

    `(tenant_id, quota_group_id)` 复合 FK：额度组与凭据必须同租户，跨租户归属在数据库层失败。
    """

    __tablename__ = "model_credential"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "id", name="uq_model_credential_tenant_id_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "quota_group_id"],
            ["control.model_quota_group.tenant_id", "control.model_quota_group.id"],
            name="fk_model_credential_tenant_quota_group",
        ),
        sa.Index(
            "uq_model_credential_tenant_key",
            "tenant_id",
            "key",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index(
            "uq_model_credential_tenant_provider_digest",
            "tenant_id",
            "provider_key",
            "api_key_digest",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.CheckConstraint("max_inflight > 0", name="max_inflight"),
        sa.CheckConstraint("revision >= 1", name="revision"),
        sa.CheckConstraint("api_key_digest ~ '^[0-9a-f]{64}$'", name="api_key_digest"),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    #: 供方标识；必须与引用它的 `model_definition.provider_key` 一致
    provider_key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    base_url: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    #: 明文密钥：仅受信解析进入调用内存，不进日志/审计/快照/响应
    api_key: Mapped[str] = mapped_column(sa.Text(), nullable=False)
    #: 明文密钥的 SHA-256 十六进制摘要（64 位小写），仅用于去重
    api_key_digest: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: 共享账号额度组；`None` = 该 Key 独占自己的额度
    quota_group_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    max_inflight: Mapped[int] = mapped_column(sa.Integer(), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        sa.Boolean(),
        nullable=False,
        server_default=sa.text("true"),
    )
    revision: Mapped[int] = mapped_column(
        sa.BigInteger(),
        nullable=False,
        server_default=sa.text("1"),
    )

    def __repr__(self) -> str:
        """只列身份字段：`api_key`/`base_url` 不参与，repr 与异常文本不会带出凭据。"""
        return (
            f"ModelCredential(id={self.id!r}, tenant_id={self.tenant_id!r}, "
            f"key={self.key!r}, provider_key={self.provider_key!r})"
        )


class ModelDeployment(StandardColumnsMixin, Base):
    """模型成员（设计 §3.3）：逻辑模型 ↔ 物理凭据的**关系行**，不复制密钥。

    同一逻辑模型可以有多个成员（加权均衡），但**同一凭据只能挂一次**
    （partial unique `(tenant_id, model_id, credential_id)`）；`key` 是成员在本模型内的稳定名。
    协议/型号/参数继承逻辑模型，成员不另存一份。

    `(tenant_id, model_id)` 与 `(tenant_id, credential_id)` 复合 FK：成员、模型、凭据必须
    同租户，跨租户归属在数据库层失败。
    """

    __tablename__ = "model_deployment"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "id", name="uq_model_deployment_tenant_id_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "model_id"],
            ["control.model_definition.tenant_id", "control.model_definition.id"],
            name="fk_model_deployment_tenant_model_definition",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "credential_id"],
            ["control.model_credential.tenant_id", "control.model_credential.id"],
            name="fk_model_deployment_tenant_model_credential",
        ),
        sa.Index(
            "uq_model_deployment_tenant_model_credential",
            "tenant_id",
            "model_id",
            "credential_id",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.Index(
            "uq_model_deployment_tenant_model_key",
            "tenant_id",
            "model_id",
            "key",
            unique=True,
            postgresql_where=sa.text("is_deleted = false"),
        ),
        sa.CheckConstraint("weight BETWEEN 1 AND 100", name="weight"),
        sa.CheckConstraint("revision >= 1", name="revision"),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    key: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    model_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    credential_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), nullable=False)
    #: 加权均衡权重（1..100）
    weight: Mapped[int] = mapped_column(
        sa.Integer(),
        nullable=False,
        server_default=sa.text("1"),
    )
    enabled: Mapped[bool] = mapped_column(
        sa.Boolean(),
        nullable=False,
        server_default=sa.text("true"),
    )
    revision: Mapped[int] = mapped_column(
        sa.BigInteger(),
        nullable=False,
        server_default=sa.text("1"),
    )


class AuthCacheSyncState(StandardColumnsMixin, Base):
    """认证缓存同步协调状态（设计 §3.3 认证缓存 / §管理变更的同步失效协议）。

    每个 `(tenant, scope)` 一行：

    - `scope="TENANT"` 是租户级屏障协调行：记录在途失效的 `operation_id`、阶段
      （两态 `PREPARING` → `READY`；`COMMITTED` 只在"回填 CAS + 版本比对"完整形态才需要，
      本实现不写入）、影响范围、随机 `cache_fence`。恢复器重启后把非 `READY` 行重放并收敛到
      `READY`，期间维持屏障关闭。
    - `scope="PLATFORM"` 记录某平台的非密 `policy_epoch` 与可用性；配置轮换激活时换 epoch。
      注意：MSSWWEB 热路径本期走 plain 键、不消费 epoch，见设计 §3.1.2 已知取舍。

    本表**不存因子或 token**：`policy_epoch` 是不可逆的激活版本，协调行只带 id 与计数。
    """

    __tablename__ = "auth_cache_sync_state"
    __table_args__ = (
        sa.Index(
            "uq_auth_cache_sync_state_tenant_scope",
            "tenant_id",
            "scope",
            "scope_key",
            unique=True,
        ),
        {"schema": "control"},
    )

    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: `TENANT` = 租户屏障协调行；`PLATFORM` = 某平台激活状态。
    scope: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    #: TENANT 行为空串；PLATFORM 行为 `platform_key`。
    scope_key: Mapped[str] = mapped_column(
        sa.String(64), nullable=False, server_default=sa.text("''")
    )
    #: 屏障阶段（仅 TENANT 行有意义）：两态 `PREPARING` / `READY`（不写入 `COMMITTED`）。
    phase: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, server_default=sa.text("'READY'")
    )
    #: 在途失效的 operation id；空闲/READY 时为空。
    operation_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    #: 随机 fence，每次失效轮换，用于拒绝更早的回源回填。
    cache_fence: Mapped[str | None] = mapped_column(sa.String(64))
    #: 在途变更范围，如 `{"users": [...]}`、`{"kind": "agent", "id": ...}`。
    affected_scope: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    #: 平台非密激活版本（仅 PLATFORM 行）。
    policy_epoch: Mapped[str | None] = mapped_column(sa.String(64))
    #: 平台可用性（仅 PLATFORM 行）。
    available: Mapped[bool] = mapped_column(
        sa.Boolean(), nullable=False, server_default=sa.text("true")
    )
    #: 恢复计数：该 scope 被协调器重建的次数。
    recovery_count: Mapped[int] = mapped_column(
        sa.Integer(), nullable=False, server_default=sa.text("0")
    )
    #: 最近一次失败原因（便于 API-26 展示、运维排查）。
    last_error: Mapped[str | None] = mapped_column(sa.String(512))
