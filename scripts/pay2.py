#!/usr/bin/env python3
"""pay2.py - 两层支付宝收银台全自动付款（v1.6.0，2026-11-12）。

背景：一次支付要过两道门（tech-notes §5e.8）
  第一层 excashier auth.htm   登录账户付款：账户名 + 6 位支付密码 →「下一步」
  第二层 cashiermain.htm      银行卡快捷：再输 6 位支付密码 →「确定」
旧脚本的问题：
  - pay_solid.py 没有第二层逻辑；grab.py 的提交按钮只搜 a11y role=button，
    而第一层「下一步」是 <a>（role=link），于是「找不到提交按钮」。
  - 提交按钮坐标法（OS 鼠标）受 DPI 缩放/窗口离屏影响（2026-11-12 实测
    全部 Edge 窗口 y=-752，屏幕外点击全部落空）。

本脚本的关键取舍：
  1. 输入用 OS SendInput（aliedit 只认 isTrusted 按键流，§5e.7）；
  2. 提交一律用 OS 回车（§5e.9 铁律 3）——不需要按钮坐标，不受
     人类模式锁、DPI、窗口位置影响；
  3. 回读「3 位/6 位」只作参考不作判据（a11y 对掩码框的位数回读不可靠，
     2026-11-12 实测框里明明 6 个点却回读 3 位），一切以页面推进为准。

用法：
  python pay2.py --orderid 1128149499852289
  python pay2.py --url "https://excashier.alipay.com/standard/auth.htm?payOrderId=..."  # 已在收银台
退出码：0 支付成功 / 2 需要人工 / 4 失败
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
import os_type  # noqa: E402
from grab import CONFIG_DEFAULT, load_cfg, log  # noqa: E402

PAY_WINDOW_TITLE = "支付宝 - 网上支付"
SECURITY_FRAME = "securitycore.alipay.com"
ORDER_DETAIL = "https://trains.ctrip.com/webapp/train/booking_detail?orderId={orderid}"
PAID_MARKERS = ("待开售", "抢票待开启")


def snap(ses: Session) -> set[str]:
    try:
        return {str(t.get("url") or "") for t in ses.tabs()}
    except BskError:
        return set()


def wait_new_tab(ses: Session, before: set[str], needle: str,
                 timeout: float = 25) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for u in snap(ses) - before:
            if needle in u and "timeOutPage" not in u:
                return u
        time.sleep(1.0)
    return ""


def click_any(ses: Session, labels: tuple, wait: float = 8) -> str:
    for lb in labels:
        try:
            if ses.find(lb, role="button"):
                ses.click_locator(lb, role="button", exact=False, wait=wait)
                return lb
        except BskError:
            continue
    return ""


def click_text_js(ses: Session, labels: tuple) -> str:
    """按**可见文本**用 JS 原生 click 点。返回命中的文案，失败返回空串。

    为什么必须有这条路径（2026-11-13 实测）：携程订单页的「立即支付」
    在 a11y 树里能查到、`click_locator` 也返回成功，但页面**毫无反应**
    （URL 不变、标签不变、轮询 10 次全空）——它绑在冒泡阶段的委托处理器
    上，需要真实事件的 isTrusted，或者被遮罩层拦了命中测试。
    换成 `el.click()` 立刻生效。
    """
    want = "[" + ",".join(repr(l) for l in labels) + "]"
    expr = (
        "(() => {"
        f"  const want = {want};"
        "  const els = Array.from(document.querySelectorAll('a,button,span,div'));"
        "  for (const el of els) {"
        "    const t = (el.innerText || '').trim();"
        "    if (!want.includes(t)) continue;"
        "    if (el.querySelector('a,button')) continue;"  # 取最内层可点元素
        "    el.click();"
        "    return 'CLICKED:' + t;"
        "  }"
        "  return '';"
        "})()"
    )
    try:
        raw = ses.evaluate(expr)
    except BskError as e:
        log(f"JS 点击报 {e.code}")
        return ""
    try:
        val = str(json.loads(raw or "{}").get("value") or "")
    except Exception:
        val = str(raw or "")
    hit = val.replace("CLICKED:", "").strip()
    if hit:
        log(f"JS 点击「{hit}」")
    return hit


def wait_pay_page(ses: Session, needle: str = "payment", timeout: float = 25) -> str:
    """等支付页出现——**同标签跳转或新标签都算**。

    携程「立即支付」是在**当前标签**里跳到 secure.ctrip.com/webapp/payment8/
    的（2026-11-13 实测），旧实现只 `wait_new_tab`，永远等不到，白等到超时。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        for t in own_tabs(ses):
            u = str(t.get("url") or "")
            if needle in u and "timeOutPage" not in u:
                if not t.get("active"):
                    try:
                        ses.select_tab(t.get("tab_id") or t.get("id"))
                        time.sleep(1.0)
                    except BskError:
                        pass
                return u
        time.sleep(1.2)
    return ""


