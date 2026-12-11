#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把比特浏览器页面里的二维码实时显示到一个本地网页，不落盘、自动刷新。

依赖：pip install playwright requests

用法：
  python qr_live.py --ws "ws://127.0.0.1:xxxx/devtools/browser/xxxx" --port 8765
  python qr_live.py --profile-id <窗口id> --port 8765 --refresh

然后浏览器打开：http://127.0.0.1:8765
"""

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright

from qr_capture import click_refresh, find_qr, get_ws, pick_page

STATE = {"png": b"", "ts": 0.0, "error": ""}
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>实时二维码</title>
<style>body{font-family:sans-serif;text-align:center;padding:20px}img{image-rendering:pixelated;max-width:100%%}</style>
</head><body>
<h3>实时二维码</h3>
<img id="qr" alt="loading...">
<p id="status"></p>
<script>
const INTERVAL = %d;
function refresh(){
  document.getElementById('qr').src = '/qr.png?t=' + Date.now();
}
setInterval(refresh, INTERVAL);
refresh();
setInterval(function(){
  fetch('/status').then(r=>r.json()).then(d=>{
    document.getElementById('status').textContent =
      d.error ? ('错误: '+d.error) : ('更新: '+d.ts);
  });
}, INTERVAL);
</script>
</body></html>""" % (int(INTERVAL * 1000))
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/qr.png":
            with LOCK:
                data = STATE["png"]
            if not data:
                self._send(404, b"no qr yet", "text/plain")
                return
            self._send(200, data, "image/png")
            return

        if path == "/status":
            with LOCK:
                body = json.dumps({"ts": STATE["ts"], "error": STATE["error"]}, ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
            return

        self._send(404, b"not found", "text/plain")


INTERVAL = 2.0


def main() -> None:
    global INTERVAL
    ap = argparse.ArgumentParser()
    ap.add_argument("--ws", help="CDP ws 地址")
    ap.add_argument("--profile-id", help="比特窗口 id")
    ap.add_argument("--api", default="http://127.0.0.1:54345", help="比特本地 API 地址")
    ap.add_argument("--port", type=int, default=8765, help="本地网页端口，默认 8765")
    ap.add_argument("--interval", type=float, default=2.0, help="抓取/网页刷新间隔秒数")
    ap.add_argument("--refresh", action="store_true", help="每轮先点一次页面上的刷新按钮")
    ap.add_argument("--qr-selector", help="自定义二维码选择器")
    ap.add_argument("--refresh-selector", help="自定义刷新按钮选择器")
    args = ap.parse_args()
    INTERVAL = args.interval

    if not args.ws and not args.profile_id:
        print("[X] 请传 --ws 或 --profile-id")
        return

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[*] 打开网页查看二维码：http://127.0.0.1:{args.port}")

    try:
        with sync_playwright() as pw:
            ws = args.ws or get_ws(args.profile_id, args.api)
            browser = pw.chromium.connect_over_cdp(ws)
            context = browser.contexts[0]
            page = pick_page(context)
            print(f"[*] 监听页面：{page.url}")

            while True:
                err = ""
                try:
                    if args.refresh:
                        click_refresh(page, args.refresh_selector)
                        time.sleep(0.5)
                    loc = find_qr(page, args.qr_selector)
                    png = loc.screenshot() if loc else page.screenshot()
                except Exception as e:
                    err = str(e)
                    png = b""
                with LOCK:
                    STATE.update({"png": png, "ts": time.strftime("%H:%M:%S"), "error": err})
                time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        print("\n已停止。")


if __name__ == "__main__":
    main()
