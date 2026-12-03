"""Run exactly one request in a dedicated process with a memory-only provider snapshot."""

import json
import os
import sys
from pathlib import Path

from capture_response import capture_response
from provider_inventory import Provider


def main():
    """Receive secrets over stdin, never argv/files, and emit only redacted capture metadata."""
    os.umask(0o077)
    try:
        data = json.load(sys.stdin)
        provider = Provider(**data["provider"])
        result = capture_response(
            provider, provider.base_url, data["prompt"], Path(data["out_dir"]),
            timeout=data.get("timeout", 240), idle_timeout=90, max_output_tokens=20000, supervised=True,
        )
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0 if result["status"] == "completed" else 2
    except (ValueError, OSError, KeyError, TypeError):
        print(json.dumps({"status": "failed", "request_count": 0,
                          "error_code": "worker_configuration", "error": "采集进程输入或本地文件不可用"}), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
