# business-skill-python

新平台业务 Skill 的最小模板：

```text
<skill-name>/
├── SKILL.md              # 必需
├── muad.skill.json       # 平台 key / entrypoint / author
├── scripts/run.py        # 业务脚本
└── references/           # 可选
```

要点：

- 默认入口契约是 `argv`：`--company-id` 必填纯数字，`--no-wecom-push` 为存在型布尔开关（裸 flag / 省略）；未知参数、位置参数、`--flag=true` 等 CLI 解析失败也输出 `INVALID_ARGUMENTS` 信封并非零退出。
- 平台登录态只从 `session-manager get-state` 来；不要写死 baseUrl/Cookie/CSRF。
- 交付物只写 `SKILL_OUTPUT_DIR`；状态/缓存/原始响应/过程 JSON 写 `SKILL_DATA_DIR`；临时文件只写 `/tmp`。输出目录里每个文件都会变成用户附件；共享状态原子替换并做并发版本检查/互斥。
- 真实失败最后一条 stderr JSON 为 `{"ok":false,"error":{"code":非空,"message":安全,"retryable":布尔}}` 并非零退出；大结果输出有界摘要并把完整结果作为附件；必要交付失败不得报已交付；成功 stdout 只保留一个 JSON。
- Skill 自带业务配置/密钥可随包或 `SKILL_DATA_DIR` 独立子目录提供，不按平台凭据拒绝；平台 Owner 凭据不得进入包/共享目录/日志。
- 多 Phase 的旧 Skill 用一层薄分发器（见 `docs/operations/legacy-skill-migration.md`），不要让模型在多个执行入口之间做选择；统一入口是 `execute(target="skill")`。
