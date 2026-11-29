#!/usr/bin/env python3
"""resume_pay.py - 已创建但未支付的携程订单：接着付，不重新下单。

场景：grab.py 中断后订单已创建（14~30 分钟内有效），重跑整条流程会重复下单。
本脚本直接回到支付页完成付款，然后跑 12306 绑定。

用法：
  python resume_pay.py                       # 自动在已打开的标签页里找支付页
  python resume_pay.py --url "https://secure.ctrip.com/webapp/payment8/index?..."  # 指定支付页
  python resume_pay.py --url ... --dry-run   # 只读状态，不点任何按钮

退出码：0 已支付且抢票已开启 / 2 需要人工 / 4 失败
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bsk_driver import BskError, Session, preflight  # noqa: E402
from grab import (CONFIG_DEFAULT, _wait_pay_surface, confirm_result, die,  # noqa: E402
                  load_cfg, log, need_human, pay_surface, phase_12306)

PAY_URL_HINT = "secure.ctrip.com/webapp/payment"
# 注意：不能用「支付成功」做判据——订单页有「支付成功后为您抢票」这种说明文案，会误判成已付款。
PAID_MARKERS = ("待开售", "抢票待开启", "开启抢票，需登录12306")
ORDER_DETAIL = "https://trains.ctrip.com/webapp/train/booking_detail?orderId={orderid}"
ORDER_BREAK = ("https://m.ctrip.com/webapp/train/orderBreak"
               "?bgColor=ffffff&ftColor=000000&orderid={orderid}")


def find_pay_url(ses: Session) -> str:
    for t in ses.tabs():
        url = str(t.get("url") or "")
        if PAY_URL_HINT in url:
            return url
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(description="续付已创建的携程订单")
    ap.add_argument("--url", default=None, help="支付页或订单详情页 URL；不传则自动在标签页里找")
    ap.add_argument("--orderid", default=None, help="携程订单号（会自动打开订单详情页）")
    ap.add_argument("--dry-run", action="store_true", help="只读页面状态，不点按钮")
    ap.add_argument("--expect-amount", default=None)
    ap.add_argument("--alipay-account", default=None)
    ap.add_argument("--alipay-password", default=None)
    ap.add_argument("--alipay-pay-pwd", dest="alipay_pay_pwd", default=None,
                    help="6 位支付密码；默认回退到 --alipay-password")
    ap.add_argument("--12306-user", dest="ctrip_12306_user", default=None)
    ap.add_argument("--12306-password", dest="ctrip_12306_password", default=None)
    ap.add_argument("--config", default=CONFIG_DEFAULT)
    ap.add_argument("--keep-session", action="store_true")
    args = ap.parse_args()

    cfg = load_cfg(args.config)
    args.alipay_account = args.alipay_account or cfg.get("alipay_account")
    args.alipay_password = args.alipay_password or cfg.get("alipay_password")
    args.alipay_pay_pwd = args.alipay_pay_pwd or cfg.get("alipay_pay_pwd")
    args.ctrip_12306_user = args.ctrip_12306_user or cfg.get("ctrip_12306_user")
    args.ctrip_12306_password = args.ctrip_12306_password or cfg.get("ctrip_12306_password")

    try:
        preflight()
    except BskError as e:
        die(e.code, e.detail)

    ses = Session()
    log(f"session={ses.id}")
    try:
        url = args.url or find_pay_url(ses)
        if not url and args.orderid:
            url = ORDER_DETAIL.format(orderid=args.orderid)
        if not url:
            die("no_pay_page", "没找到支付页，请带 --orderid 或 --url 重试")
        log(f"打开：{url[:90]}...")
        ses.navigate(url)
        time.sleep(3)

        # 先判断是不是已经付掉了（避免重复支付）
        try:
            ses.sync()
        except BskError:
            pass
        if any(k in ses.text for k in PAID_MARKERS):
            log("页面已显示支付成功/抢票待开启，跳过支付")
        elif args.dry_run:
            log("=== DRY RUN：只读状态 ===")
            m = re.search(r"订单金额[^0-9¥]{0,24}¥?\s*([\d.]+)", ses.text)
            left = re.search(r"剩余时间[:：]\s*(\d{1,2}:\d{2}(?::\d{2})?)", ses.text)
            log(f"金额 ¥{m.group(1) if m else '?'}  剩余 {left.group(1) if left else '未知'}")
            return 0
        else:
            # 订单详情页：先点「立即支付 / 继续支付」把支付页拉起来
            for label in ("立即支付", "继续支付"):
                if ses.find(label, role="button"):
                    log(f"点击「{label}」")
                    ses.click_locator(label, role="button", exact=False)
                    # 点「立即支付」后携程支付页必在新标签打开（secure.ctrip.com/webapp/payment8）。
                    # 这里只认它，避免抓到上一单遗留的支付宝 auth.htm。
                    _wait_pay_surface(ses, timeout=45, hints=("payment8",))
                    break

        if args.dry_run:
            return 0

        pay_surface(ses, args)
        paid = confirm_result(ses)
        if not paid:
            need_human(ses, "支付未确认成功（可能仍需短信校验或页面未刷新）。"
                            "请在浏览器里完成支付，成功后点「完成」。", timeout="8m")
            ses.observe()
            paid = any(k in ses.text for k in PAID_MARKERS)

        if not paid:
            log("支付仍未确认，订单可能超时取消。去携程「我的订单」核对，不要重复下单。")
            return 2

        phase_12306(ses, args)
        ses.observe()
        if "待开售" in ses.text or "抢票待开启" in ses.text:
            m = re.search(r"抢票时间：\s*([\d.]+ [\d:]+\s*-\s*[\d.]+ [\d:]+)", ses.text)
            log("=== 已支付，抢票已开启 ===")
            log(f"抢票窗口：{m.group(1) if m else '见页面'}")
            print(json.dumps({"ok": True, "paid": True,
                              "window": m.group(1) if m else None}, ensure_ascii=False))
            return 0

        log("已支付，但页面没出现「待开售/抢票待开启」，请人工核对 12306 绑定是否完成")
        return 2
    except BskError as e:
        die(e.code, e.detail)
    finally:
        if not args.keep_session:
            ses.stop()
            log("session 已关闭")


if __name__ == "__main__":
    sys.exit(main())
