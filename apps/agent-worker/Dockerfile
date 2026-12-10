# agent-worker：依赖用 uv + 根 uv.lock 解析（与本地/CI 同一口径）。
# 不要改回 pip 手工列表：packages/* 之间是 uv workspace 依赖（[tool.uv.sources] … workspace = true），
# 且传递依赖（如 muad-agent-core → muad-skill-sdk）也会绕过手工清单导致解析失败。
# syntax=docker/dockerfile:1

FROM node:24-bookworm-slim AS node-runtime

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
RUN apt-get update \
 && apt-get install -y --no-install-recommends libstdc++6 \
 && rm -rf /var/lib/apt/lists/* \
 && node --version
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/usr/local \
    LOG_DIR=/var/log/muad \
    API_MESSAGES_FILE=/app/config/api-messages.yaml
COPY pyproject.toml uv.lock ./
COPY config ./config
COPY migrations ./migrations
COPY packages ./packages
COPY apps ./apps
# 审核 so 后端（产物见 deploy/artifacts/adjudication/README.md；二进制不入库，CI 需先产出该文件）
COPY deploy/artifacts/adjudication/libmuad_adjudicate.so /app/lib/libmuad_adjudicate.so
RUN chmod 755 /app/lib/libmuad_adjudicate.so
RUN uv sync --frozen --no-dev --no-editable --package muad-agent-worker \
 && python -m muad_egress_site --install
# 非 root 运行（固定 UID/GID 10001，便于 k8s securityContext 与 PVC fsGroup 对齐）
RUN groupadd --gid 10001 muad \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin muad \
 && mkdir -p /var/log/muad /var/cache/muad/skills /app \
 && chown -R muad:muad /var/log/muad /var/cache/muad /app
USER muad

EXPOSE 8002
CMD ["uvicorn", "muad_agent_worker.main:app", "--host", "0.0.0.0", "--port", "8002"]
