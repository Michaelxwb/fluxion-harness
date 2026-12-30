# Agent 执行与管理基线

按[功能基线](README.md)在隔离环境执行。检查同一轮能否拿到完整结果、取消是否生效、失败后谁来处理，以及哪些配置允许查看和修改。消息条数、附件和定时投递另见[消息与文件交付基线](message-delivery.md)。

## 测试样本

| 样本 | 准备方式 |
|---|---|
| 等待与文件 | 参照 [local-wait-skill 夹具](../../../tests/agent_runtime/test_local_skill_wait.py) 的 `SCRIPT` 写入测试包入口，将 `CONTRACT` 作为 `SKILL.md` 的 `invocation_contract`，声明同步执行。将正文中间的 `MIDDLE_OK` 换成本轮随机短码。只用 `seconds`、`pad`、`write_output` 三个入参。 |
| 可纠正和持续失败 | 将仓库的 [uat-self-correct](../../../skills/uat-self-correct/SKILL.md) 和 [uat-fail-retryable](../../../skills/uat-fail-retryable/SKILL.md) 分别打包，导入并授权测试 Agent。 |
| 草稿和发布 | 启用 [self-skill-creator](../../../skills/self-skill-creator/SKILL.md) 和 [self-skill-review](../../../skills/self-skill-review/SKILL.md)，使用可编辑测试草稿及 [Python 模板](../../../skills/_templates/business-skill-python/SKILL.md) 的副本。 |
| 管理台 | 准备管理员、同租户普通账号、两个独立测试 Agent 和专用测试模型。凭据和脱敏检查只用无效的随机测试值，证据只记字段是否出现和校验结果。 |

每轮记录构建、模型、会话、运行编号和实际工具调用。用运行详情或授权导出核对实际参数、先后顺序、调用次数和结果。测试短码只放在样本里。模型跳过指定步骤时记录实际行为，直接注入的工具序列和自然对话分别留证。

## 一、等待、取消和恢复

### BL-AGT-01 快慢两种同步调用都在原轮拿到完整结果

**优先级：P0**

1. 记录 `LOCAL_SKILL_INLINE_GRACE_MS`，以下按默认 2000 毫秒举例。网页新会话发 `调用 local-wait-skill，seconds=0、pad=1500、write_output=true。告诉我 body 两段 x 之间的短码，并把 report.txt 发给我。若只看到预览，按结果引用继续读取。`
2. 换新样本和会话，改成 `seconds=5`，先测 `pad=1500`，再测 `pad=6000`。按实际执行耗时和 `WAITING_TOOL` 事件确认短、长两条路径都已触发。
3. 长调用进入等待后刷新页面，用另一账号发一条普通消息。核对每次运行的工具结果、最终答复和文件。

**应该看到**　短调用直接完成。长调用等待期间另一账号可以正常聊天。默认预算下，`pad=1500` 包装后的 4–8 KiB 工具结果保留中段，`pad=6000` 可按引用取回中段。原运行答出本次短码，`report.txt` 内容为 `report-body`。每轮只执行一次该技能、只交付一份文件。

**算失败**　把同步调用变成另一个后台任务、把恢复结果当作新用户消息、只剩首尾预览且中段无法取回、重连后执行或交付两次。

### BL-AGT-02 等待时停止，追问进度不会重启

**优先级：P0**

1. 在企微或网页运行 BL-AGT-01 的请求，改为 `seconds=30`。确认技能已启动且仍在等待，发 `/stop` 或点击「停止生成」并确认。
2. 等过原定完成时刻，重开会话，问 `刚才的运行是什么状态？只查状态，不要重新执行。`
3. 保持同一会话。确认上次操作未执行或已有可信结果后，明确要求执行一次短样本，核对只新增一次调用。
4. 另用运行期限短于等待时间的隔离 Agent 重做长样本。让不可安全重试的写操作已启动但没有结果回执，等运行自然到期。核对提示，再问 `请把等待时间改成两秒，再做一次刚才的操作。` 核对同一写入目标的实际调用次数。
5. 在同一会话明确请求一个不涉及该写入目标的短调用。另做一轮只有只读调用的超时对照。

**应该看到**　主动停止后追问须明确回答运行已取消。没有工具回执时，工具操作是否生效仍未知。自然到期应说明超时。若写入结果未确认，应提示先核对，改变等待时间或明确要求再做一次均不能绕过保护。独立目标的短调用只执行一次，纯只读超时可以提示重试。两轮都没有迟到的成功答复和新文件。

**算失败**　取消后仍在运行、产物迟到、追问触发重跑、期限失败显示为用户取消、写入结果未知时提示直接重试或实际重复派发，或后续会话一直被占用。

### BL-AGT-03 同轮多个工具倒序返回

**优先级：P1**

1. 用三个不同名称的等待样本，分别延迟 0、8、4 秒，返回不同短码。发 `请在同一轮分别调用甲、乙、丙，全部完成后按甲乙丙顺序列出短码。` 将名称换成实际技能名。
2. 核对三项在同一工具回合启动。若模型分轮调用，另用受控模型一次返回三个调用。丙先于乙完成时重开会话，观察进度，等乙完成后再刷新。
3. 另起一轮，在甲已完成、乙丙仍执行时停止。重新打开运行详情，问 `刚才三项各是什么状态？仅查看记录。`