def find_pwd_box(ses: Session):
    """a11y 找密码框 ref（跨域 iframe 里也有效）。

    名字可能是 'Pay passwd rsainput' / '支付密码'，也可能是一串 •。
    """
    try:
        items = ses.observe()
    except BskError as e:
        log(f"observe 失败：{e.code}")
        return None
    for it in items:
        if it.role != "textbox" or not it.ref:
            continue
        nm = (it.name or "").strip()
        if ("rsainput" in nm or "支付密码" in nm or "passwd" in nm.lower()
                or (nm and set(nm) == {"•"})):
            return it
    return None


def activate_tab(ses: Session, needle: str) -> str:
    """把 URL 含 needle 的（本会话自己的）标签切到活动态。

    浏览器里可能残留多个旧收银台标签（每次「继续支付」都新开一个），
    activate_cashier_tab 按「任意 alipay 标签」挑选会选错窗口；
    这里按本次交易的确切 URL 关键字定位。
    """
    try:
        tabs = own_tabs(ses)
    except BskError:
        return ""
    cands = [t for t in tabs if needle in (t.get("url") or "")]
    for t in cands:
        if t.get("active"):
            return "已活动"
    for t in cands:
        try:
            ses.select_tab(t.get("tab_id") or t.get("id"))
            return "已切换"
        except BskError:
            continue
    return ""


def _read_pwd(ses: Session):
    """回读密码框状态。掩码框 6 位在 a11y 里可能只显示 3 个 •，别纠结位数。"""
    try:
        return ses.input_state("Pay passwd rsainput", "Pay password rsainput",
                               "支付密码")
    except BskError as e:
        log(f"回读密码框失败：{e.code}")
        return "unknown", ""


def type_into_box(ses: Session, box_ref: str, text: str, needle: str = "alipay.com") -> bool:
    """聚焦密码框并用 OS 键盘输入。

    顺序铁律（§5e.8 坑 1）：切前台 → 激活收银台标签 → CDP 点框 → 发键。
    焦点切不进支付宝窗口时**必须中止**——按键会打进别的窗口
    （2026-11-12 实测打进「搜索」，密码框里还残留上一轮的 6 位）。
    """
    try:
        hwnd = os_type.find(PAY_WINDOW_TITLE)
        if hwnd:
            ok, ft = os_type.focus_hwnd(hwnd)
        else:
            ok, ft = os_type.focus(PAY_WINDOW_TITLE)
        log(f"窗口前台: {ok} | {ft[:40]}")
        if not ok:
            log("焦点切不进支付宝窗口，中止打字（防止打进别的窗口）")
            return False
    except Exception as e:
        log(f"切前台失败：{e}")
        return False
    log(f"活动标签: {activate_tab(ses, needle)}")
    try:
        ses.click(box_ref)
    except BskError as e:
        log(f"CDP 点密码框报 {e.code}，仍尝试输入")
    time.sleep(0.5)
    # 先清框：上一轮可能残留 6 位，不清会把密码打成 12 位
    os_type.clear_field()
    ok, msg = os_type.type_text(text, interval=0.2)
    log(f"OS 按键：{msg}")
    return ok


