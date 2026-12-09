# 生产 bwrap fork 失败与 Sandbox 容量分析

> 状态：现场数据汇总，待 GPT/架构分析。  
> 事故时间：2026-12-08 22:33（生产）。  
> 数据快照：2026-12-09。  
> 目标：用户提到目标约 700 个用户正常使用；当前按 500 个正常用户、300 个用户同时执行 Skill 评估；当前灰度 20 个用户。  
> 本文只记录事实和待分析问题，不把推测当结论。  
> 不要在本文件写入数据库密码、Token、Cookie 或 SSH 密码。

## 1. 事故现象

用户在 2026-12-08 22:33 执行 `policy-check-mssp-v2` 的 Phase 3（导出 DOCX）时失败。

第一次失败：

```text
bwrap: Can't fork for pid 1: Resource temporarily unavailable
exit_code=1
stdout 空
耗时约 70ms
```

随后第二次调用被工具层拦截：

```text
TOOLRETRYUNSAFE / RETRY_GUARDED
```

第三次重试成功：

```text
status: exported
耗时约 8.1s
```

判断：

- 失败发生在 bwrap/沙箱启动阶段，`run.py` 尚未执行；
- 没有发出 MSSP 业务请求，没有业务副作用；
- 第二次 `TOOLRETRYUNSAFE` 是重试保护，不是业务失败；
- 第三次成功说明不是稳定的权限/配置错误，更像瞬态资源问题；
- 当前无法仅凭一条 `EAGAIN` 判断是 PID、namespace、内存还是 cgroup。

## 2. 环境与部署

- Kubernetes：v1.23.17
- 容器运行时：Docker 20.10.24
- 节点 OS：PlatOS 1.3（LTS）
- 内核：4.18.0-372.19.1.30.po1.x86_64
- 生产部署：`build/helm-build` 的 Helm charts
- 公共 ConfigMap：`deploy/k8s/base/configmap.yaml`
- 5 台旧机器运行旧 openclaw；3 台新机器，其中只有 1 台可给 muad 使用
- 当前 muad Pod 分散在 8 个 worker 节点上，与旧 openclaw 混部

### 2.1 Helm 关键值

`build/helm-build/muad-agent-runtime/values.yaml`：

```yaml
executionConcurrency: 8
resources:
  requests:
    cpu: "1"
    memory: 2Gi
  limits:
    cpu: "2"
    memory: 4Gi
```

`build/helm-build/muad-agent-worker/values.yaml`：

```yaml
executionConcurrency: 8
resources:
  requests:
    cpu: 500m
    memory: 1Gi
  limits:
    cpu: "2"
    memory: 2Gi
```

实际 HPA：

```text
muad-agent-runtime   MIN 8  MAX 8  REPLICAS 8
muad-agent-worker    MIN 6  MAX 6  REPLICAS 6
```

实际 Deployment env：

```text
RUNTIME_EXECUTION_CONCURRENCY = "8"
WORKER_EXECUTION_CONCURRENCY  = "8"
```

Runtime resources：

```text
requests: cpu=1, memory=2Gi
limits:   cpu=2, memory=4Gi
```

Worker resources：

```text
requests: cpu=1, memory=1Gi
limits:   cpu=2, memory=2Gi
```

## 3. 代码执行链路

### 3.1 同步/异步 Skill

- 聊天同步 Skill：Runtime -> `SandboxedSkillExecutor` -> bwrap
- Task/Agentic/ASYNC Skill：Worker -> `SandboxedSkillExecutor` -> bwrap
- `policy-check-mssp-v2` 当前是同步 Skill，主要跑在 Runtime
- Runtime 的 `ExecutionSupervisor` 限制 Run 槽，不限制同时进入 bwrap 的 Skill 数
- Worker 的 `TaskSlotSupervisor` 限制 Task 槽，也不限制同时进入 bwrap 的 Skill 数

### 3.2 bwrap 启动参数

`packages/agent-core/src/muad_agent_core/sandbox/bwrap.py`：

```text
bwrap --unshare-all --die-with-parent --new-session
  --share-net（按 policy）
  --clearenv
  --ro-bind /usr /usr
  --ro-bind /bin /bin
  --ro-bind /lib /lib
  --ro-bind-try /lib64 /lib64
  --ro-bind /etc /etc
  --ro-bind /opt /opt
  --dev /dev
  --size <tmpfs> --tmpfs /tmp
  --ro-bind <skill package> /skill
  --bind <workspace> /workspace
  --chdir /skill
```