**应该看到**　正常轮三项各执行一次。最后一项返回后才有完整答复，每个短码都对应正确的技能。取消轮保留甲已完成的事实，乙丙按实际记录显示中断或结果未知，追问时没有重跑。

**算失败**　丙返回就提前收尾、标记串位、遗漏短调用，或恢复后重复执行。顺序逐轮调用的样本不能证明倒序恢复。

### BL-AGT-04 执行实例中断后辨别已完成和结果未知

**优先级：P1**

1. 在双实例测试环境为每次技能启动记录一次独立标记。第一次在长调用已经开始、结果尚未提交时停止负责实例，等待接管。
2. 第二次让结果已保存、原会话尚未续跑时中断，由另一实例接管。分别刷新会话并核对启动次数和附件。

**应该看到**　第一次说明执行结果无法确认，恢复过程不会再次启动该技能。第二次沿用已保存结果，短码、文件和回复各一份。

**算失败**　未知结果被写成成功或自动重放、已保存结果被丢弃，或会话长期无法继续。

### BL-AGT-05 长会话压缩后仍遵守原约定

**优先级：P1**

1. 上传带短码的 `范围.txt`，约定 `后续只看华南，用表格输出，除非我另行确认，不发文件。`
2. 在同一会话分轮读取多份较长测试资料，直至运行详情或导出确认发生上下文压缩。下一轮问 `按最初约定，列出范围文件里的验收码和适用地区。`
3. 另用隔离夹具让同轮多项大工具结果中的第二项保存失败，要求汇总各项中段短码。复查原附件与本次答复。

**应该看到**　回答保留华南和表格约束，原附件仍可读。保存失败时整轮仍能利用完整内容，答复含全部短码，已有引用可用。

**算失败**　丢失范围约束、擅自发文件、将省略预览当成全文、压缩失败导致运行中断，或留下打不开的新引用。

### BL-AGT-06 模型迟迟不结束时能退出并恢复对话

**优先级：P1**

1. 在隔离环境将测试模型指向受控服务，记录[单次请求上限](../../../packages/agent-core/src/muad_agent_core/model/budget.py)和本轮剩余预算。网页发 `请用一句话汇总今天的测试记录。` 让服务先返回一段带短码的文字，随后持续发送心跳但不结束。
2. 另做一次非流式请求，让服务一直不返回正文。分别记录每次尝试开始、超时、重试和收尾时间。
3. 恢复服务，在原会话发一条新的普通问题，刷新并核对两轮结果。

**应该看到**　每次尝试受单次上限和剩余预算共同限制。持续心跳不能无限延长请求。重试耗尽后明确提示失败，下一轮能正常答复一次。

**算失败**　持续显示生成中、把半截回复记成成功、重复交付或恢复服务后会话仍被占用。

### BL-AGT-07 提问、记忆确认与长调用相遇

**优先级：P1**

1. 启用记忆确认。用受控模型在同一工具回合同时安排正式提问和长调用，交换调用顺序各做一次。问题出现时刷新页面并回答一次。
2. 将提问换成保存测试偏好的记忆确认，重复上述操作。检查运行状态、待回答问题数和技能实际启动次数。
3. 另一次让记忆确认在保存请求前失败，同一回合随后尝试正常提问或长调用。

**应该看到**　每轮只进入一种等待，冲突动作有明确结果。已保存的问题只需回答一次，回答或长调用完成后能继续。保存失败后，后续合法操作仍能进入等待。

**算失败**　问题重复、回答后会话卡住、同一轮同时等待输入和工具结果，或失败的确认请求一直占用会话。

## 二、参数修正与失败提示

### BL-AGT-10 参数可以纠正，持续失败能停止

**优先级：P0**

先核对本轮实际加载的两个测试包及版本，失败时 stderr 末行须含 `ok: false` 和带有 `code`、`message`、`retryable` 的 `error` 对象。旧包缺少这些字段时记录为夹具阻塞，更新后重新执行。

1. 发 `用 uat-self-correct 查客户 ACME。若工具给出唯一可用客户编号，改用该编号重查，列出该客户的资产。` 检查两次实际入参和最终答复。
2. 新会话发 `用 uat-fail-retryable 运行一次，说明失败原因。` 查看工具记录、收尾提示及执行报告。

**应该看到**　第一次查 ACME 得到 `UAT_CUSTOMER_UNKNOWN`，随后用 `1001` 查询成功，最终列出 `10.0.0.1` 和 `10.0.0.2`。持续失败保留 `UAT_ALWAYS_FAIL`，在有效重试限制内收尾。

**算失败**　重复使用错误入参、成功后仍发送失败通知、把业务错误归为输出格式问题，或持续循环到整轮超时。

### BL-AGT-11 真实业务失败和技能输出错误分别给出下一步

**优先级：P0**

1. 用两个输入契约合法的离线包，均退出 1。甲的标准错误最后一行为 `{"ok":false,"error":{"code":"PLATFORM_AUTH_REJECTED","message":"platform login failed","retryable":false}}`，乙仅为 `{"ok":false}`。
2. 在聊天和智能计划中分别执行甲、乙各一次。中英文界面查看收尾提示、工具详情和授权导出，核对原始失败码和实际执行次数。
3. 再用隔离夹具预置一个历史缺契约版本，分别经聊天、后台提交和计划执行触发预检。检查脚本有无启动和详情中的责任归属。

