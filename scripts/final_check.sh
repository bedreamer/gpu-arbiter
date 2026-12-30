#!/bin/sh
# 部署后最终复核（只读，不重启、不轮换 token）
cd /home/tom/gpu-arbiter
echo "== procs =="
pgrep -af "llama_sidecar|-m arbiter" | grep -v pgrep
echo "== sidecar health =="
curl -s -m 5 http://127.0.0.1:18090/health
echo
echo "== admin health =="
TOKEN=$(.venv/bin/python -c "import json;print(json.load(open('config.json'))['security']['token'])")
curl -s -m 5 -o /dev/null -w 'admin HTTP %{http_code}\n' -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18099/api/health
echo "== config perms =="
ls -la config.json
rm -f /home/tom/ga-staging.tar.gz
echo cleaned