### 3.3 SandboxLimits 默认值

`packages/agent-core/src/muad_agent_core/sandbox/spec.py`：

```text
SANDBOX_TMPFS_BYTES = 64 * 1024 * 1024
SandboxLimits:
  tmpfs_bytes = 64MiB
  address_space_bytes = None
  cpu_seconds = 60
  max_processes = 1024
  max_file_bytes = 64MiB
  open_files = 256
```

`packages/agent-core/src/muad_agent_core/sandbox/runner.py`：

```text
_apply_limits:
  RLIMIT_AS = address_space_bytes（None）
  RLIMIT_CPU = 60
  RLIMIT_NPROC = 1024
  RLIMIT_FSIZE = 64MiB
  RLIMIT_NOFILE = 256
```

### 3.4 一个已知死配置

`.env.example` 和 `SharedSettings` 有：

```text
SANDBOX_TMPFS_BYTES=67108864
sandbox_tmpfs_bytes
```

但 `packages/agent-core/src/muad_agent_core/skill/sandboxed.py` 构造 `SandboxSpec` 时没有传 `limits`，`SandboxSpec` 回落到 `SandboxLimits()` 的默认 64MiB。

结论：

- `SANDBOX_TMPFS_BYTES` 当前没有真正生效；
- 实际每次执行 `/tmp` 上限固定 64MiB；
- 改 ConfigMap 或 Helm 的该变量不会改变运行时。

### 3.5 Python 环境

bwrap 共享 Pod 内只读的：

```text
/opt/python3.12
/usr
/lib
/bin
.py/.pyc 文件与 page cache
```

但每次 Skill 执行是新的 Python 进程：

```text
bwrap -> exec /opt/python3.12/bin/python /skill/scripts/run.py
```

不是每次新建 venv，也不是共享一个 Python 进程。  
300 个同时执行 = 300 个 Python 进程。

### 3.6 Skill 数据/输出路径

`self-skill-creator` 约定：

```text
SKILL_DATA_DIR/<skill>/      -> workspace/data，PVC，跨轮次
SKILL_OUTPUT_DIR/            -> workspace/outputs/<run_id>，PVC，最终交付
/tmp/                        -> 每次执行的 tmpfs，一次性临时文件
```

所以 Skill 的状态/报告不应该依赖 64MiB `/tmp`；`/tmp` 降到 16MiB 对遵守约定的 Skill 没有影响。

## 4. 生产节点和 Pod

### 4.1 节点

```text
NAME           STATUS  ROLES                  AGE    VERSION    INTERNAL-IP   OS-IMAGE           KERNEL-VERSION                  CONTAINER-RUNTIME
xos-0d7608c9   Ready   <none>                 120d   v1.23.17   10.75.1.78    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-2390e709   Ready   control-plane,master   154d   v1.23.17   10.75.1.73    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-3bce2b01   Ready   <none>                 6d9h   v1.23.17   10.75.1.85    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-3ffad9a8   Ready   <none>                 154d   v1.23.17   10.75.1.77    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-539d890a   Ready   <none>                 120d   v1.23.17   10.75.1.82    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-64071037   Ready   control-plane,master   154d   v1.23.17   10.75.1.72    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-717588ac   Ready   <none>                 25d    v1.23.17   10.75.1.84    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-75574e7a   Ready   <none>                 120d   v1.23.17   10.75.1.81    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-8222d117   Ready   <none>                 92d    v1.23.17   10.75.1.75    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-8502d78f   Ready   <none>                 120d   v1.23.17   10.75.1.80    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-875b7ea1   Ready   <none>                 154d   v1.23.17   10.75.1.76    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-9a30a0e7   Ready   <none>                 6d9h   v1.23.17   10.75.1.86    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-a4421ad1   Ready   <none>                 120d   v1.23.17   10.75.1.79    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-aad480a2   Ready   control-plane,master   154d   v1.23.17   10.75.1.74    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
xos-fc345707   Ready   <none>                 92d    v1.23.17   10.75.1.83    PlatOS 1.3 (LTS)   4.18.0-372.19.1.30.po1.x86_64   docker://20.10.24
```

### 4.2 节点资源使用

