"""最小真实模型连通性与约束核验 (计划 §2.1/§6 阶段③前置)。

默认只做 dry-run: 构造请求并在发送前拦截, 不产生网络调用。加 `--live` 才向
OpenCode Go 发一条极短请求, 用于确认凭据、模型 ID 与 max 强度可用。

凭据来源: OPENCODE_GO_API_KEY 环境变量, 或 --key-file (默认项目根目录的
opencode_api-key.txt)。输出只记录模型配置与用量, 不写 key。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from llmboard.ai import ModelClient                      # noqa: E402
from qa.model_guard import (EXPECTED_EFFORT, EXPECTED_MODEL,  # noqa: E402
                            enforce_model_policy, guard_client)


def _read_key(path):
    text = Path(path).read_text(encoding="utf-8").strip()
    return text.splitlines()[0].strip() if text else ""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", default="")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    key = ""
    source = ""
    if args.key_file:
        key = _read_key(args.key_file)
        source = str(args.key_file)
    else:
        import os
        key = os.environ.get("OPENCODE_GO_API_KEY") or ""
        source = "env:OPENCODE_GO_API_KEY"
        if not key:
            fallback = ROOT / "opencode_api-key.txt"
            if fallback.exists():
                key = _read_key(fallback)
                source = fallback.name
    if not key:
        print("BLOCKED: 没有 OpenCode Go 凭据 (OPENCODE_GO_API_KEY / --key-file)")
        return 2
    client = ModelClient("opencode-go", key=key, model=EXPECTED_MODEL,
                         effort=EXPECTED_EFFORT)
    guard_client(client)
    payload = client._payload([{"role": "user", "content": "只回复 OK"}], 64)
    enforce_model_policy(client, payload)
    evidence = {"provider_kind": client.kind, "base_url": client.base_url,
                "model": payload["model"], "effort": payload["reasoning_effort"],
                "credential_source": source, "live": bool(args.live)}
    status = 0
    if args.live:
        started = time.monotonic()
        try:
            result = client.chat([{"role": "system", "content": "You are a smoke test."},
                                  {"role": "user", "content": "只回复 OK"}], 64)
            evidence["status"] = "PASS"
            evidence["duration_seconds"] = round(time.monotonic() - started, 2)
            evidence["usage"] = result.get("usage") or {}
            evidence["finish_reason"] = result.get("finish_reason") or ""
            evidence["answer_length"] = len(
                str((result.get("message") or {}).get("content") or ""))
        except Exception as exc:                 # noqa: BLE001
            evidence["status"] = "FAIL"
            evidence["error"] = str(exc)[:500]
            status = 1
    else:
        evidence["status"] = "DRY-RUN"
    out = Path(args.out) if args.out else (
        ROOT / "qa" / "reports" / time.strftime("%Y%m%d-%H%M%S-real-model") /
        "real-model-smoke.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"{evidence['status']}: {evidence['provider_kind']}/"
          f"{evidence['model']} effort={evidence['effort']}")
    print(f"evidence: {out}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
