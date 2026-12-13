#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

NO_START=0
WITH_DEV=0
RECREATE=0
for arg in "$@"; do
  case "$arg" in
    --no-start) NO_START=1 ;;
    --dev) WITH_DEV=1 ;;
    --recreate) RECREATE=1 ;;
  esac
done

PY311=""
for cand in python3.11 python3 python; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 11) else 1)" 2>/dev/null; then
      PY311="$cand"
      break
    fi
  fi
done

if [ -z "$PY311" ]; then
  echo "[ERROR] 未检测到 Python 3.11，请先安装 python3.11 后重试。" >&2
  exit 1
fi

echo "[GPTGodPool] 使用 Python 3.11: $(command -v "$PY311")"

if [ "$RECREATE" = "1" ] && [ -d ".venv" ]; then
  rm -rf .venv
fi

if [ ! -x ".venv/bin/python" ]; then
  "$PY311" -m venv .venv
fi

.venv/bin/python -m pip install -U pip
if [ "$WITH_DEV" = "1" ]; then
  .venv/bin/python -m pip install --prefer-binary -e ".[dev]"
else
  .venv/bin/python -m pip install --prefer-binary -e .
fi

if [ ! -f ".env" ] && [ -f ".env.example" ]; then
  cp .env.example .env
  echo "[GPTGodPool] 已从 .env.example 生成默认 .env 配置。"
fi

echo "[GPTGodPool] 部署完成！控制台地址: http://127.0.0.1:8048 (管理密钥位于 data/admin.key)"
if [ "$NO_START" = "1" ]; then
  exit 0
fi

exec .venv/bin/python -m gptgodpool