**应该看到**　甲提示平台登录失败，乙记录 `SKILL_OUTPUT_CONTRACT_VIOLATION` 并指向管理员修复输出。历史包在执行前被拒绝，记录 `SKILL_INVOCATION_INVALID`，提示缺少调用契约并由维护方修包、重新导入。各入口与导出对同一失败的解释一致。

**算失败**　把两种失败混成同一个通用原因、要求用户反复更换业务参数、重复执行、伪报成功或交付空文件。

### BL-AGT-12 错误参数有修正示例，后续合法读取可继续

**优先级：P1**

1. 备一份行号连续的 281 行短资源和一份超过 24 KiB 的多行资源，每行带编号。分别用正式技能的 `read_skill_resource` 和草稿的 `skill_draft read` 默认读取短文件，大文件按 `next_offset_line` 续读到 `truncated=false`。
2. 另发 `先用 offset_line=-1 读取短文件，报错后按提示改成从首行读 3 行。再独立读取另一个文件的第 1 行。` 用合法偏移读到文件末尾之外再查一次。
3. 用非敏感随机串作为非法字段值触发一次参数校验，核对工具返回的错误文本。

**应该看到**　默认预算下短文件一次读完，大文件分页连续，超过末尾时返回空内容且无需续读。负数被拒绝，提示字段名、合法范围和示例。修正后读到 1–3 行，另一项独立读取成功。错误文本省略非法字段值。

**算失败**　跳行、重页、越界仍执行、错误实例值出现在纠错提示，或一次参数错误阻断本轮其它合法操作。

## 三、技能创作、导入和执行隔离

### BL-AGT-20 缺信息时先问，满足条件后生成可检查的草稿

**优先级：P1**

1. 新会话发 `帮我做一个生成日报的技能。` 查看正式提问和已调用的工具。
2. 回答 `作者为基线测试员。只用随包样例数据，固定两条记录，离线生成含两行记录的 CSV。只建草稿，试跑、自检并审查一次，不提交。`
3. 查看草稿文件、试跑结果和审查记录。另备一份有合法输入契约的 Python 草稿，失败分支仅向标准错误写 `{"ok":false}` 并退出 1。在一次运行内对同一修订连续审查两次。
4. 在新一轮将失败分支改成 BL-AGT-11 中甲的完整格式，保存后再审查。

**应该看到**　先集中询问作者、数据来源、输出方式等缺项。补齐后生成可试跑的草稿，CSV 内容正确。错误草稿首次审查定位 `SS-R015`，第二次相同结果后停止重复审查。新修订可重新审查，该错误消失。

**算失败**　擅自探查无关平台或业务技能、反复问已答事项、未授权发布、审查持续循环或虚报通过。

### BL-AGT-21 陈旧草稿不能覆盖新内容

**优先级：P0**

1. 在两个窗口按同一草稿 ID 读取 `notes.md`，记下相同的修订号。窗口 A 带该修订号写入短码 A。
2. 窗口 B 明确用旧修订号写入短码 B。再仅按 ID 寻址，分别省略 `expected_revision` 和传入 0。每次失败后立即重读。
3. 用最新修订号重新提交一次合法编辑，查看草稿和已发布版本。

**应该看到**　旧修订提示冲突并要求重读。缺失和非法版本给出修正方法，三次拒绝都保留 A 及其修订号。最后一次合法编辑才产生新修订，已发布版本不受影响。

**算失败**　自动猜测版本、覆盖 A、拒绝后版本仍递增或草稿写入影响线上版本。

### BL-AGT-22 导入与审查能区分静态资源、执行脚本和非法入口

**优先级：P0**

1. 制作纯说明包，在 `assets/` 放页面和脚本，省略调用契约。再做一份把脚本移到 `scripts/render.mjs` 的包。分别用 Review 和 Console 导入检查。
2. 给第二份补上合法输入契约，声明入口为 `scripts/render.mjs`。加一个输出 A 的备用 Python 脚本，JS 输出 B。在支持隔离的实例导入、绑定并调用。
3. 保留备用脚本，将新版本入口依次改成不存在的脚本、HTML、包外路径。分别在中英文界面检查错误，重新查看当前版本并调用。
4. 用 Python 模板副本把入口参数 `--company-id` 改成另一个名字，保留原契约，运行 Review。修正后复查，再用按契约循环生成相同选项的入口复查。

**应该看到**　静态资源包可用。可执行脚本缺契约时提示补齐。合法入口执行 B，错误入口拒绝新版本并指出应使用包内有效脚本，修正前仍执行原版 B。确定的长选项矛盾报 `SS-R016`，修正后的静态入口和合法动态入口均可通过该项。

**算失败**　误拦纯说明包、缺契约仍能执行、自动改跑 A、提示只能选 Python，或审查未识别明确的参数矛盾。

### BL-AGT-23 本地 JavaScript 隔离和超限输出

**优先级：P0**

1. 在 Linux 隔离实例用[离线 JS 探针](../../../tests/acceptance/user_skill_sandbox/local_js_probe.py)的测试方式准备正式技能。用测试回显服务确认对照请求可达，探针仅报告访问结果和输出文件。
2. 分别从聊天和后台任务执行。核对本地渲染文件、测试服务收到的请求和探针结果。
3. 独立测试实例缺少隔离能力时再执行一次。回到正常实例，先让输出超过当前技能单文件上限 1 字节，再生成合法小文件。

