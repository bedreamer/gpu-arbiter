#!/bin/sh
# 部署后启动与验证（在 labserver 上执行）
set -e
cd /home/tom/gpu-arbiter
.venv/bin/python scripts/set_token.py config.json
sh scripts/start_sidecar.sh
sh scripts/start_arbiter.sh
sleep 4
echo "== procs =="
pgrep -af "llama_sidecar|-m arbiter" | grep -v pgrep || true
echo "== sidecar health =="
curl -s -m 5 http://127.0.0.1:18090/health
echo
echo "== admin health =="
TOKEN=$(.venv/bin/python -c "import json;print(json.load(open('config.json'))['security']['token'])")
curl -s -m 5 -o /dev/null -w 'HTTP %{http_code}\n' -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18099/api/health
echo "== proxy ports =="
ss -tln | grep -E ':(18080|18081|18090|18099)\b' || true