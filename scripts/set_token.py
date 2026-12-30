"""在 labserver 上生成 security.token 并写入 config.json（chmod 600）。

token 不打印、不进日志、不进报告 —— 只说「已配置」。
用法：.venv/bin/python scripts/set_token.py [config.json 路径]
"""
import json
import os
import secrets
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "config.json"
with open(path, encoding="utf-8") as f:
    cfg = json.load(f)

token = secrets.token_urlsafe(32)
cfg.setdefault("security", {})["token"] = token

with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
    f.write("\n")
os.chmod(path, 0o600)
print("token set (value not printed); config.json chmod 600 done")