#!/bin/sh
# 幂等启动 GPU Arbiter（crontab @reboot 与手动通用）
cd /home/tom/gpu-arbiter || exit 1
mkdir -p logs
if [ -f logs/arbiter.pid ] && kill -0 "$(cat logs/arbiter.pid)" 2>/dev/null; then
  echo "arbiter already running (pid $(cat logs/arbiter.pid))"
  exit 0
fi
nohup .venv/bin/python -m arbiter --config config.json >> logs/arbiter.out.log 2>> logs/arbiter.err.log &
echo $! > logs/arbiter.pid
echo "arbiter started (pid $!)"