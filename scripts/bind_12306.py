#!/usr/bin/env python3
"""bind_12306.py - 绑定 12306 账号并开启抢票（v2，2026-11-15 实测定稿）。

背景：订单支付完成后状态是「抢票待开启」，必须登录 12306 并点「立即开启」，
抢票才真正生效（状态变「待开售」+ 抢票时间窗口 + 倒计时）。

页面：m.ctrip.com/webapp/train/orderBreak?orderid=...
关键坑（2026-11-15 实测）：
  1. 绑定卡片 class 带 h5hide —— 窄视口下 display:none，必须 bsk emulate 1600
     后重新加载页面，表单才出现
  2. 账号/密码框是 React 受控组件：bsk fill 报 OK 但值不落框、fill --ref 报
     permission_denied —— 唯一可靠方式是 JS 原生 value setter + input/change 事件
     （注意 JS 里选择器属性要用双引号，避免和外层单引号冲突）
  3. 协议勾选是 <i class="ifont-..."> 图标组件，没有 input；多策略点击 + 用
     「请先勾选」提示是否消失来判定
  4. 按钮（下一步 / 立即开启）只认 __reactProps__.onClick 直调
  5. evaluate 偶发返回空 → 统一走 eval_solid（带 fresh_ctx 重试）

用法：
  python bind_12306.py --orderid 1128149546813100
  python bind_12306.py --url "https://m.ctrip.com/webapp/train/orderBreak?orderid=..."
退出码：0 抢票已开启 / 2 需要人工 / 4 失败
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
from grab import CONFIG_DEFAULT, load_cfg, log  # noqa: E402

ORDER_BREAK = ("https://m.ctrip.com/webapp/train/orderBreak"
               "?bgColor=ffffff&ftColor=000000&orderid={orderid}")
OPENED_MARKERS = ("待开售", "抢票中", "出票中", "已完成")

FIRE_CLICK = """(function(){
  var els=[].slice.call(document.querySelectorAll('button, a, [role=button], div, span, i, label'));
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

# 协议区：按 class 含 checkbox 或文本含「同意」的图标组件逐个尝试
FIRE_AGREEMENT = """(function(){
  var els=[].slice.call(document.querySelectorAll('i, span, div, label, input'));
  var hits=[];
  for(var i=0;i<els.length;i++){
    var el=els[i];
    var cls=String(el.className||'');
    var t=(el.textContent||'').replace(/\\s+/g,'');
    var isBox = cls.indexOf('check')>=0 || (el.tagName==='INPUT' && el.type==='checkbox');
    if(!isBox) continue;
    if(t.length>10){ continue; }
    var clicked=false, hops=0, cur=el;
    while(cur && hops<6){
      var keys=Object.keys(cur);
      for(var k=0;k<keys.length;k++){
        if(keys[k].indexOf('__reactProps')===0){
          var p=cur[keys[k]];
          if(p && (typeof p.onClick==='function' || typeof p.onChange==='function')){
            if(typeof p.onClick==='function'){
              p.onClick({preventDefault:function(){},stopPropagation:function(){}});
            }
            if(typeof p.onChange==='function'){
              p.onChange({target:{checked:true}});
            }
            clicked=true;
            break;
          }
        }
      }
      if(clicked) break;
      cur=cur.parentElement; hops++;
    }
    if(!clicked){
      try{ el.click(); clicked=true; }catch(e){}
    }
    hits.push({cls:cls.slice(0,40), clicked:clicked});
    if(hits.length>=4) break;
  }
  return JSON.stringify(hits);
})()"""

SETTER_TMPL = """(function(){
  var el = document.querySelector('__SEL__');
  if(!el) return 'NOEL';
  var proto = el.tagName==='TEXTAREA' ? window.HTMLTextAreaElement.prototype
              : window.HTMLInputElement.prototype;
  var setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
  setter.call(el, '__VAL__');
  el.dispatchEvent(new Event('input', {bubbles:true}));
  el.dispatchEvent(new Event('change', {bubbles:true}));
  return 'SET:' + (el.value||'').length;
})()"""

READ_TMPL = """(function(){
  var e = document.querySelector('__SEL__');
  return e ? ('VAL:' + (e.value||'')) : 'NO';
})()"""

SEL_USER = 'input.input-txt[type="text"]'
SEL_PWD = 'input.input-txt[type="password"]'


def ev(ses: Session, js: str) -> str:
    try:
        ses.sync()
    except BskError:
        pass
    try:
        return str(ses.eval_solid(js) or "")
    except BskError as e:
        return f"ERR:{e.code}"


def react_click(ses: Session, labels: tuple) -> str:
    for lb in labels:
        raw = ev(ses, FIRE_CLICK.replace("__TXT__", lb))
        if raw.startswith("CLICKED"):
            log(f"React 直调点「{lb}」")
            return lb
    return ""


def js_set(ses: Session, sel: str, val: str, what: str) -> bool:
    """React 受控输入唯一可靠写法：原生 setter + input/change 事件。"""
    raw = ev(ses, SETTER_TMPL.replace("__SEL__", sel).replace("__VAL__", val))
    ok = raw.startswith("SET")
    log(f"{what} 写入：{'OK' if ok else raw[:40]}")
    return ok


def js_read(ses: Session, sel: str) -> str:
    raw = ev(ses, READ_TMPL.replace("__SEL__", sel))
    return raw[4:] if raw.startswith("VAL:") else ""


def page_text(ses: Session) -> str:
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


def emulate_wide(ses: Session, width: int = 1600, height: int = 1000) -> bool:
    """把视口撑到桌面宽度：h5hide 的绑定卡片只有在宽视口才 display:block。

    页面刚加载完时 emulate 常报 rc=1（frames not observable），重试即可；
    失败也不致命——只要表单文本可见就能继续。
    """
    try:
        if int(ses.eval_solid("window.innerWidth")) >= width * 0.9:
            return False
    except BskError:
        pass
    for i in range(3):
        try:
            ses.sync()
            rc, out, err = run("emulate", "--session", ses.id, "--context", ses._ctx,
                               "--observation", getattr(ses, "_obs", "") or "",
                               "--width", str(width), "--height", str(height), timeout=60)
            log(f"emulate {width}x{height}（第 {i + 1} 次）：rc={rc}")
            if rc == 0:
                time.sleep(1.5)
                return True
        except Exception as e:
            log(f"emulate 失败：{str(e)[:80]}")
        time.sleep(2)
    return False


def safe_reload(ses: Session, url: str) -> bool:
    """重载页面：navigate 常报 `needs an explicit current observation`，重试即可。"""
    for i in range(3):
        try:
            ses.navigate(url)
            time.sleep(1)
            return True
        except BskError as e:
            log(f"重载第 {i + 1} 次失败：{e.code}")
            try:
                ses.sync()
            except BskError:
                pass
            time.sleep(2.5)
    return False


def bind_and_open(ses: Session, orderid: str, user: str, password: str) -> bool:
    """在 orderBreak 页完成 12306 登录 + 开启抢票。True = 已「待开售」。"""
    url = ORDER_BREAK.format(orderid=orderid)
    ses.new_tab(url)
    time.sleep(4)

    txt = page_text(ses)
    if any(k in txt for k in OPENED_MARKERS) and "开启抢票" not in txt:
        log("订单已是「待开售」，抢票已开启，无需绑定")
        return True

    # 表单被 h5hide 隐藏时：先撑宽视口（CSS 媒体查询会即时生效），
    # 仍不出现再重载一次（部分渲染逻辑只在加载时读宽度）
    if "下一步" not in txt:
        emulate_wide(ses)
        time.sleep(1.5)
        txt = page_text(ses)
    if "下一步" not in txt:
        log("表单未出现，重载一次")
        if safe_reload(ses, url):
            time.sleep(4)
            txt = page_text(ses)
    if "下一步" not in txt:
        log("绑定表单仍未出现（订单状态可能不是「抢票待开启」）")
        return False

    # ---- 账号 ----
    ok = False
    for _ in range(3):
        if js_set(ses, SEL_USER, user, "12306 账号"):
            time.sleep(0.5)
            if js_read(ses, SEL_USER) == user:
                ok = True
                break
        time.sleep(1)
    if not ok:
        log("账号未能写入输入框")
        return False
    log(f"账号已确认：{user[:4]}***")

    # ---- 下一步 ----
    for _ in range(3):
        if react_click(ses, ("下一步",)):
            time.sleep(3)
            if "密码" in page_text(ses):
                break
        else:
            time.sleep(2)

    # ---- 密码 ----
    ok = False
    for _ in range(3):
        if js_set(ses, SEL_PWD, password, "12306 密码"):
            time.sleep(0.5)
            if len(js_read(ses, SEL_PWD)) > 0:
                ok = True
                break
        time.sleep(1.5)
    if not ok:
        log("密码未能写入输入框")
        return False
    log("密码已写入")

    # ---- 协议勾选（图标组件，多策略） ----
    for i in range(3):
        log(f"协议点击：{ev(ses, FIRE_AGREEMENT)[:100]}")
        try:
            state = ses.check_by_text("已阅读并同意")
            log(f"协议(a11y)：{state}")
        except BskError as e:
            log(f"协议(a11y) 报 {e.code}")
        if "请先勾选" not in page_text(ses):
            break
        time.sleep(1.5)

    # ---- 立即开启 ----
    for attempt in range(3):
        hit = react_click(ses, ("立即开启",))
        if not hit:
            log("点不到「立即开启」")
            return False
        time.sleep(5)
        txt = page_text(ses)
        if any(k in txt for k in OPENED_MARKERS):
            log("=== 抢票已开启 ===")
            return True
        if "请先勾选" in txt:
            log("提示需先勾选协议，重试")
            ev(ses, FIRE_AGREEMENT)
            time.sleep(1.5)
            continue
        if "密码错误" in txt or "账号或密码" in txt or "登录失败" in txt:
            log("12306 登录失败：账号或密码不正确")
            return False
        log(f"未确认开启结果（尝试 {attempt + 1}/3）")
        time.sleep(3)
    return False


def report(ses: Session, orderid: str) -> None:
    """打印最终状态与抢票窗口（读当前页，不重复导航——导航常被拒）。"""
    txt = ""
    for _ in range(3):
        try:
            txt = page_text(ses)
        except BskError:
            txt = ""
        if txt.strip():
            break
        time.sleep(2)
    if not txt.strip():
        log("状态读取失败（页面无文本），请人工核对订单页")
        return
    m = re.search(r"抢票时间[:：]?\s*([\d.\-]+\s*[\d:]+\s*-\s*[\d.\-]+\s*[\d:]+)", txt)
    left = re.search(r"(\d+)\s*天\s*(\d+)\s*时\s*(\d+)\s*分", txt)
    log(f"当前状态：{'待开售' if '待开售' in txt else ('抢票待开启' if '抢票待开启' in txt else '未知')}")
    if m:
        log(f"抢票窗口：{m.group(1)}")
    if left:
        log(f"距开售：{left.group(0)}")


def main() -> int:
    ap = argparse.ArgumentParser(description="绑定 12306 并开启抢票")
    ap.add_argument("--orderid", default=None, help="携程火车票订单号")
    ap.add_argument("--url", default=None, help="订单页 URL（优先于 --orderid）")
    ap.add_argument("--12306-user", dest="ctrip_12306_user", default=None)
    ap.add_argument("--12306-password", dest="ctrip_12306_password", default=None)
    ap.add_argument("--config", default=CONFIG_DEFAULT)
    ap.add_argument("--keep-session", action="store_true")
    args = ap.parse_args()

    cfg = load_cfg(args.config)
    user = args.ctrip_12306_user or cfg.get("ctrip_12306_user")
    pwd = args.ctrip_12306_password or cfg.get("ctrip_12306_password")
    if not (user and pwd):
        log(f"缺少 12306 账号/密码（可写入 {args.config}）")
        return 2
    orderid = args.orderid
    if not orderid and args.url:
        m = re.search(r"orderid=(\d+)", args.url)
        orderid = m.group(1) if m else ""
    if not orderid:
        log("需要 --orderid 或带 orderid 的 --url")
        return 2

    preflight()
    ses = Session()
    log(f"session={ses.id}")
    try:
        ok = bind_and_open(ses, orderid, user, pwd)
        report(ses, orderid)
        print(json.dumps({"ok": ok, "order": orderid}, ensure_ascii=False))
        return 0 if ok else 2
    except BskError as e:
        log(f"FAILED {e.code}: {e.detail}")
        return 4
    finally:
        if not args.keep_session:
            ses.stop()
            log("session 已关闭")


if __name__ == "__main__":
    sys.exit(main())
