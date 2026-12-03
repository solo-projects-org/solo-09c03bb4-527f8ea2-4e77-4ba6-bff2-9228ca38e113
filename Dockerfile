FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 日档百万行级内存平稳依赖标准库 sqlite3 的运行时库；
# 显式安装 libsqlite3-0 并在构建期验证 _sqlite3 可导入（失败即构建失败）。
RUN apt-get update \
    && apt-get install -y --no-install-recommends libsqlite3-0 \
    && rm -rf /var/lib/apt/lists/* \
    && python -c "import sqlite3; print('sqlite3', sqlite3.sqlite_version)"

# 应用代码、随包样例与大日档样本生成脚本（scripts/gen_large_sample.py）
COPY app ./app
COPY samples ./samples
COPY scripts ./scripts

RUN mkdir -p /data/jobs

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status==200 else 1)"

# 容器内使用 gunicorn 启动；CSV 逐行流式解析、日档索引落在 /data 卷的 SQLite 文件
CMD ["gunicorn", "-w", "2", "--threads", "4", "-b", "0.0.0.0:8000", "--timeout", "300", "--graceful-timeout", "30", "app.server:app"]
