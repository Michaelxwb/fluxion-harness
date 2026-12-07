---
name: daily-duty-report-mssp-local
description: "按客户名称或 ID 和日期查询安全事件数量、二级类型并生成日报（Smoke 测试平台 MSSP 端点）。支持只查事件数量和二级类型、不生成附件；平台定时任务按已绑定企微身份默认投递，Skill 不自己发企微。"
invocation_contract:
  version: 1
  invocation: argv
  schema:
    type: object
    properties:
      company-id:
        type: string
        pattern: "^[0-9]+$"
        description: "客户数字 ID，例如 22921947；与 customer 二选一"
      customer:
        type: string
        description: "客户名称或数字 ID，例如 河北机电；与 company-id 二选一"
      date:
        type: string
        format: date
        description: "报告日期 YYYY-MM-DD；缺省昨天"
      no-wecom-push:
        type: boolean
        description: "存在时跳过企微群查询"
      events-only:
        type: boolean
        description: "只输出客户、日期、安全事件总数和二级类型，不生成日报/附件；取数失败时以平台错误退出"
    additionalProperties: false
---

# 本地值守日报（Smoke 测试平台 MSSP 端点）

这是 `skills/` 下的**手动验证用 Skill**，不是生产 Skill：

- 与 `daily-duty-report-mssp` 同形态：`scripts/run.py` 保留 argparse 入口，
  `scripts/cron_entry.py` 读 stdin，二者共用 `scripts/report.py`。
- 只访问本仓库共享 fake 平台的 MSSP 端点（`tools/fake-business-platform` 的 `platform`
  服务，和 Console 里的 Smoke 测试平台同一地址），**不访问内网、不需要 session-manager、
  不依赖 requests**；xlsx 附件使用平台已有的 openpyxl。
- `muad.skill.json` 的 `platforms` 是 `smoke_platform`：直接绑定 Console 里已有的
  Smoke 测试平台，不需要新建 MSSP 平台配置。
- 报告是简化版：头三项计数、外部威胁趋势、威胁实体、安全事件、真实 xlsx 附件。
  附件是按真实 Skill 形态生成的 `.xlsx`（威胁实体列表 + 事件列表；无可导出行时不生成）。

## 前置：启动共享 fake 平台

```bash
# 共享 platform 服务（18080）：smoke-platform / MSSW / MSSP 端点同一进程
./tools/fake-business-platform/services.sh start platform
```

默认固定 Host / CSRF / 客户路由：

| 项 | 值 |
|---|---|
| Host | `soar-inner.sangfor.com.cn` |
| CSRF 头 | `X-CSRFToken: 6c5c52cd-3ebb-47e2-946c-15c2569836e7` |
| 客户路由 | `X-MSSW-Company-Id: <company_id>`（api-proxy 必带） |

fixtures 见 `tools/fake-business-platform/fixtures/mssp.json`。
`MSSP_BASE_URL` / `MSSP_HOST_HEADER` / `MSSP_CSRF_TOKEN` 可覆盖默认值。

## 入口 1：argparse

```bash
MSSP_BASE_URL=http://127.0.0.1:18080 \
SKILL_OUTPUT_DIR=/tmp/mssp-report \
python3 scripts/run.py --company-id 1001 --date 2026-11-18 --no-wecom-push
```

参数：

- `--company-id` / `--customer`：二选一。`--company-id` 为数字客户 ID；`--customer` 支持客户名称，脚本会查客户目录解析 ID，多候选时返回候选列表。
- `--date`：`YYYY-MM-DD`，缺省昨天。
- `--no-wecom-push`：跳过只读的企微群查询。
- `--events-only`：只输出客户、日期、安全事件总数和二级类型；不生成日报正文和附件。事件接口失败时直接以平台错误退出，便于上游展示真实业务码。

```bash
MSSP_BASE_URL=http://127.0.0.1:18080 \
python3 scripts/run.py --customer 河北机电 --date 2026-11-18 --events-only
```

输出示例：

```text
【安全事件统计】
客户：河北机电职业技术学院（1001）
日期：2026-11-18
安全事件总数：13
二级类型：暴力破解 8；可疑外联 5
```

## 入口 2：stdin

兼容 Fire 信封与直接业务输入：

```bash
echo '{"mode":"SKILL_PLAN","skill_id":"daily-duty-report-mssp-local",
       "input":{"company_id":"1001","date":"2026-11-18","no_wecom_push":true},
       "context":{}}' | python3 scripts/cron_entry.py

echo '{"company_id":"1001","date":"2026-11-18","no_wecom_push":true}' \
  | python3 scripts/cron_entry.py
```

业务字段优先级：`input` > `context` > 顶层。缺 `company_id` 时退出码 2，
stderr 输出通用错误封套；平台细节放在 `platform`，例如：
`{"error":{"code":"SKILL_EXECUTION_FAILED","message":"接口返回错误","message_key":"skill.error.fetch_failed","platform":{"code":"9002","message":"权限不足"}}}`。

## 输出

stdout 只有正文；诊断走 stderr。正文结构：

```text
【深信服MSS每日总结-YYYYMMDD】
尊敬的客户，您好，… 安全运营值守情况如下：
安全运营中心主动分析组件上报安全日志N条，分析研判安全告警N条，生成有效事件N条，详情如下：

1、外部威胁：
{两期为零 / 上期为零 / 上升 / 下降 / 持平}
2、威胁实体处置：
{disabled / mock / security}
3、安全事件：
{空态或 top5}
附件：《安全事件及威胁实体封堵列表-YYYYMMDD.xlsx》
```

落盘目录：`$SKILL_OUTPUT_DIR/值守日报存档/<客户名>_<客户ID>/<日期>/`
（未设置 `SKILL_OUTPUT_DIR` 时是当前目录 `.skill-output/`），含 `report.txt`
与真实 xlsx 附件。

## 自然语言参数（平台调度）

用户不需要说内部参数。把口语映射到：

| 用户说法 | 参数 |
|---|---|
| “客户 1001” | `company_id=1001` |
| “河北机电” | `customer=河北机电`（自动解析客户 ID） |
| “2026-11-18 的值守日报” / “昨天的日报” | `date=2026-11-18` |
| “只看今天的事件数量/二级类型” | 加 `events_only=true`，不生成日报 |
| “按默认方式发我” | 平台按已绑定 IM 身份默认投递；Skill 不自己发企微 |

平台调度会设置 `MUAD_TASK_ID`，此时 `run.py` / `cron_entry.py` 自动跳过 Skill
自己的企微查群/推送，避免和平台投递重复。手工 CLI 仍可显式测试 `--no-wecom-push`
之外的行为。

## 手动验证和故障排查

平台启动、具名失败场景、故障注入和复位步骤见 `tools/fake-business-platform/README.md`。
