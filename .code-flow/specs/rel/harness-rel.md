---
{
  "description": "关系变更与审计",
  "next_rule": 3
}
---

# harness-rel

## Rules

- [RULE-rel-001] 关系类修改使用单关系 POST/DELETE 并由独立事务完成；禁止用全量 PUT 覆盖整个关系集合。

- [RULE-002] 审核开关（全局 mode、各域档位 mode_skill/mode_chat/mode_task/mode_egress、on_unavailable）经单一配置解析器读取（本期为平台/环境变量，多租户运行期设置后置），随 Run 快照冻结只影响新 Run；审核优先级为全局 OFF 总闸 ＞ Run high ＞ 域档位 ＞ 全局兜底；HIGH_RISK_ONLY 仅 skill 域合法，配到其它域启动失败。任何模式/降级策略变更须落审计（操作者/时间/变更前后值），宽松档（OBSERVE/OFF/FAIL_OPEN）另打高危告警。

## Conventions

Console 侧关系变更的三条稳定口径：

- **每次关系变更必须与业务变更同一事务写 `control.config_audit_log`**：审计与业务改动共用同一 session（`AuditService` 复用调用方 session，写入委托 api-kit 的 `write_config_audit`，`application/audit_service.py`），并在同一动作内落 `action` 与关系快照（`after`）。审计行缺失或落在另一个事务里，一旦业务回滚就会留下孤儿审计 / 一旦审计失败就读不到变更。
  - ✅ Agent→MCP 解绑：`action="REVOKE"` + before/after 快照（`application/agent_mcp_service.py`）；Skill 绑定/授权同款（`application/skill_service.py`）
  - ❌ 只改 `is_deleted` 不留审计行
  - 登记缺口（代码证实、快照缺位）：User→Agent 授权仍写 `before=None`——只能看到结果态、无法对账「改前是什么」（`application/grant_service.py` 的 `_record_audit`）
- **解除关系的幂等语义按端点分叉，同一关系的两入口必须一致声明**：Agent 侧 `DELETE /agents/{id}/users/{uid}` 幂等成功（关系不存在也返回成功），User 侧 `DELETE /users/{id}/agents/{aid}` 关系不存在时抛 `COMMON_NOT_FOUND`（`api/agents.py` 传 `idempotent=True` vs `api/users.py` 用默认值；分叉点在 `application/grant_service.py` 的 `revoke`）。
  - ✅ 调用 `GrantService.revoke` 时显式声明 `idempotent=`；❌ 一个入口成功、另一个 404 而无测试钉死
- **重新绑定已软删的关系必须「复活」原行，不得插新行**：`find_any` → `is_deleted=False` + 刷新 `update_time`（必要时更新 `sort_order`），复用同一 id；partial unique `WHERE is_deleted=false` 正是为这套复活模式留位，直接 `add(新行)` 会因旧行已软删而绕过唯一约束，产生同关系的重复行（`application/skill_service.py`、`application/grant_service.py`；索引见 `infrastructure/models/control.py`、`infrastructure/models/mcp.py`）。
  - ✅ `find_any` → 复用同一 id；❌ `self._session.add(AgentSkillBinding(...))`（软删旧行仍在盘）

## Avoid

- 违反上述任一规则的实现必须修复；与此 Spec 冲突的文档以本 Spec 与 `docs/` V1.4 为准。

## Applied Deltas

- {"source":"2026-11-25/mss-command-inspector-integration/mss-command-inspector-integration.md#TASK-007#DELTA-001","op":"add","rule":"RULE-002","payload_sha256":"c32d4911f0ed296222c6a2b740a4f1e66e28791f40e3daa946f74905337b9dc8","at":"2026-12-12T14:57:03.226Z"}

- {"source":"2026-12-14/high-risk-skill-scoped-adjudication/high-risk-skill-scoped-adjudication.md#TASK-001#DELTA-001","op":"update","rule":"RULE-002","payload_sha256":"6635397bb2c5b10f79fefe670bcab32cfe3e109233d3fbbb29c67ec1a32d4600","at":"2026-12-23T07:40:04.938Z"}