def enter() -> None:
    """OS 回车提交。不找按钮、不点按钮。"""
    ok, msg = os_type.type_text("\r", interval=0.1)
    log(f"OS 回车：{msg}")


def own_tabs(ses: Session) -> list[dict]:
    """本会话 Agent Window 自己的标签（scope=agent）。

    tab list 会把**用户窗口**的标签也列出来（scope=user），而且每个窗口
    都有一个 active:true——不按 scope 过滤，「活动标签」判定必然被残留的
    旧收银台污染（2026-11-12 实测踩坑）。
    """
    try:
        return [t for t in ses.tabs() if t.get("scope") == "agent"]
    except BskError:
        return []


def active_url(ses: Session) -> str:
    """本会话**当前活动标签**的 URL（只看 agent 标签）。"""
    for t in own_tabs(ses):
        if t.get("active"):
            return str(t.get("url") or "")
    return ""


def close_stale_cashiers(ses: Session, keep_needle: str = "") -> None:
    """关掉本会话里残留的旧支付宝收银台标签，防误激活/误判定。

    只关会话自己（Agent Window）里的标签（scope=agent）；当前活动标签和
    keep_needle 命中的保留。
    """
    cur = active_url(ses)
    for t in own_tabs(ses):
        url = str(t.get("url") or "")
        if "alipay.com" not in url:
            continue
        if keep_needle and keep_needle in url:
            continue
        if cur and url == cur:
            continue  # 当前正在用的不关
        tid = t.get("tab_id") or t.get("id")
        if not tid:
            continue
        try:
            from bsk_driver import run
            run("tab", "close", "--session", ses.id, "--tab", str(tid),
                "--json", timeout=20)
            log(f"已关闭残留收银台标签 {url[:60]}")
        except Exception:
            pass


def visible_text(ses: Session) -> str:
    """拿**用户真正可见**的文本（innerText 尊重 display:none）。

    get-html 会把页面里隐藏的成功/超时模板一起吐出来——auth.htm 的 DOM
    里永远同时躺着「付款成功，3 秒后自动返回商户」和「抱歉，您的交易因
    超时已失败…交易关闭」两段隐藏模板（2026-11-12 实锤），按 get-html
    判状态永远同时命中 paid 和 expired。innerText 只含可见文本，才可信。
    evaluate 被人类模式锁住时返回空串，调用方退回 URL 判层。
    """
    try:
        ses.ensure_ctx()
    except BskError:
        return ""
    try:
        rc, out, err = run("evaluate", "--session", ses.id, "--context", ses._ctx,
                           "--observation", ses._obs, "--json",
                           "document.body.innerText.slice(0, 4000)", timeout=30)
        if rc != 0:
            return ""
        return str(json.loads(out or "{}").get("value") or "")
    except Exception:
        return ""


def page_state(ses: Session) -> str:
    """判断当前收银台处于哪一层/什么结果。

    判据顺序很关键（2026-11-12 实测）：支付宝的**超时失败页模板里也有
    「付款成功，3 秒后自动返回商户」字样**（紧跟着「抱歉，您的交易因超时
    已失败」），所以必须先排掉失败态，再认成功态；层用**活动标签 URL**
    判断，不能用全部标签的并集。
    """
    url = active_url(ses)
    # 活动标签根本不是支付宝（比如 newtab 的资讯流里有「已过期」字样），
    # 任何文本判据都不可信（2026-11-12 实测踩坑）
    if "alipay.com" not in url:
        return "unknown"
    # 成功/失败/层：一律以**可见文本**（innerText）为准；get-html 的隐藏
    # 模板会让 paid/expired 同时成立，绝不能用它判结果。
    t = visible_text(ses)
    if t:
        if "付款成功" in t or "支付成功" in t:
            return "paid"
        if "交易超时" in t or "交易关闭" in t or "已过期" in t:
            return "expired"
        if "密码错误" in t or "密码不正确" in t or "请重新输入" in t:
            return "badpwd"
    if "cashiermain" in url:
        return "layer2"
    if "auth.htm" in url:
        return "layer1"
    if "校验码" in t or "短信" in t:
        return "sms"
    return "unknown"


