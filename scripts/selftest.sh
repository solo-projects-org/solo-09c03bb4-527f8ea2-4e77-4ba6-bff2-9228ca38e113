#!/usr/bin/env bash
# 交付前自测：单元/API 测试 + 30 万行流式压力测试。
# 用法：
#   PY=/path/to/python-with-flask bash scripts/selftest.sh
#   STRESS_N=100000 PY=python3 bash scripts/selftest.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PY="${PY:-python3}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

echo "== [1/2] 单元测试 + Flask API 测试 =="
"$PY" -m unittest discover -s tests -p 'test_*.py' -v

echo
echo "== [2/2] 30 万行变更流水流式压力测试 =="
"$PY" tests/stress_run.py "${STRESS_N:-300000}"

echo
echo "ALL SELFTEST STEPS PASSED"