```text
NAME           CPU(cores)   CPU%   MEMORY(bytes)   MEMORY%
xos-0d7608c9   4948m        30%    17957Mi         56%
xos-2390e709   440m         5%     3757Mi          33%
xos-3bce2b01   187m         1%     3733Mi          11%
xos-3ffad9a8   1325m        8%     24176Mi         76%
xos-539d890a   3543m        22%    16551Mi         52%
xos-64071037   485m         6%     3624Mi          31%
xos-717588ac   197m         1%     4148Mi          13%
xos-75574e7a   1185m        7%     11016Mi         34%
xos-8222d117   1133m        7%     14437Mi         45%
xos-8502d78f   4400m        27%    17395Mi         55%
xos-875b7ea1   1303m        8%     15148Mi         48%
xos-9a30a0e7   217m         1%     3606Mi          11%
xos-a4421ad1   3681m        23%    19376Mi         61%
xos-aad480a2   404m         5%     3695Mi          32%
xos-fc345707   2524m        15%    14810Mi         46%
```

低负载节点：

```text
xos-9a30a0e7  3.6GiB / 11%
xos-3bce2b01  3.7GiB / 11%
xos-717588ac  4.1GiB / 13%
```

高内存节点主要被旧 openclaw 占用。

### 4.3 Pod 分布

```text
NAME                                     READY   STATUS    RESTARTS   AGE    IP               NODE
muad-agent-runtime-547946bb47-2z2mw      1/1     Running   0          28h    10.244.122.214   xos-9a30a0e7
muad-agent-runtime-547946bb47-b7mtf      1/1     Running   0          28h    10.244.72.53     xos-8502d78f
muad-agent-runtime-547946bb47-c8wdq      1/1     Running   0          28h    10.244.58.88     xos-a4421ad1
muad-agent-runtime-547946bb47-cvvd2      1/1     Running   0          28h    10.244.0.80      xos-75574e7a
muad-agent-runtime-547946bb47-qjfzn      1/1     Running   0          28h    10.244.173.18    xos-717588ac
muad-agent-runtime-547946bb47-sng64      1/1     Running   0          28h    10.244.182.234   xos-539d890a
muad-agent-runtime-547946bb47-tfz8d      1/1     Running   0          28h    10.244.201.17    xos-3bce2b01
muad-agent-runtime-547946bb47-wkqwf      1/1     Running   0          28h    10.244.179.88    xos-0d7608c9
muad-agent-worker-9cc5f47cf-2x8g9        1/1     Running   0          28h    10.244.173.19    xos-717588ac
muad-agent-worker-9cc5f47cf-82jh7        1/1     Running   0          28h    10.244.122.215   xos-9a30a0e7
muad-agent-worker-9cc5f47cf-9dzpd        1/1     Running   0          28h    10.244.201.19    xos-3bce2b01
muad-agent-worker-9cc5f47cf-htfvm        1/1     Running   0          28h    10.244.58.89     xos-a4421ad1
muad-agent-worker-9cc5f47cf-vl988        1/1     Running   0          28h    10.244.182.233   xos-539d890a
muad-agent-worker-9cc5f47cf-ws4xv        1/1     Running   0          28h    10.244.0.81      xos-75574e7a
muad-connector-7dff886bcf-tkdzm          1/1     Running   0          28h    10.244.201.18    xos-3bce2b01
muad-console-5b85d4f5d9-bw8zn            1/1     Running   0          28d    10.244.182.218   xos-539d890a
muad-console-platform-576bcbcbb7-6mm2g   1/1     Running   0          28h    10.244.201.20    xos-3bce2b01
muad-console-platform-576bcbcbb7-jlzmv   1/1     Running   0          28h    10.244.122.213   xos-9a30a0e7
muad-im-gateway-57577947f-nvvf9          1/1     Running   0          28h    10.244.173.20    xos-717588ac
muad-im-gateway-57577947f-wkd7b          1/1     Running   0          28h    10.244.122.211   xos-9a30a0e7
muad-nginx-7f89c96687-jh5mx              1/1     Running   0          28h    10.244.122.212   xos-9a30a0e7
muad-oc-claw01-56658dbdd7-n947g          1/1     Running   0          19d    10.244.182.225   xos-539d890a
muad-oc-claw02-57575756d8-rp8n8          1/1     Running   0          37h    10.244.72.52     xos-8502d78f
muad-oc-claw03-7fd49fbb6-k72x7           1/1     Running   0          27d    10.244.182.224   xos-539d890a
muad-oc-claw04-6f9455b4c6-rwqmz          1/1     Running   0          27d    10.244.58.82     xos-a4421ad1
muad-oc-claw05-54cd89fb8b-p657p          1/1     Running   0          27d    10.244.58.77     xos-a4421ad1
muad-oc-claw06-868c8c45db-r6lwr          1/1     Running   0          6d7h   10.244.72.44     xos-8502d78f
muad-oc-claw07-7747895bb-c9dkg           1/1     Running   0          27d    10.244.58.78     xos-a4421ad1
muad-oc-claw08-7577d759cb-lnl9j          1/1     Running   0          27d    10.244.182.220   xos-539d890a
muad-oc-claw09-5fbb55d5c8-dlxmd          1/1     Running   0          27d    10.244.179.74    xos-0d7608c9
muad-oc-claw10-688c45858-qcjpj           1/1     Running   0          27d    10.244.179.75    xos-0d7608c9
muad-oc-claw11-84db7d6c7b-8t5s5          1/1     Running   0          27d    10.244.179.76    xos-0d7608c9
muad-oc-claw12-fb65df6db-wr7q4           1/1     Running   0          27d    10.244.0.72      xos-75574e7a
muad-oc-pod01-c97975f8-w9dtn             1/1     Running   0          28d    10.244.72.37     xos-8502d78f
```

