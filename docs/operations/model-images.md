# 主模型图片处理

Kubernetes 基础清单在 [configmap.yaml](../../deploy/k8s/base/configmap.yaml) 的 `data.MODEL_IMAGES` 中列出默认值。[agent-runtime.yaml](../../deploy/k8s/base/agent-runtime.yaml) 和 [agent-worker.yaml](../../deploy/k8s/base/agent-worker.yaml) 通过 `envFrom` 引入 `muad-common`。如部署环境改用 Secret，需将相同的 JSON 字符串注入环境变量 `MODEL_IMAGES`，仅挂载文件不会生效。

Runtime 和 Worker 启动时读取可选环境变量 `MODEL_IMAGES`。省略或设为 `{}` 使用默认值。按模型设置时，键为实际传给模型的 model_id，区分大小写。模型条目继承 defaults，只覆盖显式填写的字段。修改后需要重启 Runtime 和 Worker 进程。使用 ConfigMap 时把 JSON 作为字符串传入，避免 YAML 把它解析为映射。

```yaml
MODEL_IMAGES: '{"concurrency":1,"defaults":{"long_ratio":3,"long_side":4096},"models":{"deepseek-flash":{"max_tiles":6,"max_blocks":10},"text-only":{"enabled":false}}}'
```

配置由 [ModelImages 和 ImagePolicy](../../packages/common/src/muad_common/model_images.py) 校验。未知字段、非正尺寸、无效重叠或压缩比例会导致启动校验失败。上线前可在已安装项目依赖的环境执行以下命令，仅验证配置，不发送图片。

```bash
.venv/bin/python -c 'from muad_common import SharedSettings; print(SharedSettings().model_images.resolve("deepseek-flash"))'
```

## 配置参考

顶层 max_inline_images 默认 5，限制当前消息直接内联的原图数量。顶层 concurrency 默认 1，限制每个 Runtime 或 Worker 进程同时执行图片预处理的线程数。并发请求在宿主执行槽内异步等待，获得解码额度后才提交到线程池。等待期间取消或超时会移除等待者。已开始的解码继续占用额度直到线程完成，迟到的结果丢弃。

两个宿主在容量预占前统一校验、切片和估算图片 token。启动事件、首次凭据解析、排队、预处理、容量等待、退避和 HTTP 共用单次含图请求的截止时间。重试复用本轮处理结果，消息变化时重新计算。Runtime 选定的端点若要求更长的输出预算字段且会超出整包上限，在同一次预占内重新适配。

容量预占已发出时先收取控制端的响应。派发前取消或超时会按 NOT_SENT 归还本次取得的额度。复用他人预占或提交结果不明时由原持有者或对账流程处理。上游超时且缺少完成证据时记录 UNKNOWN。已收到完成证据时继续结算，因此调用返回时间可能包含额外的收尾耗时。

监控两个服务的 `model_images_total`，按 outcome 查看原图、缩放、切片及拒绝次数。其余字段写入 defaults 或 models 中的模型条目。

| 字段 | 默认值 | 含义 |
|---|---:|---|
| enabled | true | 允许图片输入，关闭时带图请求明确报错，纯文本不受影响 |
| max_pixels | 80000000 | 单张原图像素上限，解码前检查 |
| long_ratio | 3 | 长边/短边达到该值，且长边严格大于 long_side 才切片 |
| long_side | 4096 | 长图切片门槛，单位 px |
| tile_side | 1920 | 规划片数时的目标长边，单位 px |
| overlap | 80 | 相邻片在原图的重叠像素，小于 tile_side 和 long_side |
| tile_pixels | 1690000 | 单片像素超过此值时等比例缩小 |
| max_tiles | 8 | 单张原图的最大片数，设 1 可禁用切片 |
| max_blocks | 12 | 单次模型请求允许的图片块总数，含重读和历史 |
| max_side | 8192 | 每张送模图片允许的最大边长，单位 px |
| max_bytes | 33554432 | 单个图片块的原始字节上限 |
| total_bytes | 67108864 | 所有图片块编码为 Base64 之前的总字节上限 |
| request_bytes | 50331648 | 整个 JSON 请求体字节上限，含 Base64、工具和文本 |
| jpeg_quality | [90,80,70] | JPEG 重编码尝试顺序 |
| shrink_factor | 0.85 | 超字节预算后每轮宽高乘数 |
| shrink_rounds | 4 | 尺寸首次调整后额外允许的缩小轮数 |
| tokens_per_image | 1024 | 每个图片块预留的视觉 token，计入容量预占 |
| context_tokens | null | 留空使用 MODEL_CONTEXT_WINDOW_MIN_TOKENS。按模型实际窗口设置 |

[DeepSeek 官方限制](https://api-docs.deepseek.com/guides/vision/) 优先于放宽限制的配置。以 deepseek- 开头的模型还会检查 15 张及以上时的 4096 px 单边限制。使用自定义模型别名时请设置对应上限。其他供应商按各自部署填写覆盖项。超过内联数量的附件仍保留文本引用，模型可按需重读。

## 处理顺序与排障

1. 主模型请求在进入审计与模型池分配之前统一处理。JPEG、PNG、WebP 和 GIF 按实际内容识别。原始文件和历史引用不改动。需要变换的多帧图片会提示改用静态图。
2. 长图优先沿长轴切片，纵图从上向下，横图从左向右。默认按 ceil((长边 − 80) / 1840) 规划片数。每张源图先保留一个位置，其余名额分给当前分段最长的图。减少片数时重新均分全图，绝不裁掉尾部。单个位置只发送整图。文本和输出预算扣除后，按每片预估 token 加顺序提示开销再次限制名额。
3. 普通图尺寸与字节达标时原样发送。超边长时按最大边长与原长边之比缩小，不放大。变换后的 JPEG 按质量列表尝试，其余静态图使用 PNG。按每块预估大小从小到大分配剩余字节，最终复核整包。超预算请分批发送。
4. 查看 model_image_preprocessed 与 model_image_rejected 日志和 `model_images_total` 指标。指标标签 `outcome` 取值为 `original`（原图）、`resize`（缩放或重编码）、`tile`（切片）和 `rejected`（拒绝）。MODEL_IMAGE_INVALID 表示数据损坏或无法解码，MODEL_IMAGE_LIMIT 表示资源或请求预算不足，MODEL_IMAGE_UNSUPPORTED 表示模型禁用图片、角色不支持或多帧图片需要变换。上游未说明原因的 400 不会自动归因为图片错误。

处理线程中的完整解码、裁剪和重采样可能同时占用多个像素缓冲区。8000 万像素的单个 RGBA 缓冲区约 305 MiB。调整并发前应按 Pod 内存和进程数压测。切片会增加视觉 token，实际费用以供应商统计为准。