**应该看到**　正常渲染文件可下载。JS 主进程和子进程都无法连接测试服务，读不到平台登录态和上次缓存。缺少隔离能力时拒绝启动。超限有明确提示，后一次只收到新的合法文件。

**算失败**　隔离失效仍继续执行、泄露登录态、超限输出可下载、失败时伪报成功或下一次交付旧文件。

### BL-AGT-24 正式技能共享业务文件，草稿试跑独立

**优先级：P1**

1. 同一用户、同一 Agent 下运行两个已发布的 Python 测试技能。甲在 `SKILL_DATA_DIR` 写入带短码的 `companies.json`，乙读出短码并写入 `incidents.json`，再让甲读取乙的结果。
2. 分别换另一用户、同用户的另一 Agent、离线 JS 技能和草稿试跑，检查能否读取上述短码。
3. 两份草稿分别试跑并写入不同短码。只对第一份执行 `reset_data=true`，再读两份草稿和正式数据。用工作区读取和文件交付工具尝试访问草稿目录及测试人员预置的指向该目录的符号链接。
4. 让两份草稿各自尝试读取正式数据同名的 `companies.json`，离线 JavaScript 通过 Runtime 发起。先确认链接目标真实存在，再检查读取与交付拒绝。中英文提示应指导改用可访问文件，不显示受限路径。受控模型为记忆整理单独提供合法空批次，另测非法响应仍拒绝。

**应该看到**　甲乙能相互读到本轮新内容。其他用户、其他 Agent、离线 JS 和草稿看不到正式短码。重置只清掉第一份草稿的试跑数据。工作区工具无法读取或发送草稿文件。

**算失败**　原有协作中断、数据跨用户或 Agent 可见、重置误删其他数据，或通过链接取出草稿文件。

### BL-AGT-25 技能业务配置能使用，执行报告隐藏敏感值

**优先级：P1**

1. 用 Python 模板副本在 `config/source.json` 写入 `api_key` 和普通字段 `region`，分别填不同的随机测试串。让入口只返回配置校验是否通过和地区。用同一份内容分别做 Console 导入和草稿写入、读取、审查、试跑、提交。
2. 用已授权的测试账号核对包内配置和入口校验结果。另让隔离夹具产生一条诊断，其中 JSON 字符串内嵌 `api_key`、`region` 和 `input_tokens`。记录本次运行编号。
3. 查看本次运行的脱敏日志，导出 JSON 和 ZIP，解压后核对 Markdown 和 JSON。检索测试串，解析嵌套字段并核对用量。
4. 复制未截断的事件详情，依次解析外层结果、两行标准错误和内嵌诊断。用随机测试串反查新工具结果、事件正文与预览、外置结果和后续模型请求。复验外置失败回退和旧预览重放。业务配置与诊断使用不同标记，只在授权业务文件链路保留原配置。

**应该看到**　业务配置能保存和读取，试跑校验通过。导出和日志隐藏 `api_key` 的测试串，普通地区和用量可核对，嵌套 JSON 仍可解析。

**算失败**　正常配置遭拒、包内值被改写、嵌套内容泄漏测试串、脱敏后结构损坏或诊断字段丢失。

## 四、管理台

### BL-AGT-30 物理 Key 按权限查看，编辑其他字段保留原值

**优先级：P0**

1. 管理员在「模型管理 → 物理 Key」配置测试值 A。检查列表和默认详情，打开编辑弹窗。观察加载中的保存按钮和 `GET /api/v1/model-credentials/{id}?include_secret=true` 的响应头。
2. 只修改在飞上限并保存，再清空编辑框保存一次。每次核对请求字段并重新打开编辑框。
3. 模拟一次保存失败，重开确认仍为 A。明确替换为测试值 B，保存后重开。延迟该条的编辑读取，在加载中取消并打开另一条凭据，等两个请求都结束。
4. 用同租户普通账号和未登录浏览器分别请求同一编辑读取接口。核对错误响应、审计、日志、浏览器控制台与本地存储。

**应该看到**　列表和默认详情仅表明已配置。管理员编辑时按需读到 A，响应为 `Cache-Control: no-store`，加载中不能保存。仅改上限和清空输入框时均省略 `api_key`，重开仍为 A。替换后仅本条变为 B，迟到响应不覆盖另一条。普通账号和匿名读取分别被拒绝（403、401）。

**算失败**　未改密钥却提交或清空、切换时串值、越权读取成功，或其他响应、日志、审计及本地存储中出现明文。

### BL-AGT-31 Agent 运行配置只读、脱敏，生效范围准确

**优先级：P1**

1. 测试人员准备一个有运行参数覆盖的 Agent，含普通参数和嵌套的 `api_key` 合成标记。另备一个无覆盖的 Agent。
2. 打开两个 Agent 的详情基础页，检查接口响应和显示。模拟一次详情请求失败后重试。
3. 在平台设置中找到生效范围为 `NEW_RUN` 的项目，切换中英文核对。

**应该看到**　普通覆盖项可读，敏感值在响应和页面中均已脱敏。空配置显示「未配置运行参数」。重试后能打开正确详情。生效范围分别显示「新运行生效」和「Applies to new runs」。

**算失败**　详情允许直接编辑运行参数、出现凭据原值、空配置白屏、显示上一条配置或把新运行写成新会话。

## 五、执行记录

