# -*- coding: utf-8 -*-
"""Web 服务入口（契约 §3）。

默认走 **标准库 http.server**（零第三方依赖，必须能跑）::

    python -m webapp.server --port 8021 --source-dir 26.9 --out-dir out/reports

检测到 ``fastapi`` + ``uvicorn`` 时可用 ``--fastapi`` 切到 ASGI 适配层；两条路径共享
同一个 ``webapp.api.handle``，行为一致。**fastapi 不可用时打印明确原因并以退出码 2
结束，绝不静默回落到 stdlib。**

端口被占用时**不自动顺延**：一键启动脚本与冒烟测试都按固定端口访问，静默换端口会让人
以为服务在 8021 而实际不在。绑定失败即打印原因并以退出码 1 结束。
"""
from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

if __package__ in (None, ""):  # 支持 python webapp/server.py 直接运行
    import pathlib

    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    __package__ = "webapp"

from . import api  # noqa: E402

BANNER = "记账账单自动生成系统"

#: 请求体上限（超出直接 413，避免超大 Content-Length 打爆内存）
MAX_BODY_BYTES = api.MAX_BODY_BYTES


class StdlibHandler(BaseHTTPRequestHandler):
    server_version = f"JizhangWeb/{api.VERSION}"
    protocol_version = "HTTP/1.1"

    # --- 请求体读取 -------------------------------------------------------
    def _read_body(self) -> bytes:
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in encoding:
            return self._read_chunked()
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        if length > MAX_BODY_BYTES:
            raise _TooLarge(length)
        return self.rfile.read(length)

    def _read_chunked(self) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                break
            size_text = line.strip().split(b";")[0]
            try:
                size = int(size_text, 16)
            except ValueError:
                break
            if size == 0:
                self.rfile.readline()  # 末尾 CRLF
                break
            total += size
            if total > MAX_BODY_BYTES:
                raise _TooLarge(total)
            chunks.append(self.rfile.read(size))
            self.rfile.readline()  # 每个分块后的 CRLF
        return b"".join(chunks)

    # --- 统一入口 ---------------------------------------------------------
    def _serve(self, method: str) -> None:
        try:
            body = self._read_body()
        except _TooLarge as exc:
            self._send(413, {"Content-Type": "application/json; charset=utf-8"},
                       json.dumps({"error": f"请求体过大（{exc.size} 字节），上限 "
                                          f"{MAX_BODY_BYTES} 字节",
                                   "status": 413}, ensure_ascii=False).encode("utf-8"))
            return
        except OSError:
            return  # 客户端中断

        split = urlsplit(self.path)
        status, headers, payload = api.handle(
            method, split.path, split.query,
            {k: v for k, v in self.headers.items()}, body)
        self._send(status, headers, payload)

    def _send(self, status: int, headers: "dict[str, str] | None", payload: bytes) -> None:
        try:
            self.send_response(status)
            for key, value in (headers or {}).items():
                if key.lower() == "content-length":
                    continue  # 由本方法统一写，避免与实际字节数不一致
                self.send_header(key, str(value))
            self.send_header("Content-Length", str(len(payload or b"")))
            self.end_headers()
            if self.command != "HEAD" and payload:
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 浏览器提前断开（取消下载），不是错误

    # --- HTTP 方法 --------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        self._serve("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._serve("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._serve("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._serve("PUT")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._serve("OPTIONS")

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", False):
            return
        sys.stderr.write(f"[web] {self.address_string()} {fmt % args}\n")


class _TooLarge(Exception):
    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.size = size


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *args: Any, quiet: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.quiet = quiet


# ---------------------------------------------------------------------------
# stdlib 后端
# ---------------------------------------------------------------------------
def build_server(host: str, port: int, quiet: bool = False) -> QuietThreadingHTTPServer:
    """绑定端口；失败抛出 OSError（由 main 打印可读原因，不打印堆栈）。"""
    return QuietThreadingHTTPServer((host, port), StdlibHandler, quiet=quiet)