### 4.4 Pod 实际资源

```text
POD                                      NAME       CPU(cores)   MEMORY(bytes)
muad-agent-runtime-547946bb47-2z2mw      app        23m          256Mi
muad-agent-runtime-547946bb47-b7mtf      app        26m          217Mi
muad-agent-runtime-547946bb47-c8wdq      app        31m          243Mi
muad-agent-runtime-547946bb47-cvvd2      app        26m          214Mi
muad-agent-runtime-547946bb47-qjfzn      app        25m          271Mi
muad-agent-runtime-547946bb47-sng64      app        31m          558Mi
muad-agent-runtime-547946bb47-tfz8d      app        22m          233Mi
muad-agent-runtime-547946bb47-wkqwf      app        31m          260Mi
muad-agent-worker-9cc5f47cf-2x8g9        app        14m          122Mi
muad-agent-worker-9cc5f47cf-82jh7        app        11m          111Mi
muad-agent-worker-9cc5f47cf-9dzpd        app        11m          112Mi
muad-agent-worker-9cc5f47cf-htfvm        app        13m          115Mi
muad-agent-worker-9cc5f47cf-vl988        app        15m          118Mi
muad-agent-worker-9cc5f47cf-ws4xv        app        14m          114Mi
muad-connector-7dff886bcf-tkdzm          app        2m           183Mi
muad-console-5b85d4f5d9-bw8zn            console    11m          411Mi
muad-console-platform-576bcbcbb7-6mm2g   app        6m           317Mi
muad-console-platform-576bcbcbb7-jlzmv   app        6m           315Mi
muad-im-gateway-57577947f-nvvf9          app        3m           85Mi
muad-im-gateway-57577947f-wkd7b          app        3m           84Mi
muad-nginx-7f89c96687-jh5mx              nginx      1m           32Mi
muad-oc-claw01-56658dbdd7-n947g          openclaw   1035m        3734Mi
muad-oc-claw02-57575756d8-rp8n8          openclaw   1822m        4789Mi
muad-oc-claw03-7fd49fbb6-k72x7           openclaw   1294m        3460Mi
muad-oc-claw04-6f9455b4c6-rwqmz          openclaw   1657m        5281Mi
muad-oc-claw05-54cd89fb8b-p657p          openclaw   447m         6522Mi
muad-oc-claw06-868c8c45db-r6lwr          openclaw   1370m        5010Mi
muad-oc-claw07-7747895bb-c9dkg           openclaw   1425m        5486Mi
muad-oc-claw08-7577d759cb-lnl9j          openclaw   1601m        7012Mi
muad-oc-claw09-5fbb55d5c8-dlxmd          openclaw   1214m        4452Mi
muad-oc-claw10-688c45858-qcjpj           openclaw   1927m        5314Mi
muad-oc-claw11-84db7d6c7b-8t5s5          openclaw   1679m        6502Mi
muad-oc-claw12-fb65df6db-wr7q4           openclaw   1005m        5653Mi
muad-oc-pod01-c97975f8-w9dtn             openclaw   1289m        6434Mi
```

结论：