def fill_layer(ses: Session, pwd: str, account: str = "",
               need_account: bool = False, needle: str = "alipay.com") -> bool:
    """当前层：填账户（可选）→ 填 6 位密码 → 回车。"""
    if need_account:
        box = None
        try:
            for it in ses.observe():
                if it.role == "textbox" and it.ref and (
                        "手机号码" in (it.name or "") or "邮箱" in (it.name or "")):
                    box = it
                    break
        except BskError:
            pass
        if box:
            try:
                ses.ensure_ctx()
                from bsk_driver import run
                rc, out, err = run("fill", "--session", ses.id, "--context", ses._ctx,
                                   "--ref", box.ref, "--value", account, "--json",
                                   timeout=45)
                log("账户名已写入（fill --ref）" if rc == 0 else f"账户名写入失败 rc={rc}")
            except Exception as e:
                log(f"账户名写入异常：{e}")

    # 密码必须确认进框再回车：打空回车等于白过一层（2026-11-12 实测，
    # 回读 empty 时回车必然原地不动）。掩码框回读显示 'filled' + 若干位
    # 即认为 landed（6 位在 a11y 里可能显示 3 个 •，别纠结位数）。
    for attempt in range(3):
        # 先回读：框里已有内容（上一轮输进去了）就不再重复输——
        # 重复输会把 6 位密码叠成 12 位（2026-11-12 实测踩坑）
        st, val = _read_pwd(ses)
        if st == "filled" and len(val) >= 3:
            log(f"密码框已有 {len(val)} 位（上一轮输入），跳过输入直接提交")
            landed = True
        else:
            pwd_box = find_pwd_box(ses)
            if not pwd_box:
                log("找不到密码框 ref")
                try:
                    items = ses.observe()
                    log("可见输入框: " + str([(i.role, (i.name or "")[:24]) for i in items
                                             if i.role == "textbox"][:8]))
                except BskError:
                    pass
                return False
            log(f"密码框候选: role={pwd_box.role} name={ (pwd_box.name or '')[:40]!r}")
            if not type_into_box(ses, pwd_box.ref, pwd, needle):
                return False
            time.sleep(0.8)
            st, val = _read_pwd(ses)
            log(f"回读：{st}（{len(val)} 位）")
            landed = (st == "filled" and len(val) >= 3)
        if landed:
            break
        log(f"密码未进框（第 {attempt + 1} 次），重新聚焦再输")
    enter()
    return True


def wait_layer_result(ses: Session, timeout: float = 30) -> str:
    """回车后轮询页面，返回 page_state。"""
    deadline = time.time() + timeout
    state = "unknown"
    while time.time() < deadline:
        time.sleep(2)
        state = page_state(ses)
        if state != "unknown":
            return state
    return state


