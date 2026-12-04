#!/usr/bin/env python3
"""手机状态服务：在 Termux 里跑起来，局域网内任何设备都能用浏览器查看。

用法：
    python server.py                 # 默认 8080 端口
    python server.py --port 8080
    python server.py --demo          # 模拟数据，用来在电脑上预览界面
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import collector as collector_mod

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE_DIR, "web")

_page_cache = {"mtime": None, "body": None}


def load_page():
    """页面读进内存，文件改动后自动重新加载（方便改样式时不用重启）。"""
    path = os.path.join(WEB_DIR, "index.html")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return (
            b"<!doctype html><meta charset=utf-8><h1>web/index.html not found</h1>"
            b"<p>Please keep index.html next to server.py.</p>",
            "text/html; charset=utf-8",
        )
    if _page_cache["mtime"] != mtime or _page_cache["body"] is None:
        try:
            with open(path, "rb") as fp:
                _page_cache["body"] = fp.read()
            _page_cache["mtime"] = mtime
        except OSError:
            pass
    return _page_cache["body"], "text/html; charset=utf-8"


def local_addresses():
    addrs = []
    try:
        primary = collector_mod._primary_ip()
    except Exception:
        primary = None
    if primary and primary != "127.0.0.1":
        addrs.append(primary)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip.startswith("127.") or ip == "0.0.0.0" or ip in addrs:
                continue
            addrs.append(ip)
    except OSError:
        pass
    return addrs


class Handler(BaseHTTPRequestHandler):
    server_version = "PhoneStatus/1.0"
    protocol_version = "HTTP/1.1"
    timeout = 20  # 空闲长连接不能一直占着线程
    collector = None
    verbose = False

    # ---- 基础输出

    def _send(self, code, body, content_type, extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, payload, code=200):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self._send(code, body, "application/json; charset=utf-8")

    # ---- 路由

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path in ("", "/", "/index.html"):
            body, ctype = load_page()
            self._send(200, body, ctype)
        elif path == "/api/status":
            snapshot = self.collector.snapshot() if self.collector else {}
            snapshot["ok"] = True
            snapshot["server_time"] = time.time()
            self._json(snapshot)
        elif path == "/api/history":
            name = (parse_qs(parsed.query).get("range") or ["1d"])[0]
            payload = self.collector.query_history(name) if self.collector else {}
            payload["ok"] = True
            self._json(payload)
        elif path == "/api/health":
            self._json({"ok": True, "ts": time.time()})
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def do_HEAD(self):
        self.do_GET()

    def log_message(self, fmt, *args):
        if self.verbose:
            sys.stderr.write(
                "%s  %s  %s\n" % (time.strftime("%H:%M:%S"), self.address_string(), fmt % args)
            )


def main(argv=None):
    config = {}
    config_path = os.path.join(BASE_DIR, "config.json")
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as fp:
                config = json.load(fp)
        except (OSError, ValueError) as exc:
            print("config.json 读取失败，使用默认值：%s" % exc)

    parser = argparse.ArgumentParser(description="手机状态监控服务")
    parser.add_argument("--host", default=config.get("host", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(config.get("port", 8080)))
    parser.add_argument("--interval", type=float, default=float(config.get("interval", 2.0)))
    parser.add_argument(
        "--history-days", type=int, default=int(config.get("history_days", 7))
    )
    parser.add_argument("--demo", action="store_true", help="用模拟数据预览界面")
    parser.add_argument("--verbose", action="store_true", help="打印每个请求")
    args = parser.parse_args(argv)

    if args.demo:
        engine = collector_mod.DemoCollector(interval=args.interval)
    else:
        history_file = os.path.join(BASE_DIR, "data", "history.jsonl")
        try:
            os.makedirs(os.path.dirname(history_file), exist_ok=True)
        except OSError:
            history_file = None
        engine = collector_mod.Collector(
            interval=args.interval,
            history_days=args.history_days,
            persist_path=history_file,
        )

    Handler.collector = engine
    Handler.verbose = args.verbose
    engine.start()

    try:
        httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        engine.stop()
        print("端口 %d 无法监听：%s" % (args.port, exc))
        print("如果提示地址已被占用，先执行：pkill -f server.py")
        return 1

    httpd.daemon_threads = True

    addrs = local_addresses()
    print("手机状态服务已启动%s" % ("（演示模式，数据为模拟值）" if args.demo else ""))
    if addrs:
        for ip in addrs:
            print("  浏览器打开   http://%s:%d" % (ip, args.port))
    else:
        print("  未检测到局域网地址，请确认已连接 WiFi")
    print("  健康检查     http://127.0.0.1:%d/api/health" % args.port)
    print("  采集间隔     %.1f 秒" % args.interval)
    if not args.demo:
        print("  历史保留     %d 天（data/history.jsonl）" % args.history_days)
    print("  按 Ctrl-C 停止")
    sys.stdout.flush()

    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n正在停止…")
    finally:
        httpd.shutdown()
        httpd.server_close()
        engine.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