- muad Runtime/Worker 当前很轻（Runtime 214–558Mi，Worker 111–122Mi）；
- 旧 openclaw 单 Pod 3.4–7GB，是节点内存的主要占用者；
- Runtime/Worker 与 openclaw 混部，节点级资源竞争很可能影响 bwrap 的瞬态 fork。

## 5. 现场诊断数据

### 5.1 Runtime Pod cgroup（cgroup v1）

在第一个 Runtime Pod 内：

```text
memory.limit_in_bytes = 4294967296   # 4GiB
memory.usage_in_bytes = 277102592    # 约 264MiB
memory.failcnt = 0
oom_kill_disable = 0
under_oom = 0
oom_kill = 0

pids.max = max
pids.current = 301
```

说明：

- 该 Pod 没有 OOM；
- 内存远未到 4GiB；
- Pod 级 pids 没有上限；
- 单 Pod 已有 301 个线程/进程。

注意：Pod 使用 cgroup v1，`/sys/fs/cgroup/pids/pids.max` 和 `memory/memory.limit_in_bytes` 才是正确路径。

### 5.2 节点 UID 10001 线程数（旧采样，已被 5.2.1 更正）

> 下面这组 `ps -eLf -u 10001` 的结果不能作为真实 UID 线程数：该命令在这批节点上选中了全节点进程。真实计数以 5.2.1 的 `ps -L -U 10001 -o lwp=` 为准。

```text
xos-0d7608c9   ps -eLf -u 10001 | wc -l = 7673
xos-a4421ad1   = 13294
xos-8502d78f   = 7577
xos-75574e7a   = 3464
xos-539d890a   = 19007
xos-717588ac   = 1691
xos-3bce2b01   = 1650
xos-9a30a0e7   = 1535
```

需要重新采集时使用：

```bash
ps -L -U 10001 -o lwp= | wc -l
ps -L -U 10001 -o pid=,lwp=,comm= | head -30
```

### 5.2.1 2026-12-09 复核更正与事故定位证据

事故首次启动失败定位到：

```text
时间：北京时间 2026-12-08 22:30:47.545
节点：xos-539d890a
Pod：muad-agent-runtime-547946bb47-sng64
Trace ID：510c23d9-8101-47b0-9c68-7739e769bc62
Run ID：ebd90f4f-e7ce-4834-804e-77555c02ba09
耗时：70ms
退出码：1
重试保护时间：2026-12-08 22:30:49
```

同一容器从事故前一直运行。容器、Pod 和各祖先 PID cgroup 的 `pids.events` 均为 `max 0`；唯一有限额的祖先当下占用：

```text
18,178 / 4,194,304
```

宿主真实 UID `10001` 事后采样：

```text
ps -L -U 10001 -o lwp= | wc -l = 1,022
```

这比 1024 只低 2 个线程。  
同一 Pod 串行执行同一 bwrap `/bin/true` 探针：

```text
继承无限额：成功
施加 RLIMIT_NPROC=1024：在创建 namespace 的 clone() 处得到 EAGAIN
```

原事故的 bwrap 报错出现在下一阶段的 `fork()`。  
以上对照支持“UID 10001 线程数触顶 RLIMIT_NPROC=1024”的高置信度归因；事故当秒缺少 UID 线程数的历史采样，仍需保留这个边界说明。

```text
注意：本节更正了 5.2 的旧 ps 采样。
真实 UID 线程数使用 ps -L -U 10001 -o lwp=，不要用 ps -eLf -u 10001 的结果。
```

所有 muad Pod 都是：

```yaml
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  fsGroup: 10001
```

### 5.2.2 Pod PID 限额当前状态（2026-12-09）

在 master 节点查询所有节点的 kubelet `configz`：

```text
所有节点：podPidsLimit = -1
```

Runtime Pod：

```text
pids.max     = max
pids.current = 311
pids.events  = max 0
```

结论：

- 当前 **没有启用 Pod 级 pids 限额**；
- 应用层 `RLIMIT_NPROC` 仍是唯一进程约束；
- 本轮不等待 kubelet `podPidsLimit`：TASK-015 改为默认 **4096** + `SANDBOX_MAX_PROCESSES` 配置，保留 `RLIMIT_NPROC`；
- Pod PID 限额作为后续可选硬化；如果未来启用，再验证新 Pod 的 `pids.max` 为有限值。

### 5.3 节点 namespace / PID / 内存

`xos-539d890a`：

```text
max_user_namespaces = 126370
max_pid_namespaces  = 126370
lsns -t user        = 877
lsns -t pid         = 899

pid_max             = 4194304
threads-max         = 252740
ps -eLf             = 18940
ps -eLf -u 10001    = 18939
```

