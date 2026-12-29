from fastapi import APIRouter, Depends

from .accounts import router as accounts_router
from .agents import router as agents_router
from .artifacts import router as artifacts_router
from .audits import router as audits_router
from .auth import public_router as auth_public_router
from .auth import router as auth_router
from .credentials import router as credentials_router
from .deps import get_current_account, require_admin
from .external_platforms import router as external_platforms_router
from .internal_artifacts import router as internal_artifacts_router
from .internal_channel import router as internal_channel_router
from .internal_model_control import router as internal_model_control_router
from .internal_platform_settings import router as internal_platform_settings_router
from .internal_runtime import router as internal_runtime_router
from .internal_skill_drafts import router as internal_skill_drafts_router
from .learning import router as learning_router
from .mcp_servers import router as mcp_servers_router
from .model_resources import quota_router as model_quota_groups_router
from .model_resources import router as model_resources_router
from .models import router as models_router
from .overview import router as overview_router
from .platform_adapters import router as platform_adapters_router
from .platform_settings import admin_router as platform_settings_admin_router
from .platform_settings import router as platform_settings_router
from .platform_test import router as platform_test_router
from .platforms import router as platforms_router
from .runs import router as runs_router
from .schedules import router as schedules_router
from .security import require_csrf
from .skills import router as skills_router
from .tasks import router as tasks_router
from .usage import router as usage_router
from .users import router as users_router
from .webchat_auth import public_router as webchat_auth_public_router

router = APIRouter()
router.include_router(auth_public_router)
# CHAT 公开认证面（API-04）：与管理登录守卫完全分离，只认独立 CHAT 凭据（TASK-042）。
router.include_router(webchat_auth_public_router)

authenticated = APIRouter(dependencies=[Depends(get_current_account), Depends(require_csrf)])
authenticated.include_router(auth_router)
authenticated.include_router(agents_router)
authenticated.include_router(models_router)
authenticated.include_router(platform_adapters_router)
authenticated.include_router(platforms_router)
authenticated.include_router(platform_settings_router)
authenticated.include_router(platform_test_router)
authenticated.include_router(skills_router)
authenticated.include_router(audits_router)
authenticated.include_router(mcp_servers_router)
authenticated.include_router(overview_router)
authenticated.include_router(usage_router)
authenticated.include_router(tasks_router)
authenticated.include_router(schedules_router)
# Run 属 Runtime（`runtime.*`），Console 只做只读聚合投影；见 `api/runs.py` 的模块 docstring。
authenticated.include_router(runs_router)
router.include_router(authenticated)

admin = APIRouter(dependencies=[Depends(require_admin), Depends(require_csrf)])
admin.include_router(accounts_router)
admin.include_router(users_router)
# 外部平台元数据与入口候选（API-17/19）：仅 ADMIN，只读，不含任何验签因子。
admin.include_router(external_platforms_router)
admin.include_router(learning_router)
# 凭据类管理仅 ADMIN（13-console-auth 设计 §2.4：前端隐藏 + 后端 403 兜底）。
admin.include_router(credentials_router)
# 平台设置的读写/历史/回滚仅 ADMIN（平台设置是面向管理员的运维面）。
admin.include_router(platform_settings_admin_router)
# 模型凭据管理仅 ADMIN（API-16「ADMIN 维护」；读取仅 configured，写要 CSRF）。
admin.include_router(model_resources_router)
# 共享账号额度组管理仅 ADMIN（API-02「ADMIN 维护」；删除被引用项明确冲突）。
admin.include_router(model_quota_groups_router)
# UNKNOWN 管理结算（API-30）仅 ADMIN（写请求带 CSRF）。
admin.include_router(internal_model_control_router)
router.include_router(admin)

router.include_router(internal_runtime_router)
router.include_router(internal_channel_router)
router.include_router(internal_artifacts_router)
router.include_router(internal_platform_settings_router)
router.include_router(internal_skill_drafts_router)
# 取件端点**不在** authenticated/admin 组里：它的调用方可能没有 Console 会话（签名令牌路径）。
# 鉴权在路由内部二选一完成，见 `artifacts.authorize_artifact_fetch`。
router.include_router(artifacts_router)