def _print_banner(host: str, port: int, backend: str, ctx: api.WebContext) -> None:
    import os

    lines = [
        "",
        "=" * 62,
        f"  {BANNER}  v{api.VERSION}",
        "=" * 62,
        f"  服务地址   : http://{host}:{port}/",
        f"  HTTP 后端  : {backend}",
        f"  运行模式   : 纯离线（只在本地跑，不提供在线模型 / API Key 能力）",
        f"  源文件目录 : {ctx.source_dir}",
        f"  输出目录   : {ctx.out_dir}",
        f"  静态资源   : {ctx.static_dir}"
        + ("" if os.path.isfile(os.path.join(ctx.static_dir, "index.html"))
           else "（index.html 尚未就绪）"),
        f"  持久化     : {ctx.db_path}",
        "=" * 62,
        "",
    ]
    print("\n".join(lines), flush=True)
    for note in ctx.notes:
        print(f"  [提示] {note}", flush=True)


def serve_stdlib(host: str, port: int, quiet: bool = False) -> int:
    try:
        httpd = build_server(host, port, quiet=quiet)
    except OSError as exc:
        print(f"[web] 无法监听 {host}:{port} —— {type(exc).__name__}: {exc}", file=sys.stderr)
        print("[web] 端口可能已被占用；请换一个端口，例如 --port 8022。", file=sys.stderr)
        return 1

    if not quiet:
        _print_banner(host, port, "stdlib http.server", api.get_context())
        print("  停止服务   : 在本窗口按 Ctrl+C\n", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[web] 收到 Ctrl+C，正在关闭……", flush=True)
    finally:
        httpd.server_close()
    return 0


# ---------------------------------------------------------------------------
# fastapi + uvicorn 适配层（可选；缺失时明确报错）
# ---------------------------------------------------------------------------
def build_fastapi_app():
    """构造 FastAPI 应用；fastapi 未安装时返回 (None, 原因)。"""
    try:
        from fastapi import FastAPI, Request
        from fastapi.responses import Response
    except Exception as exc:  # noqa: BLE001
        return None, f"fastapi 不可用：{type(exc).__name__}: {exc}（请 pip install fastapi uvicorn）"

    app = FastAPI(title=BANNER, version=api.VERSION)

    @app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "HEAD", "OPTIONS"])
    async def catch_all(full_path: str, request: Request) -> Response:
        body = await request.body()
        status, headers, payload = api.handle(
            request.method, "/" + full_path, dict(request.query_params),
            dict(request.headers), body)
        # 保留 api.handle 给出的 Content-Type（含 charset=utf-8）；只让 ASGI 自己算长度
        headers = {k: v for k, v in (headers or {}).items()
                   if k.lower() != "content-length"}
        return Response(content=payload, status_code=status, headers=headers)

    return app, ""


def serve_fastapi(host: str, port: int, quiet: bool = False) -> int:
    app, reason = build_fastapi_app()
    if app is None:
        print(f"[web] --fastapi 不可用：{reason}", file=sys.stderr)
        print("[web] 请去掉 --fastapi 使用标准库后端（默认零第三方依赖）。", file=sys.stderr)
        return 2
    try:
        import uvicorn
    except Exception as exc:  # noqa: BLE001
        print(f"[web] --fastapi 需要 uvicorn：{type(exc).__name__}: {exc}", file=sys.stderr)
        print("[web] 请执行 pip install fastapi uvicorn，或去掉 --fastapi。", file=sys.stderr)
        return 2
    if not quiet:
        _print_banner(host, port, "fastapi + uvicorn", api.get_context())
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m webapp.server",
        description=f"{BANNER} · Web 界面",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8021, help="监听端口（默认 8021）")
    parser.add_argument("--db", default="", help="SQLite 路径，默认 out/app.db")
    parser.add_argument("--source-dir", dest="source_dir", default="",
                        help="账单源文件目录，默认 26.9")
    parser.add_argument("--out-dir", dest="out_dir", default="",
                        help="输出产物目录，默认 out/reports")
    parser.add_argument("--static-dir", dest="static_dir", default="",
                        help="前端静态资源目录，默认 webapp/static")
    parser.add_argument("--quiet", action="store_true", help="不打印启动横幅与访问日志")
    parser.add_argument("--fastapi", action="store_true",
                        help="使用 fastapi + uvicorn 适配层（需已安装，否则退出码 2）")
    return parser


def main(argv: "list[str] | None" = None) -> int:
    args = build_parser().parse_args(argv)
    api.configure(db_path=args.db, source_dir=args.source_dir, out_dir=args.out_dir,
                  static_dir=args.static_dir)
    if args.fastapi:
        return serve_fastapi(args.host, args.port, quiet=args.quiet)
    return serve_stdlib(args.host, args.port, quiet=args.quiet)


if __name__ == "__main__":
    raise SystemExit(main())