`free -g`：

```text
total 30G, used 8G, free 4G, buff/cache 17G, available 21G
```

`vmstat 1 5`：

```text
us 1–9%, sy 1–2%, id 89–98%, wa 0%, st 0%
```

`overcommit_memory = 1`

`xos-a4421ad1`：

```text
total 30G, used 9G, free 6G, buff/cache 15G, available 21G
overcommit_memory = 1
vmstat：id 90–99%
```

`master xos-64071037`：

```text
max_user_namespaces = 45737
max_pid_namespaces  = 45737
lsns -t user = 2
lsns -t pid  = 24
pid_max = 4194304
threads-max = 91475
ps -eLf = 1064
ps -eLf -u 10001 = 1064
```

结论：

- user/PID namespace 数量远低于上限；
- PID/线程总量远低于 `pid_max`/`threads-max`；
- 节点内存当前有 21GB available；
- 没有明显的内存/namespace/PID 静态上限。

### 5.4 bwrap 测试

Pod 内：

```text
ulimit -u = unlimited

ulimit -u 1024
bwrap --unshare-all --die-with-parent --new-session \
  --ro-bind /usr /usr \
  --ro-bind /bin /bin \
  --ro-bind /lib /lib \
  --ro-bind-try /lib64 /lib64 \
  -- /bin/true
exit=0
```

8 个并发 bwrap：

```text
1:0
2:0
3:0
4:0
5:0
6:0
7:0
8:0
```

说明：

- 这次单次/8 并发测试是在第一个 Runtime Pod 上做的，**不是 22:33 失败的 `sng64`**；
- 该 Pod 的 UID 线程数与失败 Pod 不同，因此不能用来否定失败 Pod 的 `RLIMIT_NPROC=1024` 归因；
- 2026-12-09 在失败 Pod `sng64` 上的串行对照：继承无限额成功；施加 `RLIMIT_NPROC=1024` 后在创建 namespace 的 `clone()` 处 `EAGAIN`；
- 仍建议按每个 Runtime Pod / 每个节点重复，并尝试 16/32 并发。

### 5.5 importtime

`phase3/run.py --help` 首次失败：`mssp_core` 不在 sys.path；第二次用 `sys.path.insert(0, "scripts"); import phase3.run`：

```text
phase3.run  429,578µs = 0.43s
mssp_core   401,728µs = 0.40s
requests    325,442µs = 0.33s
```

结论：

- import 启动不是 8 秒主因；
- 8 秒主要是 MSSP 请求 + DOCX 处理；
- Python import 不是这次 bwrap 失败的原因。

### 5.6 tool audit 查询

尝试查询 `runtime.tool_call_audit`：

```sql
SELECT
    a.create_time,
    a.run_id,
    a.tool_call_id,
    a.tool_name,
    a.status,
    a.error_code,
    a.exit_code,
    r.lease_owner,
    left(a.evidence_preview, 1000) AS evidence_preview
FROM runtime.tool_call_audit a
LEFT JOIN runtime.run_record r ON r.id = a.run_id
WHERE a.create_time >= now() - interval '48 hours'
  AND (
    a.evidence_preview ILIKE '%bwrap%'
    OR a.evidence_preview ILIKE '%resource temporarily%'
    OR a.error_code ILIKE '%SANDBOX%'
  )
ORDER BY a.create_time DESC
LIMIT 20;
```

结果：**未查到匹配行**。  
注意：当时终端里的 Python heredoc 命令被截断过，最好用脚本文件重新执行确认；`bwrap` 的 stderr 也可能只在对话/工具结果里，不一定写入 `tool_call_audit.evidence_preview`。

## 6. 已排除和未排除

### 6.1 已基本排除

- 节点 user namespace 上限：877/126370；
- 节点 PID namespace 上限：899/126370；
- `kernel.pid_max`：4,194,304；
- `threads-max`：252,740；
- 节点当前内存耗尽：21GB available；
- Pod cgroup 内存：264MiB/4GiB，无 OOM；
- Pod cgroup pids：max，current 301；
- 8 个并发 bwrap：当前测试 Pod 全部成功，但不是失败 Pod；
- 旧 `ps -eLf -u 10001` 的 1535–19007：采样方式错误，不能作为真实 UID 线程数。

### 6.2 高置信度归因与仍未排除

高置信度：

