# 长 IO / 输出复制 / 共享树基线（TASK-010：I03/I04/I07）

复跑命令：

```bash
uv run python scripts/capacity/long_io_skill_measurements.py --json-out /tmp/long-io.json
# 可选：在验收栈测量真实 lease 事务往返（不写入仓库，不回显连接串）
MUAD_CAPACITY_DATABASE_URL='postgresql+asyncpg://...' \
  uv run python scripts/capacity/long_io_skill_measurements.py --json-out /tmp/long-io.json
```

## 本地基线（2026-12-24，macOS APFS 同设备，Python 3.12.13）

默认参数：I03 16 MiB × 5；I04 4×4 MiB + 100×64 KiB，并发 4；I07 100 文件 / 747,520 B。

| 项 | 实测 | 结论 |
|---|---|---|
| I03 `copy_stream_to_temp`（1 MiB 分块 + sha256） | P50 6.955 ms / P95 7.363 ms；CPU 0.00698 s；哈希/逻辑读各 16 MiB | 保持默认 |
| I03 `sendfile` | 不支持：macOS 返回 ENOTSOCK（仅支持 socket） | 不启用 |
| I03 `copy_file_range` | 本平台无 `os.copy_file_range` | 不启用 |
| I03 篡改校验 | 错 checksum 抛 `ArtifactContentMismatch` | 校验语义保持 |
| I04 基线并发 1 | P50 0.200 ms / P95 0.298 ms；吞吐 616 MB/s；线程等待 P95 0.018 ms | — |
| I04 并发 4 | P50 0.374 ms / P95 3.085 ms（尾比 10.34）；吞吐 1035 MB/s（增益 1.68×）；线程等待 P95 0.043 ms；事件循环 lag 最大 0.86 ms；CPU 0.0399 s；峰值 RSS 98.3 MB；哈希 23.3 MB | 尾延迟升高但吞吐同步提升（增益 ≥1.2），按门禁未判定为争抢；不新增限流 |
| I04 取消等待 | 0.049 ms 退出 await；暂存不持 DB 连接（append 按 I06 设计保留 pinned 连接 + advisory lock） | 保持现状 |
| I07 单树扫描 | 100 文件 747,520 B：P50 5.118 ms / P95 6.788 ms；CPU 0.0378 s；`file_limit=50` 早停返回 51 行且 `truncated=true` | 记录基线 |
| I07 边界 | `data/` 同 Agent 跨执行共享；`outputs/<execution_id>/` 按执行隔离；跨 Agent 路径不同；`skill-drafts`/`draft-tests` 仍对正式沙箱隐藏；TTL 30 天策略/凭据按执行注入策略未改动 | 不迁移策略 |
| I07 租约往返 | 本地未启动 PG（`measured=false`，原因已记录）；验收栈可用 `MUAD_CAPACITY_DATABASE_URL` 复跑真实事务往返 | 目标/验收环境复测 |

## 门禁与决策

- **I03 复制方式**：仅当校验语义等价、篡改拒绝保持、目标 NFS 跨卷行为已验证且 P95 总耗时净收益 ≥ 25% 时，才另立任务评审启用内核路径。本地无跨卷证明且内核路径不可用/未验证，**决策：保持 `copy_stream_to_temp` 默认，生产路径不变**。
- **I04 并发**：尾比 ≥ 4 且吞吐增益 < 1.2 才判定争抢并要求评审限流。本次并发下吞吐提升、等待与事件循环 lag 很小，**决策：保持 `asyncio.to_thread` 现状，不新增限流/配置**。
- **I07 共享树**：**决策：仅记录基线，不改 TTL/租约/共享/凭据隔离策略**；真实 lease 往返在验收栈复跑并纳入 V01/FEAT-21 报告。
- **边界声明**：本地同设备数字不代表目标 NFS 或生产容量；`sendfile`/`copy_file_range` 的目标平台支持需在 Linux/NFS 上重新测量。

自动化契约：`tests/capacity/test_long_io_skill_measurements.py`（本地产出样本、P50/P95、CPU/内存、哈希字节、锁状态、取消等待与决策门禁）。
