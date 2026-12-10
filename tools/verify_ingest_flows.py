# -*- coding: utf-8 -*-
"""Lead 复现「点击开始解析失败」：照 app.js 原样发两种请求。

app.js doIngest()：
  · 拖入/选择文件   → multipart POST /api/ingest，字段名 'files'（可多个）
  · 勾选本地探测项 → JSON POST /api/ingest {"paths": [绝对路径...]}
本脚本用**真实的中文文件名**测两条路径，并打印服务端的原始响应。
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")
PORT = 8061


def raw_request(method: str, path: str, body: bytes | None = None,
                headers: dict[str, str] | None = None) -> tuple[int, str]:
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=body,
                                     method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def multipart(field: str, files: list[tuple[str, bytes]]) -> tuple[bytes, str]:
    boundary = "----dshBoundary7f3a9c"
    out = []
    for name, blob in files:
        out.append(f"--{boundary}\r\n".encode())
        out.append(
            f'Content-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8"))
        out.append(blob)
        out.append(b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def main() -> int:
    sources = sorted(p for p in glob.glob(os.path.join(BASE, "26.9", "*"))
                     if os.path.isfile(p) and p.lower().endswith((".xlsx", ".csv")))
    print("源文件：")
    for path in sources:
        print(f"  {os.path.basename(path)}  ({os.path.getsize(path)} bytes)")
    print()

    server = subprocess.Popen([sys.executable, "-m", "webapp.server", "--port", str(PORT),
                               "--quiet"], cwd=BASE, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                if raw_request("GET", "/api/health")[0] == 200:
                    break
            except Exception:
                time.sleep(0.5)

        print("=" * 78)
        print("路径 A：JSON {\"paths\": [...]}（勾选本地探测项）—— 前端 selectedPaths() 的形态")
        print("=" * 78)
        body = json.dumps({"paths": sources}).encode("utf-8")
        status, text = raw_request("POST", "/api/ingest", body,
                                   {"Content-Type": "application/json"})
        print(f"  HTTP {status}")
        print(f"  响应前 240 字：{text[:240]}")
        print()

        print("=" * 78)
        print("路径 B：multipart 字段 'files'（拖入 / 文件选择框），真实中文文件名")
        print("=" * 78)
        blob, content_type = multipart("files", [(os.path.basename(p), open(p, "rb").read())
                                                 for p in sources])
        status, text = raw_request("POST", "/api/ingest", blob,
                                   {"Content-Type": content_type})
        print(f"  两个文件一起传 → HTTP {status}")
        print(f"  响应前 240 字：{text[:240]}")
        print()

        for path in sources:
            blob, content_type = multipart("files", [(os.path.basename(path),
                                                      open(path, "rb").read())])
            status, text = raw_request("POST", "/api/ingest", blob,
                                       {"Content-Type": content_type})
            print(f"  单传 {os.path.basename(path)[:28]:<30} → HTTP {status}  {text[:150]}")
        print()

        print("=" * 78)
        print("路径 C：multipart 字段用 'file'（单数）—— 契约说也接受")
        print("=" * 78)
        blob, content_type = multipart("file", [(os.path.basename(sources[0]),
                                                 open(sources[0], "rb").read())])
        status, text = raw_request("POST", "/api/ingest", blob,
                                   {"Content-Type": content_type})
        print(f"  HTTP {status}  {text[:200]}")
        print()
        print("=" * 78)
        print("残留检查：out/_uploads/ 是否清理干净")
        print("=" * 78)
        uploads = os.path.join(BASE, "out", "_uploads")
        left = os.listdir(uploads) if os.path.isdir(uploads) else []
        print(f"  {uploads} → {left if left else '（空/不存在）'}")
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
