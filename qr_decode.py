#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
解析 Google IAP 二维码页面（challenge/iap/qrcode）中的二维码内容。

依赖：
    pip install opencv-python playwright requests

用法：
    python qr_decode.py --ws "ws://127.0.0.1:xxxx/devtools/browser/xxxx"
    python qr_decode.py --profile-id <窗口id>
    python qr_decode.py --profile-id <窗口id> --wait 60

输出：
    二维码里编码的地址，例如 devicephoneverification/begin?... 的完整 URL。

注意：
    仅用于你本人账号。解析出的链接应在手机上的官方 Google App / 浏览器里打开完成验证，
    不要用它伪造手机环境或绕过 Google 的风控/设备验证。
"""

import argparse
import sys
import time

try:
    import cv2
    import numpy as np
    from playwright.sync_api import sync_playwright
except ImportError as e:
    print(f"[X] 缺少依赖：{e}")
    print("    请运行：pip install opencv-python playwright requests")
    sys.exit(1)

from qr_capture import find_qr, get_ws


def decode_qr_png(png: bytes) -> str:
    arr = np.frombuffer(png, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return ""
    detector = cv2.QRCodeDetector()
    data, _, _ = detector.detectAndDecode(img)
    return data or ""


def find_target_page(context):
    for p in context.pages:
        try:
            url = p.url.lower()
            if "challenge/iap/qrcode" in url or "devicephoneverification" in url:
                return p
        except Exception:
            continue
    for p in context.pages:
        try:
            body = p.inner_text("body", timeout=1500).lower()
            if "二维码" in body or "qr code" in body or "scan" in body:
                return p
        except Exception:
            continue
    return context.pages[0] if context.pages else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ws", help="CDP ws 地址")
    ap.add_argument("--profile-id", help="比特窗口 id")
    ap.add_argument("--api", default="http://127.0.0.1:54345", help="比特本地 API 地址")
    ap.add_argument("--wait", type=int, default=60, help="等待二维码出现的最长秒数，默认 60")
    ap.add_argument("--qr-selector", help="自定义二维码元素选择器")
    args = ap.parse_args()

    if not args.ws and not args.profile_id:
        print("[X] 请传 --ws 或 --profile-id")
        return

    with sync_playwright() as pw:
        ws = args.ws or get_ws(args.profile_id, args.api)
        print(f"[*] 连接 CDP：{ws}")
        browser = pw.chromium.connect_over_cdp(ws)
        context = browser.contexts[0]
        page = find_target_page(context)
        if page is None:
            print("[X] 没找到可用页面")
            return
        print(f"[*] 当前页面：{page.url}")

        deadline = time.time() + args.wait
        while time.time() < deadline:
            loc = find_qr(page, args.qr_selector)
            if loc:
                try:
                    data = decode_qr_png(loc.screenshot())
                    if data:
                        print("\n[OK] 二维码内容：")
                        print(data)
                        return
                except Exception as e:
                    print(f"[!] 解析二维码元素失败：{e}")
            time.sleep(1)

        print("[X] 等待超时，未解析到二维码内容。")
        print("    如果页面验证码不是标准二维码，可把截图发我，我再调整识别方式。")


if __name__ == "__main__":
    main()
