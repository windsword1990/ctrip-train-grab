#!/usr/bin/env python3
"""pay3.py - 携程火车票「订单 → 支付宝收银台」全自动支付（v2，2026-11-15 实测定稿）。

本版把 2026-11-15 跑通 G7058 订单（1128149546813100）的链路固化下来，
替换 pay2.py 的 OS 打字方案（新版收银台已不接受 OS 按键流）。

链路与关键坑：
  1. booking_detail 点「立即支付」——React 按钮只认 __reactProps__.onClick 直调
  2. 点之前必须覆写 window.open：payment8 的 tripsignature 一次性，
     站点新开的 user 标签 agent 接不了手，必须让支付页开在会话自己的标签里
  3. payment8 选「支付宝」→ 等「去支付」弹层渲染（2~4s）→ 点它 → 收银台新标签
  4. auth.htm 收银台 URL 同样一次性：绝不能重载，必须当轮跑完
  5. 账户名/密码：CDP fill --ref（新版 aliedit 拒绝 OS 按键与粘贴，但接受 fill 直写，
     回读 filled、截图 6 圆点）
  6. 提交：a11y 点「下一步/确定」→ 失败再 CDP Enter
  7. 手机短信校验层：脚本停在 layer-sms 并返回 "sms"，需人工在手机端确认

用法：
  python pay3.py --orderid 1128149546813100
退出码：0 已支付 / 2 需要人工 / 4 失败 / 5 交易超时 / 8 状态未确认
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bsk_driver import BskError, Session, run, preflight  # noqa: E402
import pay2  # noqa: E402
from grab import CONFIG_DEFAULT, load_cfg, log  # noqa: E402

ORDER_DETAIL = "https://trains.ctrip.com/webapp/train/booking_detail?orderId={orderid}"
PAID_MARKERS = ("待开售", "抢票待开启", "抢票中", "出票中", "已完成")

# React fiber 直调：ctrip 页面的按钮全部绑在 React 委托上，
# CDP/JS click 都点不动（2026-11-15 实测），只有直接调 props.onClick 有效。
FIRE_CLICK = """(function(){
  var els=[].slice.call(document.querySelectorAll('button, a, [role=button], div, span'));
  for(var i=0;i<els.length;i++){
    var el=els[i];
    var t=(el.textContent||'').replace(/\\s+/g,'');
    if(t !== '__TXT__') continue;
    var r=el.getBoundingClientRect();
    if(r.width<5) continue;
    var hops=0, cur=el;
    while(cur && hops<8){
      var keys=Object.keys(cur);
      for(var k=0;k<keys.length;k++){
        if(keys[k].indexOf('__reactProps')===0){
          var p=cur[keys[k]];
          if(p && typeof p.onClick==='function'){
            p.onClick({preventDefault:function(){},stopPropagation:function(){}});
            return 'CLICKED:'+t;
          }
        }
      }
      cur=cur.parentElement; hops++;
    }
  }
  return '';
})()"""

# 让站点 window.open 变成同标签跳转（payment8/cashier 的 URL 都一次性）
HOOK_OPEN = ("(function(){ if(window.__openHooked) return 1; "
             "window.open = function(u){ try{ if(u){ location.href = String(u);} }catch(e){} return null; }; "
             "window.__openHooked = 1; return 1; })()")


def real_click(ses: Session, selector: str, what: str) -> bool:
    """真实 CDP 鼠标点击（--selector），走真实用户手势。
    2026-12-19 实测：支付宝选项必须真实点击才会触发子流程，
    React 直调会被 onClick 开头的 `if(!t)` 短路，导致「去支付」按钮不渲染。"""
    try:
        ses.sync()
        rc, out, err = run("click", selector, "--session", ses.id,
                           "--context", ses._ctx, timeout=30)
        if rc == 0:
            log(f"真实点击「{what}」OK")
            return True
        log(f"真实点击「{what}」rc={rc} {(err or out or '')[:70]}")
    except BskError as e:
        log(f"真实点击「{what}」报 {e.code}")
    return False


def wait_and_click_topay(ses: Session, timeout_s: int = 15) -> bool:
    """等 topay_btn 渲染并真实点击。返回是否点到。
    「去支付」按钮 class 形如 `sc-x deAKZN topay_btn`，用 [class*=topay_btn] 定位。"""
    for _ in range(timeout_s):
        try:
            ses.sync()
            n = str(ses.eval_solid("document.querySelectorAll('[class*=topay_btn]').length") or "0")
            if n.strip() != "0":
                if real_click(ses, "[class*=topay_btn]", "去支付(topay_btn)"):
                    return True
        except BskError:
            pass
        time.sleep(1)
    return False


def is_risk_verify(ses: Session) -> bool:
    """检测支付宝风控扫码核身：securitycore iframe 里出现
    「扫码验证身份 / 发送验证通知」等文本，需真人手机支付宝 App 扫码。"""
    js = r'''(function(){
      var fs=[].slice.call(document.querySelectorAll('iframe'));
      for(var i=0;i<fs.length;i++){
        try{
          var d=fs[i].contentDocument; if(!d||!d.body) continue;
          var t=d.body.innerText||'';
          if(/扫码验证|发送验证通知|打开支付宝App|扫码.*身份|请于.*前完成验证/.test(t)) return 1;
        }catch(e){}
      }
      var top=document.body.innerText||'';
      if(/扫码验证身份|发送验证通知/.test(top)) return 1;
      return 0;
    })()'''
    try:
        return str(ses.eval_solid(js) or "0").strip() != "0"
    except BskError:
        return False


def is_bankcard_confirm(ses: Session) -> bool:
    """L2 是否为「银行卡快捷支付确认页」（小额免密：无密码框，选中的银行卡 + 支付金额）。
    2026-12-19 实测：部分订单 L1 提交后不再要密码，直接进此页，
    页面有 channel-input radio（已选中）+ 「支付XX元」金额区，点金额区即扣款。"""
    try:
        js = ("(function(){"
              "var hasRadio=!!document.querySelector('input.channel-input');"
              "var t=document.body.innerText||'';"
              "var hasAmt=/支付[\\d.]+元/.test(t);"
              "var hasPwd=!!document.querySelector('input[name=payPasswd_rsainput]');"
              "return (hasRadio&&hasAmt&&!hasPwd)?1:0;})()")
        return str(ses.eval_solid(js) or "0").strip() != "0"
    except BskError:
        return False


def click_bankcard_pay(ses: Session) -> bool:
    """真实点击银行卡确认页的「支付XX元」金额区（class 含 amount___）。"""
    for sel in ("[class*=amount___]", "[class*=amount]"):
        try:
            ses.sync()
            rc, out, err = run("click", sel, "--session", ses.id,
                               "--context", ses._ctx, timeout=30)
            if rc == 0:
                log(f"银行卡确认页：真实点击「支付金额」({sel}) OK")
                return True
            log(f"银行卡金额点击 {sel} rc={rc} {(err or out or '')[:60]}")
        except BskError as e:
            log(f"银行卡金额点击 {sel} 报 {e.code}")
    # 兜底：文本 React 直调
    if react_click(ses, ("支付25.00元", "确认付款", "立即支付")):
        return True
    return False


def select_alipay_and_topay(ses: Session, rounds: int = 4) -> bool:
    """真实点击支付宝→等 topay_btn→真实点击去支付，带补点重试。
    2026-12-19 实测：单次真实点 .name 有时返回 OK 但没触发子流程
    （按钮延迟渲染或点击落在非响应区），需轮换 selector 补点。"""
    for rnd in range(rounds):
        sel = ".thirdpay_item .name" if rnd % 2 == 0 else ".thirdpay_item"
        real_click(ses, sel, f"支付宝(第{rnd+1}轮)")
        for _ in range(6):
            time.sleep(1)
            try:
                ses.sync()
                n = str(ses.eval_solid(
                    "document.querySelectorAll('[class*=topay_btn]').length") or "0").strip()
                if n != "0":
                    if real_click(ses, "[class*=topay_btn]", "去支付(topay_btn)"):
                        return True
            except BskError:
                pass
        if react_click(ses, ("去支付", "确认支付", "下一步")):
            return True
    return False


def react_click(ses: Session, labels: tuple) -> str:
    """按可见文本 React 直调点击，返回命中的文案（空串=未命中）。"""
    for lb in labels:
        try:
            raw = str(ses.eval_solid(FIRE_CLICK.replace("__TXT__", lb)) or "")
        except BskError as e:
            log(f"react_click[{lb}] 报 {e.code}")
            continue
        if raw.startswith("CLICKED"):
            log(f"React 直调点「{lb}」")
            return lb
    return ""


def page_text(ses: Session) -> str:
    """优先用 JS innerText（比 a11y 快且完整），失败回落 ses.text。"""
    try:
        ses.sync()
    except BskError:
        pass
    try:
        t = str(ses.eval_solid("document.body.innerText.slice(0,4000)") or "")
        if t.strip():
            return t
    except BskError:
        pass
    try:
        return ses.text or ""
    except BskError:
        return ""


def find_box(ses: Session, needle: str) -> str | None:
    """a11y 里按名字片段找输入框 ref。"""
    try:
        for it in ses.observe():
            if it.role == "textbox" and it.ref and needle in (it.name or ""):
                return it.ref
    except BskError as e:
        log(f"observe 失败：{e.code}")
    return None


def fill_ref(ses: Session, ref: str, value: str, what: str,
             verify: bool = False) -> bool:
    """CDP fill --ref（新版收银台唯一接受的写入方式）。
    verify=True 时回读校验（aliedit 未就绪时 fill 会假成功，2026-11-22 实测），
    失败则刷新 ref 重试，最多 3 次。"""
    for attempt in range(3):
        try:
            ses.sync()
        except BskError:
            pass
        try:
            rc, out, err = run("fill", "--session", ses.id, "--context", ses._ctx,
                               "--ref", ref, "--value", value, "--json", timeout=45)
        except BskError as e:
            log(f"{what} fill 报 {e.code}")
            rc, err = 1, str(e.code)
        if rc == 0:
            if not verify:
                log(f"{what} fill OK")
                return True
            time.sleep(1.0)
            try:
                st, val = pay2._read_pwd(ses)
            except BskError as e:
                st, val = "err", ""
                log(f"{what} 回读报 {e.code}")
            if st == "filled" and len(val) >= 3:
                log(f"{what} fill OK（回读 filled）")
                return True
            log(f"{what} 第{attempt + 1}次 fill 假成功（回读 {st}/{len(val)}），重试")
            newref = find_box(ses, "rsainput")
            if newref:
                ref = newref
            time.sleep(2.5)
        else:
            log(f"{what} fill rc={rc} {(err or out or '')[:80]}")
            time.sleep(2)
    return False


def submit_layer(ses: Session, tag: str) -> str:
    """提交当前层：a11y 点按钮 → CDP Enter → 读页面状态。
    状态已推进（L1→layer2、L2→paid/sms等）时立即返回，不再补 Enter——
    2026-11-25 实测：推进后补 Enter 会抛 stale_context 并把状态覆盖成 unknown。"""
    want = "layer1" if tag == "L1" else "layer2"
    last = "unknown"
    if pay2.click_submit(ses):
        st = pay2.wait_layer_result(ses, 28)
        log(f"{tag} 点按钮后：{st}")
        last = st
        if st != want and st != "unknown":
            return st
    try:
        ses.sync()
        ses.press("Enter")
        st = pay2.wait_layer_result(ses, 22)
        log(f"{tag} Enter 后：{st}")
        return st
    except BskError as e:
        log(f"{tag} Enter 报 {e.code}（沿用上次状态 {last}）")
        return last


def pay_order(ses: Session, orderid: str, acc: str, pwd: str) -> str:
    """从订单页跑到收银台完成支付。返回状态串：
    paid / already / sms / badpwd / expired / layer1 / layer2 / unknown
    """
    ses.new_tab(ORDER_DETAIL.format(orderid=orderid))
    time.sleep(4)
    txt = page_text(ses)
    if "待开售" in txt or "抢票中" in txt or "已支付" in txt:
        log("订单已支付，无需再付")
        return "already"
    if "待支付" not in txt and "立即支付" not in txt and "继续支付" not in txt:
        log("订单页没有支付入口，可能已取消或已过期")
        return "unknown"

    try:
        ses.eval_solid(HOOK_OPEN)
        log("已覆写 window.open（支付页留在本标签）")
    except BskError as e:
        log(f"覆写 window.open 失败：{e.code}")

    if not (react_click(ses, ("立即支付", "继续支付", "去支付"))
            or pay2.click_text_js(ses, ("立即支付", "继续支付", "去支付"))):
        log("点不到支付按钮")
        return "unknown"

    pay_url = pay2.wait_pay_page(ses, "payment", 30)
    if not pay_url:
        log("没等到携程支付页")
        return "unknown"
    log(f"支付页：{pay_url[:70]}")
    time.sleep(2)
    # 0.6.0 下 tab create 后活动标签可能仍是 about:blank，须显式激活支付页
    # 否则后续点「支付宝」「去支付」全落在错误标签上（2026-12-18 实测连卡 4 次）
    try:
        f = pay2.focus_own_tab(ses, "payment", 15)
        log(f"支付页焦点：{f}")
    except Exception:
        pass

    if "支付宝" not in page_text(ses):
        try:
            ses.wait_text("支付宝", timeout=15)
        except BskError:
            log("支付方式列表未渲染出「支付宝」")
    # 2026-12-19 根因修复：支付宝选项必须真实 CDP 点击才会触发子流程，
    # React 直调会被 onClick 开头的 `if(!t)` 短路，「去支付」永不渲染。
    before = {str(t.get("url") or "") for t in ses.tabs()}
    if not select_alipay_and_topay(ses, rounds=4):
        log("点不到「去支付」")
        return "unknown"

    cashier = (pay2.wait_new_tab(ses, before, "auth.htm", 30)
               or pay2.wait_new_tab(ses, before, "alipay.com", 10))
    if not cashier:
        log("没等到支付宝收银台")
        return "unknown"
    log(f"收银台：{cashier[:80]}")
    ses.new_tab(cashier)
    time.sleep(6)
    token = re.search(r"payOrderId=([\w.]+)", cashier)
    if token:
        log(f"收银台焦点：{pay2.focus_own_tab(ses, token.group(1), 15)}")
    ses.take_control()

    state = pay2.page_state(ses)
    log(f"收银台初始层：{state}")
    if state == "expired":
        return "expired"

    # ---- 第一层：登录账户付款 ----
    aref = find_box(ses, "手机号码")
    if aref:
        fill_ref(ses, aref, acc, "账户名")
    else:
        log("未找到账户名框（可能直接进密码层）")
    pref = find_box(ses, "rsainput")
    if pref:
        fill_ref(ses, pref, pwd, "L1 密码", verify=True)
    else:
        log("L1 未找到密码框")
    state = submit_layer(ses, "L1")
    if state == "badpwd":
        return "badpwd"
    if state == "expired":
        return "expired"

    # ---- 第二层：银行卡快捷支付 ----
    for _ in range(3):
        if state != "layer2":
            break
        if "校验码" in page_text(ses):
            break
        time.sleep(2.5)
        # 2026-12-19：L2 可能是「银行卡确认页」——密码框在 securitycore
        # 安全核身 iframe 内（a11y 里是 'Pay password rsainput'），
        # find_box("rsainput") 能搜到它；fill 密码 + 点确定后可能触发风控扫码核身。
        pref = find_box(ses, "rsainput")
        if not pref:
            log("L2 未找到密码框")
            time.sleep(2)
            continue
        fill_ref(ses, pref, pwd, "L2 密码", verify=True)
        state = submit_layer(ses, "L2")
        if state == "badpwd":
            return "badpwd"

    # 2026-12-19 新增：支付宝风控扫码核身（在 securitycore iframe 里），
    # 文本如「二维码发送验证通知 / 打开支付宝App扫码验证身份 / 请于X时前完成验证」。
    # 这是平台侧身份验证，自动化无法绕过，必须真人手机扫码。
    if is_risk_verify(ses):
        log("支付宝风控扫码核身：需真人用手机支付宝 App 扫码验证")
        return "sms"

    # ---- 短信校验层（只能人工） ----
    txt = page_text(ses)
    if "校验码" in txt or "短信" in txt:
        log("需要手机短信校验码：请在手机上确认支付（支付宝 App 内确认即可）")
        return "sms"

    if state in ("paid", "unknown"):
        if pay2.confirm_paid(ses, orderid):
            return "paid"
    return state if state in ("layer1", "layer2") else "unknown"


def main() -> int:
    ap = argparse.ArgumentParser(description="携程订单支付（支付宝两层收银台）")
    ap.add_argument("--orderid", required=True)
    ap.add_argument("--config", default=CONFIG_DEFAULT)
    ap.add_argument("--keep-session", action="store_true")
    args = ap.parse_args()

    cfg = load_cfg(args.config)
    acc = cfg.get("alipay_account") or ""
    pwd = cfg.get("alipay_pay_pwd") or cfg.get("alipay_password") or ""
    if not (acc and re.fullmatch(r"\d{6}", pwd or "")):
        log("config 缺少 alipay_account / 6 位支付密码")
        return 2

    preflight()
    try:
        pay2.close_stale_pay_windows()
    except Exception:
        pass

    ses = Session()
    log(f"session={ses.id}")
    try:
        state = pay_order(ses, args.orderid, acc, pwd)
        log(f"支付结果：{state}")
        code = {"paid": 0, "already": 0, "sms": 2, "badpwd": 2,
                "expired": 5}.get(state, 8)
        if state in ("paid", "already"):
            ok = pay2.confirm_paid(ses, args.orderid)
            log("订单核验：" + ("已支付/待开售" if ok else "未确认，请到订单页核对"))
            code = 0 if ok else 8
        return code
    except BskError as e:
        log(f"FAILED {e.code}: {e.detail}")
        return 4
    finally:
        if not args.keep_session:
            ses.stop()
            log("session 已关闭")


if __name__ == "__main__":
    sys.exit(main())