- 事故 Pod `sng64` 所在宿主真实 UID 10001 为 1,022 个线程；
- `pids.events` 均为 `max 0`，没有 Pod/祖先 pids 限额；
- 同一 Pod 串行 bwrap：继承无限额成功；施加 `RLIMIT_NPROC=1024` 后在 namespace `clone()` 处 `EAGAIN`；
- 原事故 bwrap 报错出现在下一阶段 `fork()`；
- 这与 `RLIMIT_NPROC=1024` 被 UID 线程数触顶一致。

仍未排除：

- 事故当秒缺少 UID 线程数的历史采样，1,022 是事后值；
- 父级 `kubepods.slice` 的 `pids.max` 是否低于 Pod 的 `max`；
- 特定节点的 Docker/内核/namespace 行为；
- bwrap 在 16/32 并发、真实 Skill 命令（含全部 mounts/tmpfs）下的失败；
- 工具结果没有写入 audit，导致无法从审计表复核具体 Run/Pod；
- 旧 openclaw 与 muad 混部造成的节点级瞬态资源竞争。

## 7. 容量目标与现状

目标：

```text
约 700 个用户正常使用（用户补充目标）
500 个用户正常使用（当前评估口径）
300 个用户同时执行 Skill
当前灰度 20 个用户
```

当前执行容量：

```text
Runtime 8 Pod × 8 槽 = 64 个并发 Run
Worker  6 Pod × 8 槽 = 48 个并发 Task
Runtime 每 Pod 4Gi limit
Worker  每 Pod 2Gi limit
```

问题：

- 300 个用户同时提交 Skill，Runtime 64 槽会排队；
- 300 个 Skill 同时真正执行，一台/几台 16C32G 都可能不够；
- Runtime 与 Worker 都分散在 openclaw 节点上，资源竞争；
- 只有一台新 16C32G 可用于 muad 时，无法 300 个同时执行。

粗略单 Skill 内存/节点估算：

| 单 Skill 峰值 | 300 个内存 | 建议 |
|---:|---:|---|
| 50MB | 15GB | 2 台 16C32G 起 |
| 100MB | 30GB | 2–3 台 |
| 200MB | 60GB | 3–4 台 |
| 300MB | 90GB | 4 台以上 |

CPU 另算：DOCX/Excel 是 CPU 密集，300 个同时生成不可能都在几秒内完成。

## 8. 已确认的代码问题

1. `SANDBOX_TMPFS_BYTES` 是死配置，实际固定 64MiB；
2. `RLIMIT_NPROC=1024` 按 UID 统计，低于事故 Pod 的 1,022 线程；默认调整为 4096 并配置化，保留该限制；
3. 没有每 Pod 的 sandbox 并发闸门，8 个 Run 槽可以同时进 8 个 bwrap；
4. 同步重 Skill 会占满 Runtime Run 槽，不能释放给聊天；
5. 没有 bwrap 启动失败的独立指标/日志（错误只在工具结果中）；
6. Runtime/Worker 与旧 openclaw 混部，没有节点隔离。

## 9. 待分析的问题

请 GPT 重点分析：

1. 事故已高置信度归因到 UID 10001 的 1,022 线程触顶 `RLIMIT_NPROC=1024`；仍需说明为什么事故当秒缺少 UID 线程历史采样，以及如何补这个可观测性缺口。
2. `RLIMIT_NPROC=1024` 在 bwrap user namespace 下的实际语义是什么？为什么同 Pod 串行探针在 1024 下失败，而其他 Pod 的 `ulimit -u 1024` + bwrap 成功？当前决策是保留限制并默认 4096，是否还有更稳的 per-sandbox 方案？
3. 64MiB tmpfs 降到 16MiB 是否安全？如何验证 `policy-check` Phase 3/4 不会因为 `/tmp` 变小而失败？
4. 16C32G 节点、8 Runtime × 8 槽、6 Worker × 8 槽、20 个灰度用户，当前 bwrap 偶发失败最合理的排查顺序是什么？需要补哪些监控/日志？
5. 要支持“500 正常用户 + 300 同时执行 Skill”，在只有 1 台新 16C32G、其余为旧 openclaw 节点的情况下，最低需要几台什么规格？代码上应该先做哪些改造（sandbox 闸门、ASYNC、队列、优先级）？
6. Runtime 同步 Skill 与 Worker ASYNC Task 应该如何分工？聊天 P0、短查询 P1、重报告 P2、定时 P3 的排队策略是否合理？
7. 旧 openclaw 与 muad 混部是否是这次瞬态失败的主要原因？是否应该把 Runtime/Worker 固定到新节点，Console/Gateway/Connector 留在旧节点？
8. 如何在不引入不必要配置、不过度设计的前提下，修复 `SANDBOX_TMPFS_BYTES`、`RLIMIT_NPROC=4096`、sandbox 闸门和节点隔离？

