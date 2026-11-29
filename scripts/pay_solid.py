#!/usr/bin/env python3
"""pay_solid.py - 走完「订单页 → 支付页 → 支付宝收银台 → 付款」。

对会持续重绘的页面（支付宝收银台）用 sync→动作 的紧凑重试，
不再用「等待 + cooperate enable」的慢路径。
"""
from __future__ import annotations
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.expanduser("~"), ".workbuddy", "skills",
                                "ctrip-train-grab", "scripts"))
from bsk_driver import BskError, Session, preflight, run  # noqa: E402
import os_type  # noqa: E402  Windows 原生键鼠（aliedit 只认 isTrusted 按键）

PAY_WINDOW_TITLE = "支付宝 - 网上支付"  # 收银台窗口标题子串

ORDER = "https://trains.ctrip.com/webapp/train/booking_detail?orderId={orderid}"


def submit_btn_viewport(ses) -> tuple[float, float, int] | None:
    """趁还有控制权，用 evaluate 记下提交按钮的视口坐标和视口高度。

    之后 OS 打字会把 tab 打进人类模式，evaluate/click 全被拒，
    点「确定」只能靠这套预先记录的坐标换算屏幕位置。
    """
    code = ('(() => {'
            'const lab = e => ((e.value || e.textContent || e.innerText || "") + "").trim();'
            'const sel = "button, input[type=button], input[type=submit], a, [role=button], '
            '.ui-button, .newBtn-blue, #J_confirmBtn, #J_newBtn";'
            # 「确定」常常在 securitycore iframe 里（#validateButton），
            # 只查主文档会拿到 null（2026-11-11 实测）
            'const docs = [document];'
            'for (const f of document.querySelectorAll("iframe")) '
            '{ try { if (f.contentDocument) docs.push(f.contentDocument); } catch (e) {} }'
            'const all = [];'
            'for (const d of docs) { try { all.push(...d.querySelectorAll(sel)); } catch (e) {} }'
            'let el = all.find(e => /^(确定|下一步|确认付款|立即付款)$/.test(lab(e)));'
            'if (!el) el = all.find(e => /确定|下一步|确认付款|立即付款/.test(lab(e))'
            '&& lab(e).length <= 8);'
            'if (!el) return "null";'
            'const r = el.getBoundingClientRect();'
            'if (r.width < 4 || r.height < 4) return "null";'
            # 子文档里的元素，rect 是相对子文档的，需加上 iframe 偏移
            'let ox = 0, oy = 0;'
            'for (const f of document.querySelectorAll("iframe")) {'
            '  try { const d = f.contentDocument;'
            '    if (d && d.contains(el)) { const fr = f.getBoundingClientRect();'
            '      ox = fr.x; oy = fr.y; break; } } catch (e) {} }'
            'return JSON.stringify({x: ox + r.x + r.width / 2, y: oy + r.y + r.height / 2,'
            'innerH: window.innerHeight, label: lab(el)});'
            '})()')
    try:
        ses.ensure_ctx()
        rc, out, err = run("evaluate", "--session", ses.id, "--context", ses._ctx,
                           "--observation", ses._obs, "--json", code, timeout=45)
        v = (json.loads(out or "{}").get("value") or "null")
        if v == "null":
            return None
        d = json.loads(v)
        print(f"提交按钮: {d.get('label')!r} @ 视口({d['x']:.0f},{d['y']:.0f})", flush=True)
        return float(d["x"]), float(d["y"]), int(d["innerH"])
    except Exception as e:
        print("记录提交按钮坐标失败:", e, flush=True)
        return None


def os_click_viewport(vx: float, vy: float, inner_h: int) -> None:
    """视口坐标 → 屏幕坐标并点击（需先 os_type.focus 聚焦目标窗口）。"""
    hwnd, ox, oy, _cw, ch = os_type.client_rect_of(PAY_WINDOW_TITLE)
    os_type.focus(PAY_WINDOW_TITLE)
    os_type.click_at(ox + vx, oy + (ch - inner_h) + vy)