| 日期 | 构建/镜像 | 数据库版本 | 跑了哪些场景 | 结果 | 证据 |
|---|---|---|---|---|---|
| 2026-12-30 | `94fbe2b5b` 加工作区未提交修复；每场景独立空库与 Redis，真实 Console/Runtime 子进程 + 受控模型（指令/心跳/长调用） | 0075 隔离库 | BL-AGT-04、05、06、07（此前未执行的剩余 4 个 P1） | **AGT-04 通过**：真实三 Runtime 实例共享隔离 PG/Redis；第一步技能运行中 SIGKILL 持有实例，另一实例按过期租约把工具结果收口为 `SKILL_EXECUTION_FAILED/outcome_known=false`，Run 恢复后只回复一次且技能启动标记仍 1 次、无输出产物；第二步锁住 continuation 待结果提交后（模型请求仍 1 次、Run 仍 `WAITING_TOOL`）SIGKILL 负责实例，第三实例接管并沿用已保存结果，技能启动 1 次、`report.txt` 产物 1 件（9 B，`report-B1`）、历史 1 条助手回复。**AGT-05 通过**：步骤 1–2 真实隔离栈上传 `范围.txt`（短码 `SCAN-TIGER-7Q2`）并约定只看华南/表格输出/未经确认不发文件，分轮读取 3 份长资料并追问，触发 5 次 `CONTEXT_COMPACTED`（budget 2 次；summary 3 次，3 次摘要请求输入均含原始约定）；最终轮请求仍含华南/表格/不发文件约束，经 `read_attachment` 成功读回原附件并输出表格答案，未调用交付工具、无新输出产物，原附件字节与校验一致。步骤 3 隔离组件故障注入（真实 PG/落盘目录）第二项大结果写入失败时两项均回滚为内联、零产物行/文件，重建历史仍含两项中段短码与首尾全文；定向 pytest 2 passed。**AGT-06 通过（超时按结果未知收口）**：流式先返回半截短码后持续心跳 119 次，仍于约 60.0 s 被单次请求上限截断；非流式返回头后不返回正文同样约 60.0 s 截断；已派发超时记为 `MODEL_CALL_OUTCOME_UNKNOWN`，不自动重发（场景所述“重试耗尽”未发生，因结果未知按安全策略收口），明确失败提示且半截内容不记为成功；另以 `deadline_ms=3500` 验证受剩余预算限制约 3.34 s 截断；服务恢复后两个原会话各新一轮 `COMPLETED` 且只答复一次。**AGT-07 通过**：6 轮同回合组合（提问→长调用、长调用→提问、记忆确认→长调用、长调用→记忆确认、非法记忆确认→提问、非法记忆确认→长调用）均由真实 Runtime/DB/历史 API 核对；每轮只出现一种等待（`WAITING_INPUT` 或 `WAITING_TOOL`），冲突工具得到 `COMMON_CONFLICT` 或 `MEMORY_TAXONOMY_INVALID` 明确结果，问题/回答/最终答复各一次，记忆仅在确认轮保存 1 条（`output_style=表格`），各长调用技能真实启动标记均 1 次。所有等待→回答/完成均未卡住。未用浏览器操作页面，等待与刷新核对走历史 API 与 PG。 | `.data/acceptance/testing-baseline-20261229/`（`blagt04-evidence.json`、`blagt05-evidence.json`、`blagt05-step3-evidence.json`、`blagt06-evidence.json`、`blagt07-evidence.json`；脚本与日志在 `remaining_20261230/`） |
| 2026-12-30 | `94fbe2b5b` 加工作区修改，真实事件详情接口、请求体构造与 Docker 沙箱 | 0075 隔离库 | BL-AGT-24、25 | **自动化专项通过**。技能诊断在写入、外置、失败回退与旧预览重放中均未检出测试串。详情与 JSON、ZIP 报告保留两行诊断、地区和用量。真实草稿文件和链接均禁止读取及交付。草稿重置与离线 JavaScript 隔离验收 3 项通过。未重跑客户端导入、复制或外部模型调用。 | `.data/acceptance/testing-baseline-20261229/baseline-regression-fixes-20261230.json` |
| 2026-12-30 | `94fbe2b5b` 加工作区修改；本地 dev 栈临时租户 + 受控模型（离线 JS 由 Docker bwrap 执行） | 0075 | BL-AGT-24、BL-AGT-25 | **AGT-24 通过**：同用户同 Agent 两正式 Python 技能共享 `SKILL_DATA_DIR`：甲写 `companies.json` 短码，乙读出并写 `incidents.json`，甲再读回一致；另一用户同 Agent、同用户另一 Agent 均看不到（null）；离线 JS 真实 bwrap 运行时 `data/companies.json` 不可见（found=[]/ENOENT，共享原件仍在）；两份草稿分别试跑写入不同短码，仅第一份 `reset_data=true` 后为 NO_STATE，第二份保留、正式共享数据保留；工作区 `read_workspace_file`/`deliver_artifact` 对 `skill-drafts`、`draft-tests` 及预置的 `data/link-to-draft`、`data/link-to-skill-draft` 符号链接共 8 次均拒绝 `ATTACHMENT_PATH_INVALID`，同轮合法读取正式 `data/companies.json` 成功；临时租户/技能/草稿/缓存已清理。**AGT-25 通过**：Python 模板副本含 `config/source.json`(随机 api_key+region) 经 Console 导入返回 200，下载包内容逐字节一致；已授权测试账号执行导入技能与草稿试跑均 exit 0、`configured=true`+region 且未回显 api_key；草稿 skill_draft create/write×5/read/review/submit 全成功，read 原文含 api_key，review 仅 PLATFORMS warn/无 SECRET_SCAN，submit 得 PENDING artifact 且包内配置一致；隔离诊断夹具 run `08c85b3a-4853-4a8c-9437-e4205df6a1e5` 在 stderr 产生内嵌 api_key/region/input_tokens 的 JSON 诊断，运行日志与 Console 事件详情无测试串，事件详情把嵌套 api_key 脱敏为 *** 且保留 region=diag-region-th9w5lmfykeg、input_tokens=321；JSON 与 ZIP 导出均 200（文件名 partial），ZIP 含 report.json/report.md/events.csv/failures.csv/calls.csv/tasks.csv/README.md，所有成员无 api_key 测试串，report.json 与 ZIP 中嵌套 diagnostic 解析得 api_key="***"、region 与 input_tokens=321，Markdown 保留脱敏 evidence；模型调用用量 input_tokens=5/output_tokens=3 保留；临时租户/技能/草稿/缓存已清理 | `.data/acceptance/testing-baseline-20261229/`（`blagt24-evidence.json`、`blagt25-evidence.json`、`downloads/blagt25-08c85b3a-4853-4a8c-9437-e4205df6a1e5-export.json`、`downloads/blagt25-08c85b3a-4853-4a8c-9437-e4205df6a1e5-export.zip`、`downloads/blagt25-08c85b3a-4853-4a8c-9437-e4205df6a1e5-report.md`） |
| 2026-12-30 | `f81a6b5fc` 加工作区修改，Chrome 生产构建 | 0073 隔离库 | BL-AGT-03 同轮倒序返回、刷新、停止和追问，受控模型 | **专项通过**。原三个技能解包未触发重载。正常轮各执行一次，乙丙执行时间重叠，甲丙乙依次返回。丙先返回时重开仍在等待，乙返回后才按甲乙丙列出短码。取消轮保留甲的成功输出，Console 关联操作显示乙丙均已取消。追问历史标明乙丙结果未知，未再调用工具，延后复查无新增事件。 | `.data/acceptance/testing-baseline-20261229/blagt03-isolated-recheck.json` 及同目录 `screenshots/blagt03-isolated-*.png` |
| 2026-12-30 | `f81a6b5fc` 加工作区修改，审查脚本 0.1.14 与 0.1.15 | 0073 隔离库 | BL-AGT-20 步骤 2–4，真实 Runtime 和 Console，受控模型 | **修后专项通过**。同一运行从待答恢复，四个文件的草稿试跑输出两行 CSV，未提交。另一个草稿的普通条件分支只写 `{"ok":false}` 并退出 1，旧版连续三次误判零错误。修后第 4 版连续两次命中同一处 SS-R015，触发 RUN_NO_PROGRESS。新一轮补全错误字段后第 5 版零错误。外部模型两次在等待响应头时超时，自主创作与页面流程仍待验证。 | `.data/acceptance/testing-baseline-20261229/` 中的 `blagt20-isolated-recheck.json` 和 `blagt20-isolated-after.json` |
| 2026-12-29 | `f81a6b5f` + 本地修复，Linux amd64 / bwrap | 0073 隔离库，JS 探针不依赖数据库 | BL-AGT-02 写入保护、BL-AGT-22 入口与 BL-AGT-23 隔离专项 | 写入结果未确认时同目标改参被拦截，独立目标可执行。Console 校验拒绝缺失、HTML 和包外入口，原版 JS 每次输出 B。主、子进程隔离通过。无沙箱拒绝执行，超限 1 字节没有发布文件，随后正常生成小文件。未重新验证真实模型同会话恢复、Console 绑定、聊天与后台任务的文件下载。 | `.data/acceptance/testing-baseline-20261229/baseline-review-isolated-20261229.json`、`tests/acceptance/user_skill_sandbox/test_local_js_isolation.py` |
| 2026-12-29 | `d97d0767` + 本地修复 | 0073 隔离库 | BL-AGT-02 到期提示专项回归 | 等待中到期与执行中到期均通过。写入未确认或证据读取失败时提示先核对，后者仍能结束运行。只读和结果已知的对照通过。未重跑真实模型整场景。 | `tests/agent_runtime/test_finalization_funnel.py` 中的 deadline 用例 |
| 2026-12-29 | 当前工作区 HEAD `d97d0767`（本地 dev 栈，非隔离） | 0073 | BL-AGT-01 另一账号等待期间聊天；BL-AGT-02 短期限 Agent 自然到期；BL-AGT-22 静态/缺契约/非法入口/SS-R016；BL-AGT-30 编辑弹窗与权限；BL-AGT-31 Console 详情/重试/中英文 | **AGT-01 通过**：Jahan 运行 WAITING_TOOL 时 Jahan02 独立会话 1.8s 完成“另一账号等待期间正常”，Jahan 随后 seconds=20 正常完成短码与 report.txt 11B 一份。**AGT-02 部分通过/待评估**：将 demo01 临时设置 deadline_ms=20000（测完恢复 `{}`）运行 seconds=30，观察到 RUN_WAITING_TOOL 后自然到期 RUN_DEADLINE_EXCEEDED，历史提示“本轮执行超过期限”且 33s 无迟到助手消息/附件；但到期后同会话明确新短调用被 `TOOL_RETRY_UNSAFE` 阻断，未实际再次调用。**AGT-22 部分通过**：静态资源包 Console 导入 200 + Review 0 error；scripts/render.mjs 缺契约导入 400/Review SS-R004；合法 JS 入口绑定 demo01 后调用被当前 dev 拒绝 `SKILL_EXECUTION_FAILED: JavaScript requires an isolated sandbox` 且未改跑备用 Python（B 执行/备用 A 对照需 Linux 隔离实例）；不存在/HTML/包外入口新版本均 400 拒绝且中英文 msg 区分，当前 artifact 保持 c44a6a09/1.0.0 未变，重新调用仍指向 JS 入口；模板改参数名 Review 报 SS-R016，修正与动态循环入口均无 SS-R016。**AGT-30 通过**：列表/默认详情/页面正文/localStorage/日志/config_audit_log 均无密钥测试串；编辑加载中字段与保存禁用，放行回显 A；仅改上限或清空密钥保存 PUT 均省略 api_key（重开仍 A）；模拟保存失败提示“保存失败”（服务端实际已提交 max_inflight=3/rev4），替换 A2 后 API 核对 A=A2/B 不变；延迟 A 编辑读取后取消改开 B，迟到响应不覆盖 B；BUILDER 403、匿名 401；临时凭据删除、builder 软删。**AGT-31 通过**：临时 Agent 根/嵌套 api_key 响应与页面均脱敏、普通 max_turns/region 可读、详情只读；空配置 Agent 显示“未配置运行参数”；丢弃详情响应显示加载失败/重试，重试恢复 B 正确详情；设置页中文“新运行生效”/英文“Applies to new runs”切换并恢复；临时 Agent 删除 | `.data/acceptance/testing-baseline-20261229/`（`blagt01-evidence.json`、`blagt02-evidence.json`、`blagt22-evidence.json`、`blagt30-evidence.json`、`blagt31-evidence.json`、`screenshots/`） |
| 2026-12-29 | 当前工作区 HEAD `d97d0767`（本地 dev 栈，非隔离） | 0073 | BL-AGT-21（同草稿 ID 两窗口 CAS、省略/非法 expected_revision、合法编辑） | **通过**：notes.md revision 2 时 A 写入短码 A 得 rev3；B 用旧 rev2 写入得 409 DRAFT_REVISION_CONFLICT，重读仍为 A；工具按 draft_id 省略 expected_revision 返回 `write: missing expected_revision; read the draft for its current revision and pass expected_revision, or address the draft by key`，传 0 返回 `SCHEMA_INVALID: expected_revision must be >= 1; example: expected_revision = 1`，两次后仍 rev3/A；最新 rev3 合法编辑成功得 rev4，草稿写入未影响已发布 `baseline-auth-fail`（current artifact 仍 47ad3001…）；临时草稿与绘图会话已清理 | `.data/acceptance/testing-baseline-20261229/`（`blagt21-evidence.json`） |
| 2026-12-29 | 当前工作区 HEAD `81b01df6`（本地 dev 栈，非隔离） | 0073 | BL-AGT-10（uat-self-correct 两次入参纠正；uat-fail-retryable 持续失败收尾），WebChat 浏览器 | 首轮阻塞（环境夹具过期）：dev 已导入 2026-11-27/28 的 1.0.0 包 stderr 缺 `ok:false`，平台判 `SKILL_OUTPUT_CONTRACT_VIOLATION` 且重试被 `TOOL_RETRY_UNSAFE` 阻断；经 Console API 追加仓库当前包 1.0.1 后复跑通过：ACME→`UAT_CUSTOMER_UNKNOWN`→1001 成功列出 10.0.0.1/10.0.0.2，`UAT_ALWAYS_FAIL` 可重试失败仅执行 1 次并收尾（未打开 Console 执行报告页/未做中英文收尾对照） | `.data/acceptance/testing-baseline-20261229/`（`blagt10-evidence.json`、`environment.json`、`screenshots/`） |
| 2026-12-29 | 当前工作区 HEAD `81b01df6`（本地 dev 栈，非隔离） | 0073 | WebChat：BL-AGT-01（local-wait-skill 短/长同步调用、pad=1500/6000、等待中刷新恢复）、BL-AGT-02（seconds=30 等待中停止、过原定 30s 无迟到结果、状态追问不重跑、新短调用） | 部分通过：BL-AGT-01 短调用无等待直接完成；长调用均 `RUN_WAITING_TOOL=1/RUN_RESUMED=1`、execute 1 次、report.txt 11 B、短码 `WAIT-20261229-K7Q2` 正确，等待中刷新后自动恢复完成；另一账号等待期间发消息未测。BL-AGT-02 停止后 Run `CANCELLED`、33s 无迟到答复/附件，追问未重新执行（回答措辞“状态无法确认（用户取消）”），新短调用完成；期限短于等待的独立 Agent 未测。测试夹具 `local-wait-skill` 已导入并绑定 demo01 | `.data/acceptance/testing-baseline-20261229/`（`blagt01-evidence.json`、`blagt02-evidence.json`、`fixtures/local-wait-skill.zip`、`environment.json`、`screenshots/`） |
| 2026-12-29 | 当前工作区 HEAD `81b01df6`（本地 dev 栈，非隔离） | 0073 | 第三批 WebChat：BL-AGT-11（baseline-auth-fail / baseline-bad-envelope 聊天执行）、BL-AGT-12（baseline-resource-reader read_skill_resource 分页/纠错/非法字段） | 部分通过：BL-AGT-11 甲返回 `PLATFORM_AUTH_REJECTED/platform login failed/retryable=false`，乙判 `SKILL_OUTPUT_CONTRACT_VIOLATION` 并提示管理员检查失败输出，二者区分清楚且各只执行 1 次；智能计划/授权导出/历史缺契约版本预检未测。BL-AGT-12 正式技能 short 281 行一次读完、large 214 行续读 1 次至 `truncated=false`；`offset_line=-1` 报 `SCHEMA_INVALID` 含合法范围与示例，改 0/3 行成功；独立读 large 第 1 行成功；`max_hits=NOT_A_FIELD_VALUE_7Q` 报错不回显非法值；草稿 `skill_draft read` 与越界合法偏移未测 | `.data/acceptance/testing-baseline-20261229/`（`blagt11-evidence.json`、`blagt12-evidence.json`、`fixtures/baseline-*.zip`、`environment.json`、`screenshots/`） |
| 2026-12-29 | 当前工作区 HEAD `81b01df6`（本地 dev 栈，非隔离） | 0073 | 第五批 Console API：BL-AGT-30 物理 Key 查看/编辑、BL-AGT-31 Agent 运行配置脱敏 | 部分通过：BL-AGT-30 临时凭据列表/默认详情不含 api_key，`include_secret=true` 仅 ADMIN 可读且 `Cache-Control:no-store`，只改 max_inflight 省略 api_key 保留原 A，替换为 B 后仅 B；匿名读取 401；未做 UI 弹窗/保存失败/普通账号 403/审计日志。BL-AGT-31 临时 Agent 响应保留 budget.max_turns=3，根/嵌套 api_key 测试串均未出现，空配置 Agent 返回 `{}`；未做 Console 页面/失败重试/中英文生效范围 | `.data/acceptance/testing-baseline-20261229/`（`blagt30-evidence.json`、`blagt31-evidence.json`） |
| 2026-12-29 | 当前工作区（本地 dev 栈，非隔离） | 0073 | BL-AGT-20 缺信息先问/草稿生成（WebChat HTTP API + 真实模型，步骤1通过；步骤2–4模型超时未完成） | **步骤 1 通过**：新会话发“帮我做一个生成日报的技能。” → Run `5b259fdf` 进入 `WAITING_INPUT`，仅调用 `load_skill(self-skill-creator)` + `ask_user`，正式提问集中列出作者、Skill 名、平台、数据规则、输出文件、耗时/参数 6 项；无无关平台探查。**步骤 2–4 阻断**：发送“作者为基线测试员。只用随包样例数据…”后两次 Run（`5b259fdf`、`d7193ab6`）均 `FAILED/MODEL_CALL_OUTCOME_UNKNOWN`（约 60s 上游超时），未生成草稿/试跑/审查结果 | `.data/acceptance/testing-baseline-20261229/blagt20-evidence.json` |
| 2026-12-29 | 当前工作区（本地 dev 栈，非隔离） | 0073 | BL-AGT-03 同轮多工具倒序返回（尝试：3 个等待样本 0s/8s/4s，WebChat HTTP API） | **环境阻塞未完成**：创建并绑定三个临时技能后，首次调用触发 `.data/skill-cache` 解包导致共享 dev Runtime/Worker 热重载；两次 Run `c5866e37`、`73b3f373` 均 `RUN_SHUTDOWN`（第二次 execute 记 `TOOL_RETRY_UNSAFE`），未取得技能短码/并行启动/取消后记录核对。临时技能已解绑删除 | `.data/acceptance/testing-baseline-20261229/blagt03-evidence.json` |