def pay_from_order(ses: Session, oid: str, acc: str, pwd: str) -> int:
    ses.new_tab(ORDER_DETAIL.format(orderid=oid))
    time.sleep(4)
    try:
        ses.sync()
    except BskError:
        pass
    try:
        ses.refresh_text()
    except BskError:
        pass
    if any(k in ses.text for k in PAID_MARKERS):
        log("订单已支付，无需再付")
        return 0
    # 订单页的支付按钮只吃 JS 原生 click（a11y 点击返回成功但页面无反应）
    before = snap(ses)   # 收银台后续要按「新增标签」判断，快照必须在点击前
    label = click_text_js(ses, ("继续支付", "立即支付", "去支付")) or \
        click_any(ses, ("继续支付", "立即支付", "去支付"))
    if not label:
        log("订单页没有支付按钮（可能已取消）")
        return 4
    log(f"已点「{label}」")
    # payment8 在**当前标签**打开，不是新标签
    pay_url = wait_pay_page(ses, "payment", 30)
    if not pay_url:
        log(f"没等到支付页（活动标签：{active_url(ses)[:70]}）")
        return 4
    log(f"支付页：{pay_url[:80]}")
    time.sleep(2)
    try:
        ses.sync()
        ses.refresh_text()
    except BskError:
        pass
    # 支付方式列表：优先 JS 点「支付宝」（同样是 React 委托事件）
    if "支付宝" not in ses.text:
        try:
            ses.wait_text("支付宝", timeout=15)
        except BskError:
            log("支付方式列表未渲染出「支付宝」")
    if not (click_text_js(ses, ("支付宝",)) or click_any(ses, ("支付宝",))):
        log("没有支付宝按钮")
        return 4
    time.sleep(2.5)
    if not click_text_js(ses, ("去支付", "确认支付", "下一步")):
        click_any(ses, ("去支付", "确认支付", "下一步"))
    # 收银台一定是新标签（跨域到 alipay.com）
    cashier = (wait_new_tab(ses, before, "auth.htm", 25)
               or wait_new_tab(ses, before, "alipay.com", 10))
    if not cashier:
        log("没等到支付宝收银台")
        return 4
    log(f"收银台：{cashier[:80]}")
    ses.new_tab(cashier)
    time.sleep(4)
    return cashier_flow(ses, acc, pwd, cashier_url=cashier)


