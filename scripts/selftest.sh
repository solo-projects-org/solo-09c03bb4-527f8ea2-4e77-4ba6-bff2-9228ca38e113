#!/usr/bin/env bash
# 交付前自测：单元/API 测试 + 30 万行变更流水压力 + 不同单日行数峰值内存对照。
# 用法：
#   PY=/path/to/python-with-flask bash scripts/selftest.sh
#   STRESS_N=100000 PY=python3 bash scripts/selftest.sh
#   MEMORY_SIZES=20000,100000,300000 bash scripts/selftest.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PY="${PY:-python3}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

echo "== [1/3] 单元测试 + Flask API 测试（31 项） =="
"$PY" -m unittest discover -s tests -p 'test_*.py' -v

echo
echo "== [2/3] 30 万行变更流水流式压力测试 =="
"$PY" tests/stress_run.py "${STRESS_N:-300000}"

echo
echo "== [3/3] 不同单日明细行数下的峰值 RSS 对照（SQLite 磁盘索引） =="
# 默认小档位保证几分钟内跑完；交付报告中的 10万/50万/100万 数据用：
#   MEMORY_SIZES=100000,500000,1000000 bash scripts/selftest.sh
MEM_SIZES="${MEMORY_SIZES:-20000,100000,200000}"
export MEMORY_DAYS="${MEMORY_DAYS:-1}"
export MEMORY_CHANGES="${MEMORY_CHANGES:-20}"
"$PY" tests/memory_compare.py "$MEM_SIZES"

echo
echo "ALL SELFTEST STEPS PASSED"
