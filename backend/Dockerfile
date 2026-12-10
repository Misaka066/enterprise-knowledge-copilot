ARG PYTHON_BASE=python:3.11-slim-trixie@sha256:db20d8506e2f15b6db39b40b6015ca46bae855dec6dd326d462cfe79ae972893
FROM ${PYTHON_BASE} AS dependencies

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_PROJECT_ENVIRONMENT=/opt/ekc-venv \
    PATH="/opt/ekc-venv/bin:$PATH"

WORKDIR /app

RUN python -m pip install --no-cache-dir uv==0.11.2

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

FROM ${PYTHON_BASE} AS runtime
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH="/opt/ekc-venv/bin:$PATH"
WORKDIR /app
# 系统安全修复随镜像构建应用；运行镜像不携带uv/pip等构建工具。
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
    # 系统登录/挂载/终端管理在应用容器中没有调用者；合法卸载保留余下包元数据。
    # Debian 将其标为通用系统 Essential，镜像不承担交互系统登录或宿主运维。
    && apt-get purge -y --allow-remove-essential mount util-linux login bsdutils liblastlog2-2 libmount1 libblkid1 libsmartcols1 libsqlite3-0 ncurses-bin \
    && rm -f /usr/local/lib/python3.11/lib-dynload/_sqlite3*.so \
    && rm -rf /usr/local/lib/python3.11/sqlite3 \
    && python -m pip uninstall -y pip setuptools wheel
COPY --from=dependencies /opt/ekc-venv /opt/ekc-venv

# 仅复制运行时入口和资源，测试与实验脚本继续保留在源码/CI。
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini entrypoint.sh ./
COPY scripts/__init__.py scripts/seed_admin.py scripts/verify_restore.py scripts/resegment_fts.py ./scripts/
# 网页 Agent 合同加载器同时校验 corpus 文件，三者须一起发布。
COPY evals/real_provider_it_ops_v1.json evals/it_service_agent_v1.json evals/real_provider_it_ops_v1.md ./evals/
RUN python -m compileall -q app scripts \
    && groupadd --gid 10001 ekc && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin ekc \
    && install -d -o 10001 -g 10001 -m 0750 /data/uploads /data/uploads/.operations

USER 10001:10001

EXPOSE 8000

ENTRYPOINT ["/bin/sh", "/app/entrypoint.sh"]
