# 工作区获取优化的独立对照

**结论**　已有工作区两轮积压的每成功逻辑块都下降，合计降 2.23%。积压吞吐下降 1.95%，固定到达的块数变化方向不一致，共享目录成本上升。未通过零回退验收。

比较只含租约持权保护的 Guard 与另加获取优化的 Acquire，单独核 TASK-013 的增量。运行顺序为 Guard、Acquire、Acquire、Guard。每轮基于同一模板新建隔离库，复用[基线](codebase-simplification.baseline.md)的真实 bwrap、工作区目录、配额、固定任务计划和四 Worker 副本。两版本各 896/896 成功，全部一次领取、一次终态、回显和文件用量正确、租约已释放。包含每轮 64 条预热，预热不并入业务。两组积压每轮各 160 条。每秒放行 8 条只指到达速率，吞吐包含排空。

| 场景与每版样本数 | 逻辑块/成功 | 配对块差（正序 / 反序） | 成功/秒 | P50 ms | P95 ms | P99 ms | CPU ms/成功 | WAL B/成功 |
|---|---|---|---|---|---|---|---|---|
| 固定放行 96 | 1,471.83 → 1,462.45 | -61.69 / +42.92 | 0.4663 → 0.4808 | 53,803.46 → 55,697.32 | 113,631.35 → 105,121.99 | 114,982.60 → 106,305.16 | 7,067.82 → 7,097.45 | 11,862.67 → 12,789.58 |
| 积压 640 | 1,222.52 → 1,195.24 | -25.93 / -28.64 | 0.5407 → 0.5302 | 166,351.44 → 171,798.29 | 292,626.88 → 291,066.50 | 304,243.05 → 302,885.43 | 7,356.74 → 7,450.41 | 18,719.09 → 18,392.65 |
| 共享 16 | 1,138.62 → 1,162.06 | -43.00 / +89.88 | 0.5162 → 0.5169 | 10,686.88 → 10,134.28 | 15,478.66 → 15,862.40 | 15,478.66 → 15,862.40 | 5,810.03 → 5,657.90 | 9,006.50 → 8,650.50 |
| 首次 16 | 1,229.75 → 697.88 | -1094.25 / +30.50 | 0.6238 → 0.6174 | 10,016.73 → 10,626.98 | 15,218.29 → 14,723.43 | 15,218.29 → 14,723.43 | 5,522.59 → 5,659.58 | 55,281.50 → 51,440.50 |

按总成功除总墙钟，合并同场景逐条延迟取最近秩。配对块差按候选减前值。固定放行每秒逻辑块 686.34 → 703.08，积压每秒逻辑块 661.01 → 633.66。整轮配对有放回抽两次，枚举 4 种取法。只有两对，方向和区间用于检查可重复性，不作显著性推断。见[各轮与累计](codebase-simplification.013-WS.csv)、[逐指标、领取至终态、压力和配对范围](codebase-simplification.013-WS-pairs.csv)。

## 成本归属

- [存储级短事务](codebase-simplification.013-pg.csv)与[原始记录](codebase-simplification.013-pg.json)单列。Worker 正常获取从 7 条业务语句降至 3 条。锁后独立授租和配额聚合保留。租约比较失败时沿用原持权保护。
- [含工作区表的指纹合计](codebase-simplification.013-WS-workspace.csv)从建库到拆除前统计，包含预建、清理与对账。两版共 9,102 → 5,520 次，80,502 → 56,228 块，WAL 2,591,054 → 2,623,347 字节。指纹来自含工作区表名的语句，不能与业务窗加总。四轮冲突再扫的条件推进语句均 8 次，结算锁读均 456 次。两类清理扫描各 31 或 32 次，额外活动租约核对各 6 次。
- 积压每成功容器读取 333,657.60 → 315,974.40 字节、写入 124,812.80 → 120,486.40 字节，单位 SQL 调用 607.41 → 613.14。Worker 占积压容器 CPU 的 95% 以上。两次配对单位 CPU 分别变化 −105.69、+293.02 ms。探针不能从整个 Worker 容器分离子进程运行、调度和数据库客户调用的贡献，不能将波动直接归因为 SQL 改动。
- 记录的是 PG 实例 WAL、容器层物理 IO 与窗口边界连接和锁，缺请求级连接持有、精确锁等待分布及生产同步备库数据。此处不替代完整候选与原始 C 的对照。

## 原始证据

| 轮次 | 构建 | 文件 |
|---|---|---|
| WS-5 | Guard | [构建与输入](codebase-simplification.WS-5-manifest.json) · [逐条与各窗](codebase-simplification.WS-5.json.gz) · [分窗](codebase-simplification.WS-5.csv) · [语句指纹](codebase-simplification.WS-5-statements.json) |
| WS-6 | Acquire | [构建与输入](codebase-simplification.WS-6-manifest.json) · [逐条与各窗](codebase-simplification.WS-6.json.gz) · [分窗](codebase-simplification.WS-6.csv) · [语句指纹](codebase-simplification.WS-6-statements.json) |
| WS-7 | Acquire | [构建与输入](codebase-simplification.WS-7-manifest.json) · [逐条与各窗](codebase-simplification.WS-7.json.gz) · [分窗](codebase-simplification.WS-7.csv) · [语句指纹](codebase-simplification.WS-7-statements.json) |
| WS-8 | Guard | [构建与输入](codebase-simplification.WS-8-manifest.json) · [逐条与各窗](codebase-simplification.WS-8.json.gz) · [分窗](codebase-simplification.WS-8.csv) · [语句指纹](codebase-simplification.WS-8-statements.json) |
