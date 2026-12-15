#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
上海9号线金桥周边自如房源地图 · 在线版 Web 服务
- 零第三方 Web 框架依赖（纯 Python 标准库 http.server）
- 提供 /api/data、/api/refresh、/api/status 接口
- 支持后台并发抓取、实时进度查询与本地缓存
"""

import argparse
import json
import os
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from crawler import STATIONS, crawl_all

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(BASE_DIR, "data.json")
INDEX_PATH = os.path.join(BASE_DIR, "index.html")


class CrawlState:
    def __init__(self, max_pages: int = 13, workers: int = 4) -> None:
        self.max_pages = max_pages
        self.workers = workers
        self.lock = threading.Lock()
        self.state = "idle"
        self.done = 0
        self.total = len(STATIONS)
        self.current_station = ""
        self.error = ""
        self.data = self._load_cache()

    def _load_cache(self):
        if os.path.exists(CACHE_PATH):
            try:
                with open(CACHE_PATH, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return None
        return None

    def start_crawl(self) -> bool:
        with self.lock:
            if self.state == "crawling":
                return False
            self.state = "crawling"
            self.done = 0
            self.total = len(STATIONS)
            self.current_station = ""
            self.error = ""

        def _run():
            try:
                def _on_prog(done: int, total: int, station_name: str):
                    with self.lock:
                        self.done = done
                        self.total = total
                        self.current_station = station_name

                result = crawl_all(
                    max_pages=self.max_pages,
                    workers=self.workers,
                    on_progress=_on_prog,
                )
                with open(CACHE_PATH, "w", encoding="utf-8") as f:
                    json.dump(result, f, ensure_ascii=False, indent=2)
                with self.lock:
                    self.data = result
                    self.state = "idle"
            except Exception as exc:
                with self.lock:
                    self.error = str(exc)
                    self.state = "idle"

        threading.Thread(target=_run, daemon=True).start()
        return True

    def status_dict(self) -> dict:
        with self.lock:
            return {
                "state": self.state,
                "done": self.done,
                "total": self.total,
                "current_station": self.current_station,
                "error": self.error,
                "has_data": self.data is not None,
                "updated_at": self.data.get("updated_at") if self.data else None,
            }


def make_handler(crawl_state: CrawlState):
    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, obj: dict, code: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                with open(INDEX_PATH, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/data":
                with crawl_state.lock:
                    data = crawl_state.data
                    state = crawl_state.state
                if data is not None:
                    self._send_json(data)
                else:
                    if state != "crawling":
                        crawl_state.start_crawl()
                    self._send_json({"status": "crawling"})
                return

            if path == "/api/status":
                self._send_json(crawl_state.status_dict())
                return

            self.send_error(404, "Not Found")

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            if path == "/api/refresh":
                started = crawl_state.start_crawl()
                self._send_json({"started": started, **crawl_state.status_dict()})
                return
            self.send_error(404, "Not Found")

        def log_message(self, fmt: str, *args) -> None:
            print(f"[http] {self.address_string()} - {fmt % args}")

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="上海9号线自如房源地图 · 在线版服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument("--max-pages", type=int, default=13, help="每站最多抓取页数（默认 13）")
    parser.add_argument("--workers", type=int, default=4, help="并发线程数（默认 4）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args()

    state = CrawlState(max_pages=args.max_pages, workers=args.workers)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    url = f"http://{args.host}:{args.port}/"
    print(f"自如房源地图在线版已启动：{url}")
    print("按 Ctrl+C 停止服务。")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
