#!/usr/bin/env python3
"""rescue_pay.py - 抢救「订单已创建、停在待支付」的单子。

与 resume_pay.py 的区别：不在标签页列表里"猜"哪一个是本单的支付页，
而是**点按钮前后做标签页快照，取新出现的那个**。
浏览器里同时躺着多单的 auth.htm / timeOutPage 时，猜就会付错单。

用法：
  python rescue_pay.py --orderid 1128149459161513
  python rescue_pay.py --orderid A --orderid B --orderid C     # 依次抢救

退出码：0 全部已支付 / 2 有单需要人工 / 4 失败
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
from grab import (CONFIG_DEFAULT, _alipay_guest_pay, _alipay_six_digit,  # noqa: E402
                  _has_security_frame, _wait_cashier_ready, confirm_result,
                  die, load_cfg, log, need_human)

ORDER_DETAIL = "https://trains.ctrip.com/webapp/train/booking_detail?orderId={orderid}"
PAID_MARKERS = ("待开售", "抢票待开启", "开启抢票，需登录12306")


def snap(ses: Session) -> set[str]:
    try:
        return {str(t.get("url") or "") for t in ses.tabs()}
    except BskError:
        return set()


def wait_new_tab(ses: Session, before: set[str], needle: str,
                 timeout: float = 25) -> str:
    """等点击后新开、且 URL 含 needle 的标签，返回其 URL（找不到返回空串）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for u in snap(ses) - before:
            if needle in u and "timeOutPage" not in u:
                return u
        time.sleep(1.0)
    return ""


def click_any(ses: Session, labels: tuple, wait: float = 6) -> str:
    for lb in labels:
        try:
            if ses.find(lb, role="button"):
                ses.click_locator(lb, role="button", exact=False, wait=wait)
                return lb
        except BskError:
            continue
    return ""


def rescue_one(ses: Session, oid: str, args) -> bool:
    log(f"######## 订单 {oid} ########")
    ses.new_tab(ORDER_DETAIL.format(orderid=oid))
    time.sleep(4)
    try:
        ses.sync()
    except BskError as e:
        log(f"订单页 sync 失败：{e.code}")
    if any(k in ses.text for k in PAID_MARKERS):
        log("这单已支付（页面显示待开售/抢票待开启），跳过")
        return True

    before = snap(ses)
    label = click_any(ses, ("立即支付", "继续支付", "去支付"), wait=10)
    if not label:
        log("订单页没有「立即支付」按钮，可能在别的状态")
        return False
    log(f"已点「{label}」，等支付页新标签")

    pay_url = wait_new_tab(ses, before, "payment8", timeout=25) or \
        wait_new_tab(ses, before, "payment", timeout=5)
    if not pay_url:
        log("没等到支付页新标签")
        return False
    log(f"支付页：{pay_url[:80]}...")

    # 在自己的 Agent Window 里开标签载入——不碰用户窗口，也不需要 borrow 授权。
    # 用 new_tab 而不是 navigate：支付页弹窗瞬间观察会失效，navigate 必失败。
    ses.new_tab(pay_url)
    time.sleep(3)
    try:
        ses.sync()
    except BskError:
        pass
    m = re.search(r"订单金额[^0-9¥]{0,24}¥?\s*([\d.]+)", ses.text)
    left = re.search(r"剩余时间[:：]\s*(\d{1,2}:\d{2}(?::\d{2})?)", ses.text)
    log(f"金额 ¥{m.group(1) if m else '?'}"
        + (f"（剩余 {left.group(1)}）" if left else ""))

    # 选支付宝 → 新标签打开收银台
    before = snap(ses)
    if not click_any(ses, ("支付宝",), wait=10):
        log("支付页没有「支付宝」按钮")
        return False
    # 点「支付宝」是在**当前页**弹一层「支付宝支付 / 去支付」遮罩，
    # 不点这层「去支付」就不会开收银台（2026-11-09 实测）。
    time.sleep(3)
    hit = click_any(ses, ("去支付", "确认支付", "下一步"), wait=10)
    log(f"遮罩层：{'已点「' + hit + '」' if hit else '没有去支付按钮'}")
    cashier = (wait_new_tab(ses, before, "auth.htm", timeout=20)
               or wait_new_tab(ses, before, "alipay.com", timeout=8))
    if not cashier:
        log("没等到支付宝收银台新标签")
        return False
    log(f"收银台：{cashier[:80]}...")
    ses.new_tab(cashier)
    time.sleep(3)

    _wait_cashier_ready(ses)
    if "登录账户付款" in ses.text or ses.find("手机号码/邮箱", role="textbox"):
        _alipay_guest_pay(ses, args)
    elif "支付密码" in ses.text or _has_security_frame(ses):
        _alipay_six_digit(ses, args)

    if "校验码" in ses.text or "短信" in ses.text:
        need_human(ses, "支付宝要短信校验码，输入后点确定，流程会自动继续。",
                   timeout="8m")

    # 回订单页确认
    ses.new_tab(ORDER_DETAIL.format(orderid=oid))
    time.sleep(2)
    ok = confirm_result(ses)
    if ok:
        log(f"订单 {oid} 已支付")
    else:
        log(f"订单 {oid} 仍未确认支付，可能超时取消 —— 去「我的订单」核对，别重复下单")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description="抢救待支付订单")
    ap.add_argument("--orderid", action="append", required=True)
    ap.add_argument("--config", default=CONFIG_DEFAULT)
    ap.add_argument("--alipay-account", default=None)
    ap.add_argument("--alipay-password", default=None)
    ap.add_argument("--alipay-pay-pwd", dest="alipay_pay_pwd", default=None)
    ap.add_argument("--12306-user", dest="ctrip_12306_user", default=None)
    ap.add_argument("--12306-password", dest="ctrip_12306_password", default=None)
    ap.add_argument("--keep-session", action="store_true")
    args = ap.parse_args()

    cfg = load_cfg(args.config)
    for k in ("alipay_account", "alipay_password", "alipay_pay_pwd",
              "ctrip_12306_user", "ctrip_12306_password"):
        if not getattr(args, k, None):
            setattr(args, k, cfg.get(k))

    try:
        preflight()
    except BskError as e:
        die(e.code, e.detail)

    ses = Session()
    log(f"session={ses.id}")
    results = {}
    try:
        for oid in args.orderid:
            try:
                results[oid] = rescue_one(ses, oid, args)
            except BskError as e:
                log(f"订单 {oid} 失败：{e.code} {e.detail[:160]}")
                results[oid] = False
            time.sleep(1)
        print(json.dumps({"ok": all(results.values()), "results": results},
                         ensure_ascii=False))
        return 0 if all(results.values()) else 2
    finally:
        if not args.keep_session:
            ses.stop()
            log("session 已关闭")


if __name__ == "__main__":
    sys.exit(main())
