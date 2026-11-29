#!/usr/bin/env python3
"""pipeline.py - 一条命令跑完「查旧单 → 建单 → 付款 → 绑 12306」。

为什么要有这个脚本：bsk daemon 在本机无法做成常驻服务（schtasks 被安全
策略黑名单拦截，`bsk daemon` 没有 install 子命令），只能与调用方同生命周期。
把这个调用方放在**用户自己的终端窗口**里，就彻底摆脱「会话回合结束即回收」
的问题——这正是它在 agent 会话里反复被掐断的根源。

用法：
  python pipeline.py --train G7058 --date 2027-01-08 --from 上海 --to 昆山南
  python pipeline.py --spec g7058.json          # {"train":..,"date":..,"from":..,"to":..}

退出码：0 成功 / 2 需人工 / 4 失败 / 5 订单超时关闭 / 9 参数或环境问题
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, HERE)

BSK = os.path.expanduser("~/.local/bin/bsk.exe")
PY = sys.executable
ENV = dict(os.environ, BSK_AUTO_START="0", PYTHONIOENCODING="utf-8")


def log(m: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True)


def daemon_up() -> bool:
    r = subprocess.run([BSK, "status", "--json"], capture_output=True, text=True,
                       env=ENV, encoding="utf-8", errors="replace")
    return r.returncode == 0 and "edge" in (r.stdout or "")


def ensure_daemon():
    """daemon 不在就自己起一个，返回需要负责收尾的进程（否则 None）。"""
    if daemon_up():
        log("daemon 已在线，复用")
        return None
    log("daemon 不在，启动")
    p = subprocess.Popen([BSK, "daemon", "start", "--foreground"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=ENV)
    for _ in range(20):
        time.sleep(1.5)
        if daemon_up():
            log(f"daemon 就绪 pid={p.pid}")
            return p
    log("daemon 起不来：检查 Edge 是否打开、扩展是否启用")
    return p


def run_script(args: list[str], timeout: int = 600) -> tuple[int, str]:
    log("执行：" + " ".join(args))
    r = subprocess.run([PY] + args, cwd=SKILL, capture_output=True, text=True,
                       env=ENV, encoding="utf-8", errors="replace", timeout=timeout)
    out = (r.stdout or "") + (("\n[stderr] " + r.stderr) if (r.stderr or "").strip() else "")
    print(out, flush=True)
    return r.returncode, out


def main() -> int:
    ap = argparse.ArgumentParser(description="携程抢票全链路（建单+付款+绑定）")
    ap.add_argument("--spec", default=None, help="JSON 文件，含 train/date/from/to")
    ap.add_argument("--train")
    ap.add_argument("--date")
    ap.add_argument("--from", dest="from_station")
    ap.add_argument("--to", dest="to_station")
    a = ap.parse_args()

    if a.spec:
        with open(a.spec, encoding="utf-8") as f:
            d = json.load(f)
        train, date = d["train"], d["date"]
        frm, to = d["from"], d["to"]
    else:
        if not (a.train and a.date and a.from_station and a.to_station):
            log("缺少参数：需要 --train/--date/--from/--to，或用 --spec")
            return 9
        train, date, frm, to = a.train, a.date, a.from_station, a.to_station

    log(f"目标：{train} {frm}→{to} {date}")

    from bsk_driver import BskError, Session  # noqa: E402
    from grab import lookup_order  # noqa: E402

    holder = ensure_daemon()
    if not daemon_up():
        return 9
    try:
        # 1) 先查旧单，绝不重复下单
        oid, status = "", ""
        try:
            ses = Session()
            try:
                oid, status = lookup_order(ses, train, date)
            finally:
                ses.stop()
        except BskError as e:
            log(f"订单列表读取失败（{e.code}），按无单处理")
        log(f"已有订单：{oid or '无'} 状态：{status or '未知'}")

        if oid and status == "待开售":
            log("该车次已下单且抢票已开启，无需重复操作")
            return 0
        if oid and status == "抢票待开启":
            log("已支付但未绑定 12306，补绑定")
            rc, _ = run_script(["scripts/bind_12306.py", "--orderid", oid])
            return rc

        # 2) 建单（rc=2 表示建单成功但待支付，属正常）
        if not (oid and status == "待支付"):
            rc, out = run_script(["scripts/grab.py", "--train", train, "--date", date,
                                  "--from", frm, "--to", to, "--no-pay"])
            m = re.search(r"订单\s*(\d{12,})", out)
            if not m:
                log(f"建单失败 rc={rc}，未解析到订单号")
                return rc or 9
            oid = m.group(1)
            log(f"订单号={oid}（30 分钟内需付款）")

        # 3) 付款
        rc, _ = run_script(["scripts/pay2.py", "--orderid", oid])
        log(f"支付 rc={rc}（0成功 2需人工 4失败 5超时关闭）")
        if rc != 0:
            log(f"未付款订单：{oid}")
            return rc

        # 4) 绑定 12306 激活抢票
        rc2, _ = run_script(["scripts/bind_12306.py", "--orderid", oid])
        log(f"绑定 rc={rc2}")

        # 5) 定案
        try:
            ses = Session()
            try:
                oid2, st2 = lookup_order(ses, train, date)
            finally:
                ses.stop()
            log(f"最终：订单 {oid2} 状态 {st2}")
        except BskError:
            pass
        return rc2
    finally:
        if holder is not None:
            try:
                holder.terminate()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