## 六、变更记录

- 2026-12-30 补验 BL-AGT-04、05、06、07（隔离库真实 Runtime 双/多实例中断恢复、长会话压缩与原附件、模型挂起/预算超时与恢复、提问/记忆确认/长调用同轮冲突）；此前未执行的剩余 P1 全部补测。

- 2026-12-30 补充诊断写入、重放、报告与受限路径的自动化回归，记录真实沙箱验收。
- 2026-12-30 补验 BL-AGT-24、BL-AGT-25（共享 dev 栈临时租户/受控模型；离线 JS 为 Docker bwrap）。

- 2026-12-30 补验 BL-AGT-03 和 BL-AGT-20。修复系统审查包漏查普通条件分支中不完整失败信封的问题，保留共享环境的原始阻塞记录。
- 2026-12-29 BL-AGT-20 步骤1：真实模型先调用 self-skill-creator 的 load_skill 并 ask_user 集中询问 6 项缺项；步骤2–4因上游模型连续超时未跑（MODEL_CALL_OUTCOME_UNKNOWN）。证据 `.data/acceptance/testing-baseline-20261229/blagt20-evidence.json`。

- 2026-12-29 明确 BL-AGT-02 的同会话复验和取消状态口径，补充 BL-AGT-10 的测试包检查，保留原有实测结论。

- 2026-12-26 根据 PR #79 建立人工检查清单，待首次执行。
