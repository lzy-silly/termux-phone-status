#!/usr/bin/env bash
# 在 Termux 里启动手机状态服务
# 用法：./start.sh            默认 8080
#       ./start.sh --verbose  打印每个请求

cd "$(dirname "$0")" || exit 1

# 持有唤醒锁，避免熄屏后服务被挂起（没有 termux-api 时跳过）
if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock
fi

exec python server.py "$@"
