#!/usr/bin/env python3
"""selftest_frame.py - 跨域 iframe 输入能力的回归自检。

为什么需要它：`focus_frame` / `type_digits` 依赖两条容易被平台改版打破的前提——
「父页面能读 iframe 元素」「CDP 键盘事件能送达 iframe 内焦点元素」。
bsk 升级或浏览器大版本更新后，跑一遍本脚本即可确认这两条还成立，
不必拿真实支付去试错（真密码错 3 次会锁卡）。

做法：本地起两个端口（:8001 外层 / :8002 内层），端口不同即不同源。
内层有一个 password 输入框，每次 input 事件把当前值 POST 回 /log。
父页面读不到内层 DOM，但 log 能证明按键到底有没有进去。

用法：
  python selftest_frame.py            # 完整自检
  python selftest_frame.py --keep     # 失败时保留浏览器页面供人工查看

退出码：0 通过 / 1 失败 / 3 环境问题（浏览器未连接）
"""

from __future__ import annotations

import argparse
import http.server
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bsk_driver import BskError, Session, preflight  # noqa: E402

PORT_OUTER, PORT_INNER = 8001, 8002
NEEDLE = f"127.0.0.1:{PORT_INNER}"
DIGITS = "123456"  # 纯测试值，非真实密码（自测用本地 iframe）

OUTER = f"""<!doctype html><html><head><meta charset="utf-8"><title>outer</title>
<style>body{{margin:0;font-family:sans-serif;background:#fff}}h2{{margin:16px}}
#wrap{{margin:60px 40px}}iframe{{width:420px;height:220px;border:2px dashed #999}}</style>
</head><body><h2>outer :{PORT_OUTER}（父页面）</h2>
<div id="wrap"><iframe id="f" src="http://{NEEDLE}/inner"></iframe></div></body></html>"""

INNER = """<!doctype html><html><head><meta charset="utf-8"><title>inner</title>
<style>body{margin:0;background:#eef;font-family:sans-serif}p{margin:8px 12px;font-size:13px}
input{position:absolute;left:40px;top:120px;width:220px;height:36px;font-size:20px;
letter-spacing:8px;border:2px solid #36c}</style></head><body>
<p>inner（跨域 iframe）</p><input id="pw" type="password" maxlength="6" autocomplete="off">
<script>document.getElementById('pw').addEventListener('input', function () {
  fetch('/log?v=' + encodeURIComponent(this.value));});</script></body></html>"""


def _serve(port: int, body: str, log_path: str | None):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if log_path and self.path.startswith("/log"):
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(self.path.split("v=", 1)[-1] + "\n")
                payload = b"ok"
            else:
                payload = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def check(cond: bool, label: str, detail: str = "") -> bool:
    print(("  PASS  " if cond else "  FAIL  ") + label + (f"  [{detail}]" if detail else ""))
    return cond


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="失败时保留浏览器会话")
    args = ap.parse_args()

    try:
        preflight()
    except BskError as e:
        print(f"环境不可用：{e.code} {e.detail}")
        return 3

    log_path = os.path.join(tempfile.gettempdir(), "ctrip_frame_selftest.log")
    open(log_path, "w", encoding="utf-8").close()
    _serve(PORT_OUTER, OUTER, log_path)
    _serve(PORT_INNER, INNER, log_path)
    print(f"自检服务已起：:{PORT_OUTER} 外层 / :{PORT_INNER} 内层（不同源）\n")

    ses = Session()
    ok = False
    try:
        ses.navigate(f"http://127.0.0.1:{PORT_OUTER}/")
        time.sleep(1.0)

        results = []
        # 前提一：跨域 DOM 必须读不到（否则说明同源判据失效，测试失去意义）
        raw = ses.fill_js("#pw", "x")
        results.append(check(
            "NO_ELEMENT" in raw,
            "父页面读不到 iframe 内 DOM（同源策略生效，测试有效）",
            f"返回={raw.strip()[:40]}",
        ))

        idx = ses.frame_index(NEEDLE)
        results.append(check(idx == 0, "frame_index 按 src 定位目标 iframe", f"index={idx}"))

        info = ses.focus_frame(NEEDLE)
        results.append(check(ses.active_frame_index() == idx,
                             "focus_frame 把焦点送进了目标 iframe",
                             f"Tab×{info['tabs']}"))

        ses.type_digits(DIGITS)
        time.sleep(0.6)
        got = [ln.strip() for ln in open(log_path, encoding="utf-8") if ln.strip()]
        results.append(check(bool(got) and got[-1] == DIGITS,
                             "逐位按键真的落进了跨域 iframe",
                             f"最后一条={got[-1] if got else '空'}"))

        ok = all(results)
        print("\n结论：" + ("通过——跨域安全控件可自动输入" if ok else "未通过——机制失效，需人工介入"))
        return 0 if ok else 1
    except BskError as e:
        print(f"自检异常：{e.code} {e.detail}")
        return 1
    finally:
        if not (args.keep and not ok):
            ses.stop()


if __name__ == "__main__":
    sys.exit(main())