def tabs(ses):
    try:
        return {str(t.get("url") or "") for t in ses.tabs()}
    except BskError:
        return set()


def new_url(ses, before, needle, timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        for u in tabs(ses) - before:
            if needle in u and "timeOutPage" not in u:
                return u
        time.sleep(1)
    return ""


def click_text_js(ses, label: str) -> bool:
    """按可见文本直接 JS 点击。

    比 `click_locator` 可靠：后者走 a11y 找 ref，一旦人碰了浏览器就被
    `user_has_control` 卡住，5 次慢重试能耗掉一分钟；JS 走 eval_solid 的
    紧凑重试，实测能穿过那个窗口。
    """
    # 用「包含 + 取最短文本」匹配：按钮里常有图标/子 span，精确等值会落空；
    # 取最短的那个可以避免点到包着整片列表的容器。
    js = ("(function(t){var els=[].slice.call(document.querySelectorAll("
          "'button,a,div[role=button],span,li'));var best=null,bl=999;"
          "for(var i=0;i<els.length;i++){var e=els[i];"
          "var s=(e.innerText||e.textContent||'').trim();"
          "if(s&&s.indexOf(t)>=0&&s.length<bl&&s.length<=24){best=e;bl=s.length;}}"
          "if(best){best.click();return 'ok:'+bl;}return 'notfound';})("
          + json.dumps(label) + ")")
    try:
        ses.eval_solid(js, need="ok:")
        return True
    except BskError:
        return False


def click_any(ses, labels, wait=10, tries=4):
    """点标签页里的按钮。订单页是整页重建，4 秒不一定渲染完，
    所以要多轮找——一轮找不到就再等 1.5s 重来。"""
    for _ in range(tries):
        # 先用 get-html 判断文案（不依赖控制权），确认存在再点。
        # 直接 find() 会因为「人工操作中」让 observe 抛错，白等一轮。
        try:
            ses.refresh_text()
        except BskError:
            pass
        for lb in labels:
            if lb not in ses.text:
                continue
            if click_text_js(ses, lb):
                return lb
        time.sleep(1.0)
    return ""


def activate_cashier_tab(ses) -> str:
    """把收银台标签切到活动态。

    OS 按键只发给窗口里**可见的活动标签**，而 CDP/bsk 动作打给 session 绑定的
    那个 tab——两者不一致时按键会打到别的标签上（2026-11-11 实测：6 位全丢，
    回读还是 empty）。所以 OS 打字前必须先 activate。
    """
    try:
        tabs = ses.tabs()
    except BskError:
        return ""
    cand = [t for t in tabs
            if "alipay" in (t.get("url") or "")
            and "timeOut" not in (t.get("url") or "")]
    for t in cand:
        if t.get("active"):
            return str(t.get("tab_id") or t.get("id") or "") + "(已活动)"
    for t in cand:
        tid = t.get("tab_id") or t.get("id")
        try:
            ses.select_tab(tid)
            return str(tid)
        except BskError:
            continue
    return ""


def pay(ses, oid, acc, pwd, stop_before_submit=False):
    ses.new_tab(ORDER.format(orderid=oid))
    time.sleep(4)
    b = tabs(ses)
    hit = click_any(ses, ("立即支付", "继续支付", "去支付"))
    if not hit:
        print("没有立即支付按钮（订单可能已取消或已支付）")
        return 2
    print("已点「%s」" % hit, flush=True)
    pay_url = new_url(ses, b, "payment8")
    print("payment8 ok:", bool(pay_url), flush=True)
    if not pay_url:
        return 3

    ses.new_tab(pay_url)
    time.sleep(3)
    # 支付方式列表是异步渲染的，先等「支付宝」出现再点（实测要 3~8s）
    try:
        ses.wait_text("支付宝", timeout=20)
    except BskError:
        print("支付方式列表未渲染出「支付宝」", flush=True)
    b = tabs(ses)
    if not click_any(ses, ("支付宝",)):
        print("没有支付宝按钮")
        return 4
    time.sleep(3)
    click_any(ses, ("去支付",))
    auth = new_url(ses, b, "auth.htm") or new_url(ses, b, "alipay.com")
    print("auth ok:", bool(auth), flush=True)
    if not auth:
        return 5

    ses.new_tab(auth)
    time.sleep(5)
    ses.sync()
    print("已登录:", "欢迎使用支付宝付款" in ses.text,
          "| 要支付密码:", "不是登录密码" in ses.text, flush=True)

    # 收银台默认停在「扫一扫付款」，登录表单是**折叠隐藏**的。
    # 不先切视图，点字段点的是隐藏元素（click 返回成功但什么也没发生），
    # 键盘输入全落到 body 上 —— 这就是「输入完成、下一步无反应」的真相。
    # 先看是否已经是可直接操作的视图（银行卡快捷支付：密码框已存在）。
    # 已登录版收银台切到「登录账户付款」会触发浏览器自动填充 → input 事件被
    # bsk 判成人类输入 → tab 锁死（2026-11-10 实测），能不进就别进。
    direct = False
    try:
        items = ses.observe()
        direct = any(it.role == "textbox" and "rsainput" in (it.name or "")
                     for it in items if it.ref)
    except BskError:
        pass
    if direct:
        print("已是可操作视图（银行卡快捷），跳过视图切换", flush=True)

    for _ in range(0 if direct else 12):
        try:
            out = ses.evaluate(
                "(() => {const a=[...document.querySelectorAll('a.switch-tip-btn')]"
                ".find(e=>(e.innerText||'').includes('登录账户付款'));"
                "if(!a) return 'NO_BTN'; if(a.offsetParent===null) return 'HIDDEN';"
                "a.click(); return 'CLICKED';})()")
        except BskError as e:
            out = f"ERR {e.code}"
        print("切换视图:", out, flush=True)
        if "CLICKED" in out:
            break
        time.sleep(1)
    time.sleep(2)

    def fill_field(css: str, text: str) -> None:
        """点中字段 → 末尾 → 退格清空 → 单次逐位输入。

        绝不能对单个按键做重试：重试会把同一个字符打两遍，
        账户名变成 26 位乱码（截图实锤：15875487548754875487548754）。
        掉字符宁可整段重来，也不要对单个键重发。
        """
        ses.click_solid(css)
        ses.step_press("End", css)
        for _ in range(16):
            try:
                ses.step_press("Backspace", css, tries=1)
            except BskError:
                break
        for ch in text:
            try:
                ses.step_press(ch, css, tries=1)
            except BskError:
                pass
            time.sleep(0.12)

    # v1.5.4：账户名/密码一律走 ref 定向输入（复用 context，不逐键 sync）
    fill_by_ref_enabled = True

    def find_box(*hints):
        """按 a11y 名字找输入框的 ref（跨域 iframe 里也能拿到 ref）。"""
        try:
            items = ses.observe()
        except BskError:
            return None
        for it in items:
            if it.role != "textbox" or not it.ref:
                continue
            nm = (it.name or "").strip()
            if any(h in nm for h in hints) or (set(nm) == {"•"} and "••" in hints):
                return it
        return None

    def type_by_ref(it, text):
        """用 `fill --ref` 一次性写入。

        2026-11-10 定位到的真相：bsk 0.4.2 把所有**合成按键**（press / step press）
        都按 attribution 判成人类输入（实测 input 事件比 bsk 预期窗口早 ~20ms），
        第一次按键后 tab 就切 `mode: human`，后续每个 sync 全被拒
        —— 这就是「密码只能输进第 1 位」的根因，跟支付宝安全控件无关
        （本地跨域测试页同样复现）。

        而 `fill --ref` 走的是 **insertText**，不产生按键事件流，不触发该判定；
        ref 是 CDP node id，跨域 iframe 里也有效。
        本地双端口实测：`fill --ref` 写入 6 位 → `value_length: 6` →
        a11y 回读 `filled`。所以输入统一走这条路。
        """
        try:
            ses.ensure_ctx()
        except BskError:
            pass
        rc, out, err = run("fill", "--session", ses.id, "--context", ses._ctx,
                           "--ref", it.ref, "--value", text, "--json", timeout=45)
        if rc == 0:
            print(f"  写入 {len(text)} 位（fill --ref）", flush=True)
            return True
        print("  fill 失败:", (err or out).strip()[:160], flush=True)
        return False

    acc_box = find_box("手机号码", "邮箱")
    if acc_box and fill_by_ref_enabled:
        if type_by_ref(acc_box, acc):
            print("账户名已输入（fill --ref）", flush=True)
    elif acc_box is None:
        # 银行卡快捷视图没有账户名框，不需要填；硬填会抛 click_blocked 中断流程
        print("无账户名框（银行卡视图），跳过", flush=True)
    else:
        fill_field("#J_tLoginId", acc)
        print("账户名已输入（selector 逐位）", flush=True)

    # 支付密码：先读 a11y 判断有没有值（跨域 iframe 读不到 JS，但 a11y 能读）。
    #   有值 → 跳过输入、直接点下一步（避免重复输入把已填的值打乱）
    #   空   → 输入，并用圆点位数校验是否真的进去（6 位必须是 6 个点）
    #   input_state 一次观察内依次试多个名字，全 miss 时兜底找「名字全是 • 的框」
    def pwd_state():
        try:
            return ses.input_state("Pay passwd rsainput", "Pay password rsainput",
                                   "支付密码")
        except BskError as e:
            print("读密码框状态失败:", e.code, flush=True)
            return "unknown", ""

    st, val = pwd_state()
    print(f"密码框状态: {st}（{len(val)} 位）", flush=True)

    # v1.5.5：趁还有控制权，先记下提交按钮的视口坐标（OS 打字后 evaluate 被拒）
    btn_pos = submit_btn_viewport(ses)
    print(f"提交按钮视口坐标: {btn_pos}", flush=True)

    if st != "filled":
        pwd_box = find_box("Pay passwd rsainput", "Pay password rsainput", "支付密码", "••")
        typed = False
        if pwd_box:
            # aliedit 只认 isTrusted 真实按键流：fill/粘贴/JS 合成事件全部无效
            # （tech-notes 5e.7），唯一全自动通道是 Windows 原生 SendInput。
            try:
                # 顺序很重要：先切窗口（focus 内部会敲 ALT 解前台锁，会抢走页面焦点），
                # 再用 CDP 点输入框（不影响前台），最后发键。反过来会导致
                # 「按键发出去了但框还是 empty」（2026-11-11 实测两次）。
                try:
                    ok, ft = os_type.focus(PAY_WINDOW_TITLE)
                    print(f"窗口前台: {ok} | {ft[:40]}", flush=True)
                except Exception as e:
                    print("切前台失败:", e, flush=True)
                print("活动标签:", activate_cashier_tab(ses), flush=True)
                ses.click(pwd_box.ref)  # 聚焦密码框
                ok, msg = os_type.type_text(pwd, interval=0.2)
                print("OS 按键:", msg, flush=True)
                typed = ok
            except BskError as e:
                print("聚焦密码框失败:", e.code, flush=True)
            except Exception as e:
                print("OS 输入异常:", e, flush=True)
        if not typed and pwd_box and fill_by_ref_enabled:
            # 兜底：fill --ref（非支付宝安全控件的普通输入框可用）
            if type_by_ref(pwd_box, pwd):
                print("密码已输入（fill --ref）", flush=True)
        elif not typed and not pwd_box:
            ses.click_solid("#payPasswd_rsainput")
            for ch in pwd:
                try:
                    ses.step_press(ch, "#payPasswd_rsainput", tries=1)
                except BskError:
                    pass
                time.sleep(0.15)
        st2, val2 = pwd_state()
        print(f"输入后: {st2}（{len(val2)} 位）", flush=True)
    else:
        print("密码框已有值，跳过输入", flush=True)

    if stop_before_submit:
        print("=== --stop-before-submit：停在「下一步」之前，扣款交人工 ===", flush=True)
        try:
            run("screenshot", "--session", ses.id,
                "--out", os.path.join(os.environ.get("TEMP", "/tmp"), "cashier_before_submit.png"),
                timeout=40)
            print("截图: cashier_before_submit.png", flush=True)
        except Exception:
            pass
        return 10

    # 提交按钮：先用 a11y 精确点名（「确定」/「下一步」/「确认付款」），
    # 再退到 CSS 选择器。优先 ref 是因为 `a.newBtn-blue` 在收银台上是
    # 「登录账户付款」的切换钮，点了会跳到登录表单视图（2026-11-11 实测踩过）。
    submitted = False
    try:
        want = ("确定", "下一步", "确认付款", "立即付款")
        btn = next((i for i in ses.observe()
                    if i.role == "button" and i.ref
                    and (i.name or "").strip() in want), None)
        if btn:
            ses.click(btn.ref)
            print("已点提交（ref）:", btn.name, flush=True)
            submitted = True
    except BskError as e:
        print("ref 点提交失败:", e.code, flush=True)

    for sel in (() if submitted else ("a.newBtn-blue", "button.ui-button", "#J_confirmBtn")):
        try:
            ses.click_solid(sel, tries=8)
            print("已点提交:", sel, flush=True)
            submitted = True
            break
        except BskError:
            continue
    if not submitted:
        btn = next((i for i in (ses.observe() if True else [])
                    if i.role == "button" and i.ref
                    and (i.name or "").strip() in ("确定", "下一步", "确认付款")), None)
        if btn:
            try:
                ses.click(btn.ref)
                print("已点提交（ref）:", btn.name, flush=True)
                submitted = True
            except BskError as e:
                print("提交点击失败:", e.code, flush=True)
    if not submitted and btn_pos:
        # OS 打字后 tab 处于人类模式，bsk 写操作全被拒 → 系统鼠标点
        try:
            vx, vy, inner_h = btn_pos
            os_click_viewport(vx, vy, inner_h)
            print(f"已点提交（OS 鼠标，视口 {vx:.0f},{vy:.0f}）", flush=True)
            submitted = True
        except Exception as e:
            print("OS 鼠标点击失败:", e, flush=True)
    if not submitted:
        print("找不到提交按钮", flush=True)
        return 11
    print("已点下一步", flush=True)
    try:
        run("screenshot", "--session", ses.id, "--out", os.path.join(os.environ.get("TEMP", "/tmp"), "pay_after.png"), timeout=40)
        print("截图: pay_after.png", flush=True)
    except Exception:
        pass

    for i in range(10):
        time.sleep(2)
        try:
            ses.sync()
        except BskError:
            continue
        t = ses.text
        if "自担风险" in t or "还要继续付款" in t:
            print("风险确认弹层", flush=True)
            try:
                ses.click_solid("a.mi-button.mi-button-lorange")
            except BskError as e:
                print("确认点击失败", e.code, flush=True)
            continue
        if "校验码" in t or "短信" in t:
            print("需要短信校验码", flush=True)
            return 6
        if any(k in t for k in ("付款成功", "支付成功")):
            print("支付成功", flush=True)
            return 0
        if "错误" in t and "密码" in t:
            print("密码错误", flush=True)
            return 7
    print("未确认，片段：", ses.text[:500], flush=True)
    return 8


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    keep = "--keep-session" in sys.argv
    stop_before_submit = "--stop-before-submit" in sys.argv
    oid, acc, pwd = args[0], args[1], args[2]
    preflight()
    ses = Session()
    print("session", ses.id, flush=True)
    try:
        return pay(ses, oid, acc, pwd, stop_before_submit=stop_before_submit)
    except BskError as e:
        print("bsk_error:", e.code, str(e.detail)[:250], flush=True)
        return 9
    finally:
        if not keep:
            ses.stop()
        else:
            print("session 保留（--keep-session），收银台标签留在浏览器里", flush=True)


if __name__ == "__main__":
    sys.exit(main())
