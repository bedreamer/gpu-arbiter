#!/bin/sh
# 幂等启动 llama-cpp 卸载桥 sidecar（crontab @reboot 与手动通用）
cd /home/tom/gpu-arbiter || exit 1
mkdir -p logs
if [ -f logs/sidecar.pid ] && kill -0 "$(cat logs/sidecar.pid)" 2>/dev/null; then
  echo "sidecar already running (pid $(cat logs/sidecar.pid))"
  exit 0
fi
nohup .venv/bin/python sidecar/llama_sidecar.py >> logs/sidecar.out.log 2>> logs/sidecar.err.log &
echo $! > logs/sidecar.pid
echo "sidecar started (pid $!)"