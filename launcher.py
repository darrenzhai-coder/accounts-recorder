# -*- coding: utf-8 -*-
"""桌面启动入口：PyInstaller 打包为 exe 时使用。

数据目录约定（便携式，均在 exe 同级）：
  bills/          用户账单源文件
  data/app.db     SQLite 设置/纠正/运行记录
  data/reports/   导出产物

源码运行时等价于：python -m webapp.server --port 8021
"""
from __future__ import annotations

import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

HOST = "127.0.0.1"
DEFAULT_PORT = 8021
PORT_SCAN_LIMIT = 50


def _base_dir() -> Path:
    """打包后返回 exe 所在目录；源码运行时返回项目根目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _find_port(start: int = DEFAULT_PORT) -> int:
    """从 8021 起找一个可用端口（桌面版自动避让占用，不改变服务端逻辑）。"""
    for port in range(start, start + PORT_SCAN_LIMIT):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((HOST, port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"{start}-{start + PORT_SCAN_LIMIT - 1} 范围内没有可用端口")


def _open_browser_when_ready(port: int) -> None:
    """等服务真正监听后再打开浏览器，避免看到「无法访问此网站」。"""
    deadline = time.time() + 15
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex((HOST, port)) == 0:
                webbrowser.open(f"http://{HOST}:{port}/")
                return
        time.sleep(0.2)


def main() -> int:
    base = _base_dir()
    bills = base / "bills"
    data = base / "data"
    reports = data / "reports"
    for path in (bills, data, reports):
        path.mkdir(parents=True, exist_ok=True)

    # 延迟导入：让 PyInstaller 从 webapp 包开始递归收集依赖
    from webapp.server import main as server_main

    port = _find_port()
    threading.Thread(target=_open_browser_when_ready, args=(port,), daemon=True).start()
    return server_main([
        "--host", HOST,
        "--port", str(port),
        "--db", str(data / "app.db"),
        "--source-dir", str(bills),
        "--out-dir", str(reports),
    ])


if __name__ == "__main__":
    raise SystemExit(main())