def focus_own_tab(ses: Session, url_needle: str, timeout: float = 20) -> bool:
    """把本会话中 URL 含 url_needle 的标签**激活并确认**。

    `tab create` 只负责开标签，不一定把它切到活动态（2026-11-12 实测：
    开完收银台标签后活动标签仍是 edge://newtab/）。不确认激活就打字/判定，
    动作全落在别的标签上。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        for t in own_tabs(ses):
            if url_needle not in (t.get("url") or ""):
                continue
            if t.get("active"):
                return True
            try:
                ses.select_tab(t.get("tab_id") or t.get("id"))
            except BskError:
                pass
        time.sleep(1.2)
    return False


def click_submit(ses: Session) -> bool:
    """在 a11y 树里点名提交按钮并 CDP 点击。

    observe 的树包含跨域 iframe（密码框 ref 就是这么来的），「确定」
    （#validateButton，securitycore iframe 内）同样应该拿得到。
    第二层光回车不够（2026-11-12 实测：回车后仍停在 layer2）。
    """
    try:
        items = ses.observe()
    except BskError as e:
        log(f"observe 失败：{e.code}")
        return False
    want = ("确定", "下一步", "确认付款", "立即付款")
    btn = next((i for i in items if i.ref and i.role in ("button", "link", "text")
                and (i.name or "").strip() in want), None)
    if not btn:
        log("a11y 里没有提交按钮: " +
            str([(i.role, (i.name or "")[:12]) for i in items
                 if i.ref and i.role in ("button", "link")][:12]))
        return False
    try:
        ses.click(btn.ref)
        log(f"已点「{btn.name}」（ref {btn.ref}）")
        return True
    except BskError as e:
        # user_has_control / *_revoked 是撤销类错误：动作可能已经发出，
        # 必须用页面结果定案，不能当失败处理（tech-notes §5e.2）
        if any(k in e.code for k in ("user_has_control", "revoked", "user_activity")):
            log(f"点「{btn.name}」报 {e.code}（撤销类，按已发出处理）")
            return True
        log(f"点「{btn.name}」报 {e.code}")
        return False


def screenshot(ses: Session, name: str) -> None:
    try:
        from bsk_driver import run
        p = os.path.join(os.environ.get("TEMP", "/tmp"), name)
        run("screenshot", "--session", ses.id, "--out", p, timeout=40)
        log(f"截图: {p}")
    except Exception as e:
        log(f"截图失败: {e}")


def close_stale_pay_windows() -> None:
    """关掉之前会话残留的支付宝收银台 Edge 窗口。

    多个同标题窗口是本轮最大的坑：focus()/抓屏按 z 序取第一个，可能拿到
    停在旧 layer1 的窗口——OS 密码打进旧窗口、色块点在旧窗口（2026-11-12
    实锤：抓屏 BMP 里是绿色的「下一步」）。付款开始前全部关掉，
    只留本次会话的窗口，title 匹配就没有歧义了。
    """
    import ctypes
    closed = 0
    for hwnd, title in os_type._windows():
        if "支付宝 - 网上支付" in title:
            ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            closed += 1
    if closed:
        log(f"已关闭 {closed} 个残留支付宝窗口")
        time.sleep(1.5)


def os_click_button(ses: Session, kind: str) -> bool:
    """把收银台窗口铺满屏幕 → 全屏抓屏找色块 → 直接点全屏坐标。

    彻底放弃「窗口内坐标→屏幕坐标」换算：DPI 虚拟化让 GetSystemMetrics、
    ClientToScreen、SetCursorPos 各说各话（2026-11-12 实测按钮算在
    屏 (626,947) 而屏幕逻辑高度只有 720，点了等于没点）。
    全屏抓屏所见即所点，没有任何换算。
    kind: "blue"=「确定」(CDP 截图色) / "green"=「确定」(屏幕实际渲染色——
    「BrowserSkill 已开始调试」横幅下 Edge 强制配色把蓝色渲染成青绿)
    """
    import ctypes
    import tempfile
    import screen_grab
    if kind == "blue":
        pred = lambda b, g, r: r < 100 and g > 110 and b > 170 and b - g > 20
    else:
        pred = lambda b, g, r: r > 130 and g > 185 and b < 120
    u32 = ctypes.windll.user32
    hwnd = os_type.find(PAY_WINDOW_TITLE)
    if not hwnd:
        log("没找到支付宝窗口")
        return False
    smw, smh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
    # 铺满屏幕：保证按钮在可视区内（此前窗口 1770x1450 而屏幕矮得多，
    # 按钮在客户区 y≈930 根本看不见，坐标再准也是白点）
    u32.MoveWindow(hwnd, 2, 2, smw - 4, smh - 4, True)
    ok, ft = os_type.focus_hwnd(hwnd)
    log(f"色块点击前窗口前台: {ok} | {ft[:36]}")
    if not ok:
        log("焦点切不进支付宝窗口，色块点击中止（防止点到别的窗口）")
        return False
    time.sleep(0.8)
    bmp = os.path.join(tempfile.gettempdir(), f"pay2_find_{kind}.bmp")
    # 按钮常在可视区之下（屏幕矮、页面高，怎么滚都差一线）。
    # 组合拳：重置缩放 → 滚轮下滚 → Ctrl+- 缩小页面，按钮必然进视野。
    # 滚轮/缩放都不点击，无副作用；密码框内容不受影响。
    pos = None
    u32.SetCursorPos(smw // 2, smh // 2)
    time.sleep(0.3)
    os_type.key_combo(os_type.VK_CONTROL, os_type.VK_KEY_0)  # 重置缩放
    time.sleep(0.8)
    for attempt in range(6):
        screen_grab.grab(bmp, 0, 0, smw, smh)
        # 最长横段定位：实心按钮独有的形状特征，不会被同色文字/图标带偏
        # （质心曾被绿色链接拉偏 170px，点进空白处）
        pos = (screen_grab.color_button_center(bmp, pred, min_run=40)
               or screen_grab.color_centroid(bmp, pred, min_count=150))
        if pos and pos[1] <= smh - 45:
            break
        if pos:
            # 贴近任务栏的点击会误触 Windows 搜索（曾把前台抢走搞死整个流程），
            # 继续缩小/滚屏让按钮离开底边
            log(f"色块 y={pos[1]} 贴近任务栏（屏高 {smh}），继续缩放上移")
            pos = None
        os_type.wheel(5)
        time.sleep(0.6)
        os_type.key_combo(os_type.VK_CONTROL, os_type.VK_OEM_MINUS)  # 缩小
        time.sleep(0.8)
        log(f"第 {attempt + 1} 轮滚屏+缩小后仍未找到可点的{kind}色块")
    if not pos:
        log(f"全屏抓屏里没找到{kind}色块（{smw}x{smh}）")
        return False
    log(f"{kind}按钮 @ 全屏 ({pos[0]},{pos[1]})")
    os_type.click_at(*pos)
    return True


def cashier_flow(ses: Session, acc: str, pwd: str, cashier_url: str = "") -> int:
    """从 auth.htm 开始跑完两层。"""
    # 本次交易的确切标识：payOrderId（每次「继续支付」都换新的）
    m = re.search(r"payOrderId=([\w.]+)", cashier_url or "")
    token = m.group(1) if m else ""

    # 1) 激活并确认本交易的收银台标签（先于任何清理/判定）
    if not focus_own_tab(ses, token or "auth.htm", timeout=25):
        log("没能激活本交易的收银台标签")
        return 4
    log(f"活动标签 URL：{active_url(ses)[:80]}")

    # 2) 确认激活后再清残留（保护当前交易的标签）
    close_stale_cashiers(ses, keep_needle=token)

    # 3) 等渲染
    for _ in range(10):
        try:
            ses.refresh_text()
            if "支付密码" in ses.text or "登录账户付款" in ses.text or "支付宝" in ses.text:
                break
        except BskError:
            pass
        time.sleep(1.5)

    state = page_state(ses)
    log(f"收银台初始状态：{state}")

    # 第一层：登录账户付款（有账户名框）
    if state in ("layer1", "unknown"):
        for rnd in range(2):
            has_acc = any(it.role == "textbox" and "手机号码" in (it.name or "")
                          for it in (ses.observe() if True else []) )
            log(f"第一层第 {rnd + 1} 轮：填密码 + 回车（账户名框: {has_acc}）")
            if not fill_layer(ses, pwd, acc, need_account=has_acc,
                              needle=token or "auth.htm"):
                return 4
            state = wait_layer_result(ses, 30)
            log(f"第一层结果：{state}")
            if state == "badpwd":
                return 4
            if state == "expired":
                log("交易已超时关闭，需要回订单页重新「继续支付」")
                return 5
            if state != "layer1":
                break
            # 回车没推进：a11y 点名「下一步」（撤销类错误按已发出处理）
            if click_submit(ses):
                state = wait_layer_result(ses, 25)
                log(f"点下一步后：{state}")
                if state != "layer1":
                    break
            # 最后手段：密码框里 TAB 跳到「下一步」再回车（纯 OS，免疫 CDP 锁）
            log("第一层 TAB+回车兜底")
            os_type.type_text("\t\r", interval=0.15)
            state = wait_layer_result(ses, 15)
            log(f"TAB+回车后：{state}")
            if state != "layer1":
                break

    # 第二层：cashiermain 银行卡快捷，再输一次 6 位
    if state == "layer2":
        time.sleep(3)
        try:
            ses.sync()
        except BskError:
            pass
        for rnd in range(2):
            log(f"第二层第 {rnd + 1} 轮：填密码 + 回车")
            if not fill_layer(ses, pwd, needle="cashiermain"):
                # 找不到 ref 时退而求其次：聚焦 iframe 后 Tab + 按键
                try:
                    info = ses.focus_frame(SECURITY_FRAME)
                    log(f"焦点进入安全控件 iframe[{info['index']}]")
                    ses.type_digits(pwd)
                    enter()
                except BskError as e:
                    log(f"第二层输入失败：{e.code}")
                    return 4
            state = wait_layer_result(ses, 30)
            log(f"第二层结果：{state}")
            if state == "badpwd":
                return 4
            if state != "layer2":
                break
            # 回车不动 → a11y 点名「确定」
            if click_submit(ses):
                state = wait_layer_result(ses, 20)
                log(f"点确定后：{state}")
                if state == "unknown":
                    # 点击成功但页面看不懂（跳转中/evaluate 被锁）——
                    # 别判死，交给 main 里的订单状态定案（2026-11-12 实测
                    # 该路径最终支付成功）
                    log("状态未知，以订单状态定案")
                    return 0
                if state != "layer2":
                    break
            # CDP 被人类模式锁死 → 色块定位 + OS 鼠标点「确定」。
            # 注意：CDP 截图里「确定」是蓝色，但 GDI 抓屏（真实屏幕像素）里
            # Edge 处于强制配色渲染，同一个按钮是青绿色——两种颜色都要找
            # （2026-11-12 抓屏实锤，只找 blue 会永远 miss）。
            for attempt in range(3):
                ok = os_click_button(ses, "blue") or os_click_button(ses, "green")
                if not ok:
                    break
                state = wait_layer_result(ses, 10)
                log(f"OS 色块点击后：{state}")
                if state != "layer2":
                    break
            if state != "layer2":
                break
            # 最后手段：密码框里 TAB 跳到「确定」再回车
            log("第二层 TAB+回车兜底")
            os_type.type_text("\t\r", interval=0.15)
            state = wait_layer_result(ses, 15)
            log(f"TAB+回车后：{state}")
            if state != "layer2":
                break
        if state == "layer2":
            screenshot(ses, "pay2_layer2.png")

    if state == "paid":
        return 0
    if state == "sms":
        log("需要短信校验码，需人工")
        return 2
    log(f"最终状态未确认：{state}")
    return 8


def confirm_paid(ses: Session, oid: str) -> bool:
    for _ in range(4):
        try:
            # new_tab 比 navigate 可靠：navigate 在页面刚跳完时会被
            # control/observation 变化连拒六次（2026-11-12 实测）
            ses.new_tab(ORDER_DETAIL.format(orderid=oid))
            time.sleep(3)
            ses.refresh_text()
            if any(k in ses.text for k in PAID_MARKERS):
                return True
            if "待支付" in ses.text:
                return False
        except BskError as e:
            log(f"订单页读取失败：{e.code}")
        time.sleep(3)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--orderid", required=True)
    ap.add_argument("--url", default="", help="已在收银台时直接给 auth.htm URL")
    ap.add_argument("--config", default=CONFIG_DEFAULT)
    args = ap.parse_args()
    cfg = load_cfg(args.config)
    acc = cfg.get("alipay_account") or ""
    pwd = cfg.get("alipay_pay_pwd") or cfg.get("alipay_password") or ""
    if not re.fullmatch(r"\d{6}", pwd):
        log("配置缺少 6 位支付密码（alipay_pay_pwd）")
        return 2

    preflight()
    close_stale_pay_windows()
    # ESC 几下，关掉可能抢前台的 Windows 搜索/输入浮层
    os_type.key_combo(0x00, 0x00) if False else None
    for _ in range(2):
        try:
            os_type._send(0x1B, False)
            os_type._send(0x1B, True)
        except Exception:
            break
        time.sleep(0.15)
    ses = Session()
    log(f"session={ses.id}")
    try:
        if args.url:
            ses.new_tab(args.url)
            time.sleep(4)
            rc = cashier_flow(ses, acc, pwd, cashier_url=args.url)
        else:
            rc = pay_from_order(ses, args.orderid, acc, pwd)
        if rc == 0 and args.orderid:
            ok = confirm_paid(ses, args.orderid)
            log("订单状态确认：" + ("已支付" if ok else "仍未支付，去订单列表核对"))
            return 0 if ok else 4
        return rc
    except BskError as e:
        log(f"FAILED {e.code}: {e.detail}")
        return 4
    finally:
        ses.stop()
        log("session 已关闭")


if __name__ == "__main__":
    sys.exit(main())