## 10. 附录：现场命令

### 10.1 节点/Pod/资源

```bash
kubectl get nodes -o wide
kubectl top nodes
kubectl -n muad get pods -o wide
kubectl -n muad top pods --containers
kubectl -n muad get hpa
kubectl -n muad get deploy muad-agent-runtime muad-agent-worker -o yaml \
  | grep -E 'RUNTIME_EXECUTION_CONCURRENCY|WORKER_EXECUTION_CONCURRENCY|memory:|cpu:' -A2
```

### 10.2 cgroup v1

```bash
POD=$(kubectl -n muad get pods -l app=muad-agent-runtime \
  -o jsonpath='{.items[0].metadata.name}')

kubectl -n muad exec "$POD" -- sh -c '
  cat /proc/self/cgroup
  cat /sys/fs/cgroup/memory/memory.limit_in_bytes
  cat /sys/fs/cgroup/memory/memory.usage_in_bytes
  cat /sys/fs/cgroup/memory/memory.failcnt
  cat /sys/fs/cgroup/memory/memory.oom_control
  cat /sys/fs/cgroup/pids/pids.max
  cat /sys/fs/cgroup/pids/pids.current
'
```

### 10.3 节点

```bash
cat /proc/sys/user/max_user_namespaces
cat /proc/sys/user/max_pid_namespaces
lsns -t user | wc -l
lsns -t pid | wc -l

cat /proc/sys/kernel/pid_max
cat /proc/sys/kernel/threads-max
ps -eLf | wc -l
ps -eLf -u 10001 | wc -l

free -g
vmstat 1 5
cat /proc/sys/vm/overcommit_memory
grep -E 'CommitLimit|Committed_AS' /proc/meminfo
dmesg -T | tail -300 | grep -Ei 'oom|killed process|fork|pids|namespace'
```

### 10.4 bwrap

```bash
POD=$(kubectl -n muad get pods -l app=muad-agent-runtime \
  -o jsonpath='{.items[0].metadata.name}')

kubectl -n muad exec "$POD" -- sh -c '
  ulimit -u
  ulimit -u 1024
  bwrap --unshare-all --die-with-parent --new-session \
    --ro-bind /usr /usr \
    --ro-bind /bin /bin \
    --ro-bind /lib /lib \
    --ro-bind-try /lib64 /lib64 \
    -- /bin/true
  echo exit=$?
'
```

8 并发：

```bash
kubectl -n muad exec "$POD" -- sh -c '
  for i in $(seq 1 8); do
    (
      bwrap --unshare-all --die-with-parent --new-session \
        --ro-bind /usr /usr \
        --ro-bind /bin /bin \
        --ro-bind /lib /lib \
        --ro-bind-try /lib64 /lib64 \
        -- /bin/true
      echo "$i:$?"
    ) &
  done
  wait
'
```

### 10.5 真实 Skill importtime

```bash
kubectl -n muad exec "$POD" -- sh -lc '
  cd /var/cache/muad/skills/ac3cbd674d52c316b61315d8761c95297d2d642485506a4f4758cf004472e3e1 && \
  /opt/python3.12/bin/python -X importtime \
    -c "import sys; sys.path.insert(0, \"scripts\"); import phase3.run" \
    2>&1 | tail -40
'
```

### 10.6 tool audit

```sql
SELECT
    a.create_time,
    a.run_id,
    a.tool_call_id,
    a.tool_name,
    a.status,
    a.error_code,
    a.exit_code,
    r.lease_owner,
    left(a.evidence_preview, 1000) AS evidence_preview
FROM runtime.tool_call_audit a
LEFT JOIN runtime.run_record r ON r.id = a.run_id
WHERE a.create_time >= now() - interval '48 hours'
  AND (
    a.evidence_preview ILIKE '%bwrap%'
    OR a.evidence_preview ILIKE '%resource temporarily%'
    OR a.error_code ILIKE '%SANDBOX%'
  )
ORDER BY a.create_time DESC
LIMIT 20;
```
