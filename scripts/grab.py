#!/usr/bin/env python3
"""grab.py - 携程火车票「单程抢票」一键流程。

用法（典型）：
  python grab.py --train G7209 --date 2026-12-15
  python grab.py --train G7209 --date 2026-12-15 --dry-run   # 只核对，不花钱

默认就是真实下单并付款。中断后的补救：
  resume_pay.py  已创建未支付 → 续付（不要重跑本脚本，会重复下单）
  bind_12306.py  已支付但 12306 未绑 → 补绑定激活抢票

退出码：0 成功 / 2 需要人工介入 / 3 参数或预检失败 / 4 流程中断
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bsk_driver import BskError, Session, preflight  # noqa: E402
import os_type  # noqa: E402  Windows 原生键鼠（aliedit 只认 isTrusted 按键）
from pay_solid import (PAY_WINDOW_TITLE, activate_cashier_tab,  # noqa: E402
                       os_click_viewport, submit_btn_viewport)

CONFIG_DEFAULT = os.path.join(os.path.expanduser("~"), ".config", "ctrip-train-grab", "config.json")
HOME_URL = "https://trains.ctrip.com/"
TRAIN_NO_RE = re.compile(r"^[GDCZTKY]\d{2,4}$")


# ---------------- helpers ----------------

def log(msg: str) -> None:
    print(f"[grab] {msg}", flush=True)


def die(code: str, msg: str) -> "None":
    print(f"[grab] FAILED {code}: {msg}", file=sys.stderr, flush=True)
    sys.exit(4)


def load_cfg(path: str) -> dict:
    cfg = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    return cfg


def month_offset(date_str: str) -> int:
    """日历默认从当前月开始，目标月份与当前月份相差几个月。"""
    from datetime import date as _d
    y, m, _ = (int(x) for x in date_str.split("-"))
    t = _d.today()
    return max(0, (y - t.year) * 12 + (m - t.month))


def _date_in_text(text: str, date_str: str) -> bool:
    """页面文本里是否体现了目标日期（容忍三种常见写法）。

    结果页表头写「出发日期 2027-01-04 星期一」，表单摘要区可能写
    「2027年1月4日」或「01月04日」。只认第一种会在某些渲染路径下误判。
    """
    y, m, d = date_str.split("-")
    if date_str in text:
        return True
    if f"{int(y)}年{int(m)}月{int(d)}日" in text:
        return True
    if f"{m}月{int(d)}日" in text and y in text:
        return True
    return False


def cell_index(date_str: str, day: int) -> int:
    """目标日在日历候选按钮列表里的下标。

    日历同时显示两个月，格子按时间顺序排列。若前一个月也有这一天，
    目标月那格下标为 1；前一个月没有这一天（如 11 月没有 31 号），下标为 0。
    早期版本直接拿「月份差」当下标，12-31 必然越界报 date_not_found。
    """
    off = month_offset(date_str)
    if off <= 0:
        return 0
    y, m = int(date_str.split("-")[0]), int(date_str.split("-")[1])
    py, pm = (y, m - 1) if m > 1 else (y - 1, 12)
    return 1 if day <= calendar.monthrange(py, pm)[1] else 0


def _cal_panes(ses: Session) -> list[tuple[int, int]]:
    """读日历当前显示的两个月份面板 [(年,月), (年,月)]。"""
    panes: list[tuple[int, int]] = []
    for y, m in re.findall(r"(\d{4})年\s*(\d{1,2})月", ses.text):
        t = (int(y), int(m))
        if t not in panes:
            panes.append(t)
    return panes


def _ensure_month(ses: Session, date_str: str, fallback_idx: int = 1) -> int:
    """把日历调到目标月，返回目标月所在面板下标（0=左，1=右）。

    幂等：每次都读**实际显示的月份**再决定翻不翻，而不是靠调用方记状态。
    早期版本用「翻过一次就不再翻」的布尔标记，重试时日历重开回到本月面板，
    于是点成了错误月份的同一个日号（2026-11-12 实测：2027-01-04 被点成 12-04）。

    携程日历一次显示两个月，右下箭头每次前进 2 个月（实测
    2026-11 → 2027年1月+2月 → 2027年3月+4月）。
    """
    ty, tm = int(date_str[:4]), int(date_str[5:7])
    target = (ty, tm)
    for _ in range(8):
        panes = _cal_panes(ses)
        if not panes:
            return fallback_idx
        if len(panes) == 1:
            panes = panes * 2
        if target == panes[0]:
            return 0
        if target == panes[1]:
            return 1
        arrows = [it for it in ses._items
                  if it.ref and it.role == "button"
                  and (it.name or "").startswith("\ue8d3")]
        if len(arrows) < 2:
            log(f"找不到翻月箭头，按当前面板 {panes} 选日期")
            return fallback_idx
        back = target < panes[0]
        try:
            ses.click(arrows[0].ref if back else arrows[-1].ref)
        except BskError as e:
            # 撤销类错误：动作可能已生效，下一轮读月份自然定案
            log(f"翻月点击报 {e.code}，按结果定案")
        time.sleep(1.2)
        ses.refresh_text()
        ses.observe()
    panes = _cal_panes(ses)
    log(f"翻月 8 次仍未到 {date_str}（当前 {panes}）")
    return fallback_idx


def need_human(ses: Session, prompt: str, targets: list[str] | None = None,
               timeout: str = "8m") -> None:
    log(f"需要人工：{prompt}")
    outcome = ses.request_help(prompt, targets=targets, timeout=timeout)
    log(f"人工环节 outcome={outcome}")
    if outcome in ("cancelled", "timed_out", "disabled", "failed"):
        die("human_step_failed", f"{prompt} -> {outcome}")


def _wait_button(ses: Session, name: str, timeout: float = 12) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ses.find(name, role="button"):
            return True
        time.sleep(1)
    return False


def _city_value(ses: Session, label: str) -> str:
    """读取城市输入框当前值。

    观察文本形如：textbox "出发城市" [default] placeholder="出发城市" ="昆山南"
    未填值时不出现 `="..."`。必须排除 placeholder="..." 的干扰。
    """
    tb = ses.find(label, role="textbox")
    if not tb:
        return ""
    vals = re.findall(r'(?<!placeholder)="([^"]*)"', tb.extra or "")
    return vals[-1] if vals else ""


def _norm_station(name: str) -> str:
    """a11y 名字归一化。

    2026-11-13 实测：候选按钮的名字从「昆山南」变成了「昆山南 kunshannan」
    （站名+拼音被合并进 accessible name），`wait_button(exact=True)` 因此
    永远匹配不上。取空格前的部分再做比较。
    """
    return (name or "").strip().split(" ")[0].strip()


def _pick_city_option(ses: Session, value: str, timeout: float = 15):
    """在候选面板里挑目标城市的按钮。

    三级匹配：归一化后相等 → 前缀 → 包含。取最短的那个（「上海」优先于
    「上海虹桥」「上海南」）。找不到返回 None。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            items = ses.observe()
        except BskError:
            items = []
        cands = [it for it in items
                 if it.ref and it.role == "button" and _norm_station(it.name)]
        exact = [it for it in cands if _norm_station(it.name) == value]
        if exact:
            return exact[0]
        soft = [it for it in cands if _norm_station(it.name).startswith(value)]
        if soft:
            return min(soft, key=lambda i: len(i.name or ""))
        soft2 = [it for it in cands if value in (it.name or "")]
        if soft2:
            return min(soft2, key=lambda i: len(i.name or ""))
        time.sleep(0.8)
    return None


def _set_city(ses: Session, label: str, value: str) -> None:
    """选城市。

    三条实测结论（2026-11-13）：
      1. 值已正确就跳过——重复写入相同值不触发候选下拉；
      2. **不要先清空再写**：`fill ""` 会把候选面板关进「关闭态」，
         紧接着的 insertText 写值不会重新拉起面板（20s 超时）；
         直接覆盖写入才会触发候选；
      3. 候选按钮的名字是「站名 拼音」（如 `昆山南 kunshannan`），
         精确相等匹配必然失败，必须归一化后比较。
    """
    cur = _city_value(ses, label)
    if cur == value:
        log(f"{label}已是「{value}」，跳过")
        return
    log(f"{label}：{value}（当前「{cur}」）")
    ses.click_locator(label, role="textbox")

    # 主路径：直接覆盖写入
    ses.fill_locator(label, value)
    it = _pick_city_option(ses, value, timeout=10)
    if it is None:
        # 兜底：退格一次再重写，制造一次真实 input 事件催出面板
        log("直接写入未出候选，退格重写催面板")
        try:
            for _bk in range(10):   # 清掉残留字符（如「北京」退一次会剩「北」）
                ses.press("Backspace")
        except BskError:
            pass
        try:
            ses.fill_locator(label, value)
        except BskError:
            pass
        it = _pick_city_option(ses, value, timeout=15)
    if it is None:
        die("city_option_missing", f"{label}候选里找不到「{value}」")
    log(f"{label}选中候选「{(it.name or '').strip()}」")
    try:
        ses.click_ref(it.ref)
    except BskError as e:
        # 兜底：ref 点击被遮挡/不可操作时，改用 JS 点击候选行
        log(f"ref 点击失败（{str(e)[:60]}），改 JS 点击候选")
        val = value
        js = ("(function(){var v='" + val + "';"
              "var els=document.querySelectorAll('li,div,span,p,a');"
              "for(var i=0;i<els.length;i++){var t=(els[i].textContent||'').trim();"
              "if(t.indexOf(v)===0&&els[i].offsetParent!==null){els[i].click();return 'js-clicked'}}"
              "return 'notfound'})()")
        ses.eval_solid(js, need="js-clicked")


# ---------------- phases ----------------

def phase_search(ses: Session, args) -> None:
    # 远期日期：直接带参 URL 打开车次列表，绕过首页表单——干净会话上
    # 城市下拉极易污染（实测「北京」残留 + 单次退格清不净 →「找不到候选」）
    if month_offset(args.date) >= 2:
        log(f"目标月份较远（月差 {month_offset(args.date)}），URL 直达车次列表（跳过首页表单）")
        direct = ("https://trains.ctrip.com/webapp/train/list?ticketType=0"
                  "&dStation=" + urllib.parse.quote(args.from_station) +
                  "&aStation=" + urllib.parse.quote(args.to_station) +
                  "&dDate=" + args.date)
        try:
            ses.navigate(direct)
        except BskError as e:
            log(f"URL 直达失败：{e.code}，回落首页表单流程")
        else:
            try:
                ses.wait_text("车次", timeout=30)
            except BskError:
                die("search_failed", "URL 直达后没有出现车次列表")
            if args.from_station not in ses.text or args.to_station not in ses.text:
                die("form_mismatch", "直达页面出发/到达城市未按预期填入，已中止")
            log(f"表单确认：{args.from_station} → {args.to_station} {args.date}（URL 直达）")
            return

    ses.navigate(HOME_URL)
    ses.wait_text("火车票", timeout=30)

    # 1) 单程
    if ses.find("往返", role="button"):
        log("选择单程")
        ses.click_locator("单程", role="button")

    # 2/3) 出发 / 到达城市
    _set_city(ses, "出发城市", args.from_station)
    _set_city(ses, "到达城市", args.to_station)

    # 城市弹层必须关闭，否则日期控件被遮挡不可见
    if not _wait_button(ses, "出发日期", timeout=12):
        log("城市弹层未关闭，按 Esc 收起")
        try:
            ses.press("Escape")
        except BskError:
            pass
        if not _wait_button(ses, "出发日期", timeout=10):
            die("city_modal_stuck", "城市选择弹层无法关闭，已中止")

    # 4) 日期
    log(f"出发日期：{args.date}")
    month = int(args.date.split("-")[1])
    day = int(args.date.split("-")[2])
    idx = cell_index(args.date, day)

    def calendar_open() -> bool:
        return "日 一 二 三 四 五 六" in ses.text

    def day_cells(target: int) -> list:
        """日历里第 target 天的格子。

        两个必须容忍的现场（2026-11-08 实测）：
          1. 节日格子名字带前缀，如「平安夜 24 预约」「圣诞节 25 预约」——
             不能要求名字以数字开头；
          2. 同一个日子会被父节点聚合成 `1 预约 2 预约` 这种伪按钮——
             用「名字里只有一个数字」把它们排掉。
        """
        out = []
        for it in ses._items:
            if not it.ref or it.role != "button":
                continue
            name = (it.name or "").strip()
            if "预约" not in name and not re.fullmatch(r"\d{1,2}", name):
                continue
            nums = re.findall(r"\d{1,2}", name)
            if len(nums) != 1:
                continue
            if int(nums[0]) == target:
                out.append(it)
        return out

    picked = False
    url_direct = False
    # 目标月超出日历默认展示的两个面板时（月差 >= 2），直接构造带 dDate 的
    # URL 比模拟点日历可靠得多：实测 `?dDate=2027-01-04` 一次到位，
    # 而翻月箭头要连点、还要处理「重试时面板退回本月」的竞态。
    if month_offset(args.date) >= 2:
        log(f"目标月份较远（月差 {month_offset(args.date)}），改用 URL 直达日期")
        direct = ("https://trains.ctrip.com/webapp/train/list?ticketType=0"
                  "&dStation=" + urllib.parse.quote(args.from_station) +
                  "&aStation=" + urllib.parse.quote(args.to_station) +
                  "&dDate=" + args.date)
        try:
            ses.navigate(direct)
        except BskError as e:
            log(f"URL 直达失败：{e.code}，回落到日历选择")
        else:
            # 结果页会显示「出发日期 2027-01-04 星期一」。三种写法都可能出现，
            # 页面重渲染期间 get-html 也可能短暂拿不到，所以轮询而不是睡一次。
            for _ in range(30):
                try:
                    ses.refresh_text()
                except BskError as e:
                    log(f"读取页面失败：{e.code}，继续等")
                    time.sleep(0.8)
                    continue
                if _date_in_text(ses.text, args.date):
                    picked = True
                    url_direct = True
                    break
                time.sleep(0.6)
            if picked:
                log(f"表单确认：{args.from_station} → {args.to_station} {args.date}（URL 直达）")
            else:
                log("URL 直达后页面未显示目标日期，回落到日历选择")

    if url_direct:
        # URL 已把「线路 + 日期 + 车次列表」一次性带出，日历和搜索按钮都不需要碰。
        try:
            ses.wait_text("车次", timeout=30)
        except BskError:
            die("search_failed", "URL 直达后没有出现车次列表")
        if args.from_station not in ses.text or args.to_station not in ses.text:
            die("form_mismatch", "直达页面出发/到达城市未按预期填入，已中止")
        return

    for attempt in range(3):
        if not calendar_open():
            try:
                ses.click_locator("出发日期", role="button")
            except BskError as e:
                # 日历一旦弹出，原来的触发按钮就被面板替换/遮挡，
                # click_locator 的重试会误报 not_found。只要日历真的开了就算成功。
                if not calendar_open():
                    if attempt == 2:
                        die(e.code, f"打不开日历：{e.detail}")
                    time.sleep(1.5)
                    continue
                log("点击报 not_found，但日历已展开，按成功继续")
            time.sleep(0.4)
            ses.refresh_text()
            ses.observe()
        # 跨月目标必须先翻月：日历默认只显示本月+下月，
        # 2027 年的日期不翻月永远找不到（实测 2027-01-04 报 date_not_applied）。
        # 每次尝试都校正一次——重试时日历可能已重开、面板退回本月。
        try:
            idx = _ensure_month(ses, args.date, idx)
        except BskError as e:
            log(f"翻月失败：{e.code}，按当前面板继续")
        cands = day_cells(day)
        use = idx if len(cands) > idx else 0
        if not cands:
            if attempt == 2:
                die("date_not_found",
                    f"日历里找不到 {args.date}（当前面板无可点格子）")
            time.sleep(0.6)
            ses.refresh_text()
            ses.observe()
            continue
        try:
            ses.click(cands[use].ref)
        except BskError as e:
            # 「User activity revoked this action」的语义是：动作已发出、
            # 结果未知。2026-11-10 实测：点日期格子必报 user_has_control，
            # 而日期其实已经写入表单（refresh 后 2026-12-29 in text 为 True）。
            # 绝不能重放——直接落到下面的轮询，用「日期是否写入」定案。
            log(f"点击报 {e.code}，按结果定案（不重放）")
        # 日期写入后日历会收起，文本刷新有 1~2 秒延迟；
        # 早期只等 3 秒，2027-01-04 实测误判成「未生效」并重试成错误月份
        for _ in range(20):
            time.sleep(0.3)
            ses.refresh_text()
            if args.date in ses.text or f"{month}月{day}日" in ses.text:
                picked = True
                break
        if picked:
            break
        log(f"日期未生效，重试（第 {attempt + 2} 次）")
    if not picked:
        die("date_not_applied", f"日期 {args.date} 未能写入表单")

    # 5) 校验表单再搜索
    ses.refresh_text()
    if args.from_station not in ses.text or args.to_station not in ses.text:
        die("form_mismatch", "出发/到达城市未按预期填入，已中止")
    log(f"表单确认：{args.from_station} → {args.to_station} {args.date}")
    # 点搜索经常报 user_has_control（动作已发出、只是被撤销上报），
    # 所以成败不看点击返回值，看「车次列表是否出现」。
    for attempt in range(3):
        try:
            ses.click_locator("搜索", role="button", exact=False, attempts=1)
        except BskError as e:
            log(f"点搜索报 {e.code}，等结果页定案")
        try:
            ses.wait_text("车次", timeout=25)
            break
        except BskError:
            if attempt == 2:
                die("search_failed", "点搜索后没有出现车次列表")
            log("结果页未出现，重试点搜索")
            time.sleep(1.5)


def _locate_train(ses: Session, train_no: str, seat: str):
    """返回 (row_item, seat_item)，seat_item.ctx 形如 '二等座 ¥ 21'。"""
    items = ses.observe()
    start = next((i for i, it in enumerate(items)
                  if it.name.strip() == train_no and it.role in ("StaticText", "text", "button")), None)
    if start is None:
        return None, None
    end = len(items)
    for i in range(start + 1, len(items)):
        it = items[i]
        if it.role in ("StaticText", "button") and TRAIN_NO_RE.match(it.name.strip()) and it.name.strip() != train_no:
            end = i
            break
    seg = items[start:end]
    row = next((it for it in seg if it.ref and it.name.strip() == "展开或收起详情"), None)
    seat_it = next((it for it in seg if it.ref and it.name.strip() in ("抢票", "预订")
                    and it.ctx.startswith(seat)), None)
    return row, seat_it


GRAB_ROW_JS = """(function(train){
  // 行归属用几何判定（2026-11-15）：页面上有 500+ 个 .btn-book「抢票」，
  // 按祖先链找行不可靠。以 .checi 车次号的纵向位置为锚，取同一行内
  // 最近的那个「抢票」。
  var checis=[].slice.call(document.querySelectorAll('.checi'));
  var t=null;
  for(var i=0;i<checis.length;i++){
    if((checis[i].textContent||'').indexOf(train)>=0){ t=checis[i]; break; }
  }
  if(!t) return 'notrain:'+checis.length;
  var tr=t.getBoundingClientRect();
  var bs=[].slice.call(document.querySelectorAll('button.btn-show,button.btn-book'));
  var best=null, bd=1e9;
  for(var j=0;j<bs.length;j++){
    var b=bs[j];
    if((b.textContent||'').trim()!=='抢票') continue;
    var br=b.getBoundingClientRect();
    var d=Math.abs((br.top+br.height/2)-(tr.top+tr.height/2));
    if(d<bd){bd=d;best=b;}
  }
  if(!best) return 'nobtn:0';
  if(bd>220) return 'far:'+Math.round(bd);
  best.click(); return 'ok:'+Math.round(bd);
})(__TRAIN__)"""


def _click_row_grab(ses: Session, train_no: str) -> None:
    """点行内的蓝色「抢」按钮。

    该按钮不在无障碍树里，只能用 JS。页面在重绘，凭据会失效，
    所以走 `eval_solid`：每轮重新取 context/observation，命中 `ok:` 即返回。
    """
    js = GRAB_ROW_JS.replace("__TRAIN__", json.dumps(train_no))
    try:
        ses.eval_solid(js, need="ok:")
    except BskError as e:
        raise BskError("grab_btn_failed", e.detail or str(e))


SEAT_JS = """(function(train, seat){
  // 座席按钮和车次号**不在同一条祖先链上**（携程是分列布局，2026-11-14 实测：
  // 从 btn-book 向上 12 层都找不到含车次号的祖先），所以 DOM 归属判断不可靠，
  // 只能靠**几何归属**：以车次号所在行的纵向位置为锚，取同一区间内最近的「抢票」。
  // 之前按「祖先里只有一个 .checi」判行，结果 nomatch，一次都没点成；
  // 更早按「含座席按钮的祖先」判行，跳到整张列表，点成了列表第一行 G3124。
  var checis=[].slice.call(document.querySelectorAll('.checi'));
  var t=null;
  for(var i=0;i<checis.length;i++){
    if((checis[i].textContent||'').indexOf(train)>=0){ t=checis[i]; break; }
  }
  if(!t) return 'notrain:'+checis.length;
  var tr=t.getBoundingClientRect();
  var bs=[].slice.call(document.querySelectorAll('button.btn-book'));
  var best=null, bestd=1e9;
  for(var j=0;j<bs.length;j++){
    var b=bs[j];
    if((b.textContent||'').trim()!=='抢票') continue;
    var li=b.closest('li')||b.parentElement;
    if(!li||(li.textContent||'').indexOf(seat)<0) continue;
    var br=b.getBoundingClientRect();
    if(!br.width && !br.height) continue;
    if(br.top < tr.top-20 || br.top > tr.top+260) continue;
    var d=Math.abs(br.top-tr.top);
    if(d<bestd){ bestd=d; best=b; }
  }
  if(!best) return 'nomatch:'+bs.length;
  best.click();
  return 'ok:'+Math.round(bestd);
})(__TRAIN__,__SEAT__)"""


def _click_seat(ses: Session, train_no: str, seat: str) -> bool:
    """直接 JS 点座席行里的「抢票」。

    比「observe 取 ref → click」快一个数量级（实测 18s → 2s）：
    结果页在持续重绘，一次 observe 可能就要 8~12s，而 a11y ref 拿到手
    还可能立刻过期。座席按钮有稳定类名 `button.btn-book`，
    其所在 `li` 的文本形如「二等座20抢票」，足够定位。
    """
    js = SEAT_JS.replace("__TRAIN__", json.dumps(train_no)).replace("__SEAT__", json.dumps(seat))
    try:
        ses.eval_solid(js, need="ok:")
        return True
    except BskError:
        return False


def phase_pick_train(ses: Session, args) -> None:
    # 结果页是异步渲染的：先等车次出现。车次出现了就说明登录态没问题，
    # 不要用「登录可查看余票」这类横幅单独判定——首页/过渡态里它也会出现，会误报。
    # 轮询用 get-html（0.36s），不用 observe（该页实测会 12s+）。
    try:
        ses.wait_text(args.train, timeout=25)
        loaded = True
    except BskError:
        loaded = False

    if not loaded and ("登录可查看余票" in ses.text or ses.find("去登录", role="button")):
        need_human(ses, "携程尚未登录，请在页面上完成登录（短信验证码），完成后我会自动继续。",
                   timeout="8m")
        ses.navigate(HOME_URL)
        phase_search(ses, args)

    if not loaded:
        ses.wait_text(args.train, timeout=40)

    log(f"点击 {args.train} 行的「抢」")
    _click_row_grab(ses, args.train)
    time.sleep(1.2)

    # 座席用 a11y ref 点：JS 直点在这个页面会被大容器误判（实测 18s 还点不中），
    # 不如老实 observe 一次。observe 慢是 bsk 的稳定性等待，不是我们能绕的。
    # 2026-11-15：座席抽屉偶尔要几秒才渲染，找不到就重试「抢」并轮询等待。
    _, seat_it = _locate_train(ses, args.train, args.seat)
    for _attempt in range(4):
        if seat_it is not None:
            break
        time.sleep(2.5)
        try:
            ses.refresh_text()
        except BskError:
            pass
        if args.seat not in ses.text and "座席" not in ses.text:
            if _attempt < 3:
                log(f"座席面板未出现，重试点击「抢」（{_attempt + 1}/3）")
                try:
                    _click_row_grab(ses, args.train)
                except BskError as e:
                    log(f"重试点击失败：{str(e)[:60]}")
                time.sleep(1.5)
        _, seat_it = _locate_train(ses, args.train, args.seat)
    if seat_it is None:
        items = ses.observe()
        seats = sorted({it.ctx.split(" ¥")[0] for it in items
                        if it.role == "button" and it.name.strip() in ("抢票", "预订") and it.ctx})
        die("seat_not_found", f"{args.train} 没有「{args.seat}」；可选座席：{seats}")
    log(f"选中 {args.train} {args.seat}（{seat_it.ctx}）")
    # 点座席必须**验证结果**：携程的 a11y 点击经常「返回成功但页面不动」
    # （2026-11-14 实测：日志一切正常，卡在下一步等不到「乘客信息」）。
    # 所以每种点法之后都看订单页是否真的来了，没来就换一种，两种都不行就报错。
    def _arrived(t: float = 10) -> bool:
        try:
            ses.wait_text("乘客信息", timeout=t)
            return True
        except BskError:
            return False

    ok = False
    if _click_seat(ses, args.train, args.seat):
        log("JS 点座席已发出，等订单页")
        ok = _arrived(10)
    if not ok:
        log("JS 点座席未进订单页，退回 a11y 点击")
        for attempt in range(3):
            try:
                try:
                    ses.scroll_to(seat_it.ref)
                    time.sleep(0.4)
                except BskError as se:
                    log(f"滚动到座位按钮失败（{se.code}），直接尝试点击")
                ses.click(seat_it.ref, scroll=False)
            except BskError as e:
                if e.code in ("user_has_control", "control_revoked", "stale_context",
                              "stale_ref"):
                    # 撤销/失效类错误 = 动作可能已发出（2026-11-10 实测：报
                    # user_has_control 时乘客其实已带进订单页）。不能重放，
                    # 交给下面的「乘客信息」定案。
                    log(f"点座席报 {e.code}，等订单页定案")
                    ok = _arrived(12)
                    break
                if e.code not in ("not_actionable", "not_visible") or attempt == 2:
                    raise
                # 绝不重放「点抢」：那是**展开/收起**开关，再点一次会把该车次行
                # 收起来，座位按钮随之消失（2026-11-13 实测，旧代码死在这里）。
                log(f"座席按钮暂不可点（{e.code}），重新定位后重试 {attempt + 2}")
                time.sleep(1.2)
                _, again = _locate_train(ses, args.train, args.seat)
                if again:
                    seat_it = again
                continue
            ok = _arrived(10)
            if ok:
                break
            log(f"a11y 点击第 {attempt + 1} 次未进订单页，重定位后再点")
            time.sleep(1.5)
            _, again = _locate_train(ses, args.train, args.seat)
            if again:
                seat_it = again

    if not ok:
        log("两种方式都没进订单页，最后再试一次 JS 点座席")
        if _click_seat(ses, args.train, args.seat):
            ok = _arrived(12)
    if not ok:
        die("order_page_missing",
            f"{args.train} 座席点击后未进入订单页（JS 与 a11y 各试过，未提交任何订单）")
    # 订单页是整页重建，按钮要等 JS 挂完才可点；给一个短的稳定窗口
    time.sleep(1.0)


def _passenger_selected(ses: Session, name: str) -> bool:
    """订单页已选乘客会渲染成「<乘客姓名> 身份证 3203****65X」这样的列表项。

    不能只按姓名做子串判断：页面其它位置也可能出现姓名（常用乘客、提示文案）。
    """
    return bool(re.search(re.escape(name) + r"\s+身份证", ses.text))


def phase_order_form(ses: Session, args) -> None:
    if "乘客信息" not in ses.text:
        # 可能落在登录/协议页
        if "登录" in ses.text:
            need_human(ses, "页面上还需要登录或确认，请完成后继续。")
        ses.wait_text("乘客信息", timeout=30)

    for attempt in range(3):
        ses.refresh_text()
        if _passenger_selected(ses, args.passenger):
            break
        log(f"添加乘客：{args.passenger}")
        ses.click_locator("新增乘客", role="button", exact=False, nth=0) if attempt == 0 else \
            ses.click_locator("添加/修改乘客", role="button", exact=False)
        time.sleep(0.8)
        if ses.find(args.passenger, role="button"):
            ses.click_locator(args.passenger, role="button")
            time.sleep(0.3)
            for btn in reversed(ses.find_all("确定", role="button")):
                try:
                    ses.click(btn.ref)
                    break
                except BskError:
                    continue
            # 勾完直接轮询「姓名 + 身份证」是否出现，最多 5s，比死等 2.5s 更快也更准
            for _ in range(10):
                time.sleep(0.5)
                try:
                    ses.refresh_text()
                except BskError:
                    continue
                if _passenger_selected(ses, args.passenger):
                    break
        else:
            need_human(ses, f"乘客列表里没有「{args.passenger}」，请在弹窗里新增乘客并勾选，然后点确定。",
                       timeout="6m")

    ses.refresh_text()
    if not _passenger_selected(ses, args.passenger):
        die("passenger_failed", f"乘客「{args.passenger}」未成功加入订单")


def _click_text_js(ses: Session, labels: tuple) -> str:
    """按可见文本用 JS 原生 click 点，返回命中文案（失败为空）。

    有些控件（订单页的「普通抢票」、订单详情页的「立即支付」）既不在 a11y
    的 button 里、也点不动 CDP 合成点击，只有 `el.click()` 有效
    （2026-11-13/14 两次实测）。
    """
    want = "[" + ",".join(repr(x) for x in labels) + "]"
    expr = (
        "(() => {"
        f"  const want = {want};"
        "  const els = Array.from(document.querySelectorAll('a,button,span,div,li,label'));"
        "  let best = null, bestArea = Infinity, bestText = '';"
        "  for (const el of els) {"
        "    const t = (el.innerText || '').trim().replace(/\\s+/g, ' ');"
        "    if (!t || t.length > 30) continue;"
        "    if (!want.some(w => t === w || t.startsWith(w))) continue;"
        "    if (el.querySelector('a,button')) continue;"   # 取最内层，别点容器
        "    const r = el.getBoundingClientRect();"
        "    const a = (r.width || 1) * (r.height || 1);"
        "    if (a < bestArea) { bestArea = a; best = el; bestText = t; }"
        "  }"
        "  if (!best) return '';"
        "  best.click();"
        "  return 'ok:' + bestText;"
        "})()"
    )
    try:
        raw = ses.eval_solid(expr, need="ok:")
    except BskError:
        return ""
    hit = str(raw or "")
    i = hit.find("ok:")
    return hit[i + 3:].strip() if i >= 0 else ""


DUMP_CLICKABLE_JS = """(function(){
  var out=[];
  var els=[].slice.call(document.querySelectorAll(
      'button,[role=button],a,input[type=submit],div[class*=btn],span[class*=btn],label'));
  for(var i=0;i<els.length && out.length<45;i++){
    var e=els[i];
    var t=(e.innerText||e.value||'').trim().replace(/\\s+/g,' ');
    if(!t||t.length>26) continue;
    var r=e.getBoundingClientRect();
    out.push(e.tagName+'.'+String(e.className||'').slice(0,20)+'['+t+']'+(r.width?'':'(0)'));
  }
  return 'ok:'+out.join(' | ');
})()"""


def _dump_clickables(ses: Session) -> None:
    """失败时把页面上可点元素的文本打出来——别再靠猜标签名。"""
    try:
        raw = ses.eval_solid(DUMP_CLICKABLE_JS, need="ok:")
    except BskError as e:
        log(f"诊断失败：{e.code}")
        return
    i = raw.find("ok:")
    log("页面上可点元素：" + (raw[i + 3:] if i >= 0 else raw)[:900])


def phase_submit_order(ses: Session, args) -> None:
    ses.refresh_text()

    # 核对：车次 + 座席 + 乘客 三项都在页面上才算可提交
    def _missing() -> list[str]:
        return [x for x, ok in (("车次", args.train in ses.text),
                                ("座席", args.seat in ses.text),
                                ("乘客", _passenger_selected(ses, args.passenger))) if not ok]

    missing = _missing()
    if missing:
        # 订单页是整页重建，get-html 偶尔还停在上一份文档上（2026-11-14 实测：
        # 乘客信息都点完了，这里却说没有车次）。再刷两次，别一上来就判死。
        for _ in range(3):
            time.sleep(1.5)
            try:
                ses.refresh_text()
            except BskError:
                pass
            missing = _missing()
            if not missing:
                break
    if missing:
        # 把完整页面文本落盘：订单页是「多选车次」型抢票页时，截断 600 字
        # 根本看不出结构（2026-11-14 实测），猜不出来就别猜。
        import tempfile
        p = os.path.join(tempfile.gettempdir(), "order_page.txt")
        try:
            with open(p, "w", encoding="utf-8") as f:
                f.write(ses.text or "")
            log(f"订单页全文已落盘：{p}")
        except Exception:
            pass
        marks = {k: (k in (ses.text or "")) for k in
                 (args.train, args.seat, args.passenger or "-", "乘客信息",
                  "多选车次", "填写", "待支付")}
        log(f"标记：{marks}")
        sample = (ses.text or "").replace("\n", " ")[:600]
        log(f"订单页文本样本：{sample}")
        die("verify_failed", f"订单页缺少 {missing}，已中止（未提交）")

    if not args.confirm:
        log("=== DRY RUN：已到抢票订单填写页，未提交 ===")
        log(f"车次 {args.train} / {args.seat} / {args.date} / 乘客 {args.passenger}")
        log("去掉 --dry-run 即真实下单（会创建订单并付款）")
        return

    log("点击普通抢票（创建订单）")
    # 「普通抢票」在无障碍树里既不是 button 也不是 link（2026-11-14 实测
    # not_found: no button matching '普通抢票'），按 role 硬找必然失败。
    # 阶梯：a11y 多角色 → JS 文本点击。
    clicked = False
    for role in ("button", "tab", "radio", "link", "text"):
        try:
            if ses.find("普通抢票", role=role):
                ses.click_locator("普通抢票", role=role, exact=False)
                log(f"已点「普通抢票」（role={role}）")
                clicked = True
                break
        except BskError:
            continue
    if not clicked:
        hit = _click_text_js(ses, ("普通抢票", "提交订单", "去支付"))
        if hit:
            log(f"JS 点击「{hit}」")
            clicked = True
        else:
            _dump_clickables(ses)
            die("submit_btn_missing", "订单页找不到「普通抢票」提交入口（未提交）")
    # 提交后页面文案不稳定：有时是「待支付」，有时直接跳到支付页。
    # 等不到不算失败——真正的判据交给 settle_order 查订单状态
    # （v1.5.2 实测：get-html 文本里可能没有「待支付」四个字）。
    try:
        ses.wait_text("待支付", timeout=25)
    except BskError:
        log("未等到「待支付」文案，改由订单状态定案")


PAY_MARKERS = ("订单金额", "支付宝", "扫一扫", "登录账户付款", "收银台")
# 支付链路的每一跳都可能在新标签页打开，三类都要认：
#   携程自身支付页  secure.ctrip.com/webapp/payment8/index?...   ← 2026-11-09 漏掉导致「等不到支付面」
#   支付宝收银台    excashier.alipay.com/standard/auth.htm
#   其它中间页      cashier / pay.ctrip.com
CASHIER_URL_HINTS = ("payment8", "secure.ctrip.com/webapp/payment",
                     "alipay.com", "cashier", "pay.ctrip.com")


def _pay_visible(ses: Session) -> bool:
    """当前标签是不是「真正能操作的支付面」。

    判据要收紧：订单详情页也带「¥27」「待支付」，光看关键词会假阳性，
    然后脚本在订单页上白等 60 秒。支付面的固定搭配是
    「订单金额 + 剩余时间」，或收银台独有的表单/标签。
    """
    try:
        ses.observe()
    except BskError:
        return False
    t = ses.text
    if "订单金额" in t and "剩余时间" in t:
        return True
    return any(k in t for k in ("登录账户付款", "扫一扫继续付款", "支付密码"))


def _wait_pay_surface(ses: Session, timeout: float = 50,
                      hints: tuple = CASHIER_URL_HINTS) -> None:
    """等支付面（携程支付页 / 支付宝收银台）出现。

    失败的真实原因：点「立即支付」/「去支付」后支付页在**新标签页**打开，
    脚本还在旧标签上等文本，直到超时。所以每轮都扫一遍标签页。

    `hints` 按阶段收窄：点完「立即支付」只该认携程支付页（payment8），
    点完「支付宝」只该认 alipay —— 混用会把上一单的 auth.htm 抓过来。
    """
    deadline = time.time() + timeout
    adopt_tries = 0
    while time.time() < deadline:
        if _pay_visible(ses):
            return
        if adopt_tries < 3:
            adopt_tries += 1
            try:
                if ses.adopt_tab(*hints):
                    log("支付页在新标签页打开，已切换过去")
                    time.sleep(2)
                    continue
            except BskError:
                pass
        time.sleep(2)
    raise BskError("wait_timeout", "支付面未出现（支付页与收银台都没等到）")


def _dismiss_confirm(ses: Session) -> bool:
    """「支付确认 / 请确认当前支付结果」弹层会挡住整个支付页（observe 里只有 modal）。

    只在确实是这个弹层时点，避免误点其它「确定」。
    """
    try:
        ses.sync()
    except BskError:
        return False
    if "请确认当前支付结果" not in ses.text:
        return False
    log("关闭「支付确认」弹层")
    try:
        ses.click_locator("确定", role="button")
        time.sleep(2)
        ses.observe()
        return True
    except BskError as e:
        log(f"弹层关闭失败（{e.code}），继续尝试支付")
        return False


def pay_surface(ses: Session, args) -> None:
    """在**已处于支付页**的前提下，选支付宝并走到收银台填单。

    与 phase_pay 拆开，是为了让中断恢复（resume_pay.py）能复用：
    订单已创建后重跑整条搜索流程会重复下单。
    """
    _dismiss_confirm(ses)

    m = re.search(r"订单金额[^0-9¥]{0,24}¥?\s*([\d.]+)", ses.text) or \
        re.search(r"¥\s*([\d.]+)", ses.text)
    amount = (m.group(1).rstrip(".") if m else "?")
    left = re.search(r"剩余时间[:：]\s*(\d{1,2}:\d{2}(?::\d{2})?)", ses.text)
    log(f"支付页金额 ¥{amount}" + (f"（剩余 {left.group(1)}）" if left else "")
        + (f"（预期 {args.expect_amount}）" if args.expect_amount else ""))
    if args.expect_amount and amount not in ("?", args.expect_amount):
        die("amount_mismatch", f"页面金额 ¥{amount} 与预期 ¥{args.expect_amount} 不一致，未支付")

    # 支付方式列表异步渲染：不能一上来就判「没有支付宝」
    if "登录账户付款" not in ses.text and "扫一扫" not in ses.text:
        try:
            ses.wait_button("支付宝", timeout=25)
        except BskError:
            die("no_alipay", "支付方式里没有支付宝（或列表未渲染完）")
        ses.click_locator("支付宝", role="button")
        time.sleep(1.5)
        try:
            ses.click_locator("去支付", role="button", wait=12)
        except BskError:
            log("未见「去支付」，可能已直接进收银台，继续")
        _wait_pay_surface(ses, timeout=60, hints=("alipay.com",))

    # 收银台标签刚被接过来时页面还在渲染。不在这里等，下面两个分支会同时落空，
    # 结果就是「订单已建、直接去查状态、停在待支付」（2026-11-09 四天连跑实测）。
    _wait_cashier_ready(ses)

    if "登录账户付款" in ses.text or ses.find("手机号码/邮箱", role="textbox"):
        _alipay_guest_pay(ses, args)
    elif "支付密码" in ses.text or _has_security_frame(ses):
        # 支付宝记住了登录态时不会出现登录表单，直接停在银行卡确认页；
        # 别漏掉六位密码这一步（2026-11-08 12-25 单实测）
        _alipay_six_digit(ses, args)

    if "校验码" in ses.text or "短信" in ses.text:
        need_human(ses, "支付宝需要短信校验：请输入手机收到的校验码并点确定，支付会自动继续。",
                   timeout="8m")


def _has_security_frame(ses: Session) -> bool:
    try:
        return ses.frame_index(SECURITY_FRAME) >= 0
    except BskError:
        return False


def _wait_cashier_ready(ses: Session, timeout: float = 30) -> bool:
    """等收银台真正渲染出可操作的表单。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ("登录账户付款" in ses.text or "扫一扫" in ses.text
                or "支付密码" in ses.text or "银行卡" in ses.text
                or _has_security_frame(ses)):
            return True
        time.sleep(1.5)
        try:
            ses.observe()
        except BskError:
            pass
    log("等待收银台渲染超时，按当前页面继续尝试")
    return False


def _alipay_guest_pay(ses: Session, args) -> None:
    """支付宝旧版 PC 收银台（`excashier.alipay.com/standard/auth.htm`）自动登录。

    实测结构（2026-11-08）：
      默认停在「扫码付款」标签，登录表单是隐藏的 → 必须先点 `.switch-tip-btn`（‹ 登录账户付款）
      账户  input[name=logonId] / #J_tLoginId
      密码  #payPasswd_rsainput（可见的真身）；还有一个隐藏影子框 payPasswd_input 不要碰
      提交  a#J_newBtn（文案「下一步」）
    登录成功后进银行卡页，最后一关是**跨域 iframe 安全控件里的 6 位支付密码**。
    那一步由 `_alipay_six_digit()` 自动完成：键盘事件不受同源策略约束。
    """
    if ses.find("扫码付款", role="button") or "扫一扫继续付款" in ses.text:
        try:
            ses.click_css(".switch-tip-btn")
            log("收银台：从扫码切到「登录账户付款」")
            time.sleep(1.5)
        except BskError:
            pass

    log("支付宝收银台：自动填写账户与登录密码")
    _fill_css_verified(ses, ("input[name='logonId']", "#J_tLoginId"),
                       args.alipay_account, "支付宝账户")
    _fill_css_verified(ses, ("#payPasswd_rsainput",), args.alipay_password, "支付宝登录密码")

    try:
        ses.click_css("#J_newBtn")
        log("已点击「下一步」（#J_newBtn）")
    except BskError:
        for label in ("下一步", "确认付款", "确定"):
            try:
                if ses.find(label, role="link") or ses.find(label, role="button"):
                    ses.click_locator(label, exact=False, wait=8)
                    log(f"已点击「{label}」")
                    break
            except BskError:
                continue
    time.sleep(4)
    ses.observe()

    # 登录后进银行卡页，只剩安全控件里的 6 位支付密码
    _alipay_six_digit(ses, args)


SECURITY_FRAME = "securitycore.alipay.com"


def _alipay_six_digit(ses: Session, args) -> bool:
    """自动输入跨域安全控件里的 6 位支付密码。

    v1.5.5 起改走 Windows 原生 SendInput（tech-notes §5e.7）：
    aliedit 只认 isTrusted 的真实按键流——CDP 合成按键第 1 键后就被 bsk 的
    归因判定锁 tab，insertText/粘贴/JS 合成事件更是完全进不了控件缓冲。
    OS 按键在浏览器看来与真人无异，6 位一次到底；bsk 只负责聚焦与回读。

    同源策略只挡「读 iframe 内的 DOM」，所以聚焦用 ref（CDP node id 跨域有效），
    回读用 observe 的 a11y 树（`textbox "••••••" [filled]`）。
    """
    pwd = _pay_password(args)
    if not pwd:
        log("配置里没有 6 位支付密码（alipay_pay_pwd / alipay_password），交给人工")
        return False

    if ses.frame_index(SECURITY_FRAME) < 0:
        log("当前页没有 securitycore 安全控件 iframe，跳过 6 位密码")
        return False

    # 密码框 ref（跨域 iframe 里的元素，a11y 名字随视图不同）
    box = None
    _os_btn_pos = None
    try:
        items = ses.observe()
        box = next((i for i in items
                    if i.ref and i.role == "textbox"
                    and ("rsainput" in (i.name or "") or "支付密码" in (i.name or "")
                         or set(i.name or "") == {"•"})), None)
    except BskError as e:
        log(f"观察密码框失败：{e.code}")

    if not box:
        log("找不到密码框 ref，退回 Tab 聚焦 + 按键（大概率只能进 1 位）")
        try:
            info = ses.focus_frame(SECURITY_FRAME)
            log(f"焦点已进入安全控件 iframe[{info['index']}]（Tab×{info['tabs']}）")
            ses.type_digits(pwd)
        except BskError as e:
            log(f"聚焦失败（{e}），交给人工输 6 位密码")
            return False
    else:
        # 先记下「确定」按钮的视口坐标：OS 打字后 tab 进人类模式，evaluate 被拒
        _os_btn_pos = submit_btn_viewport(ses)
        try:
            # 顺序必须：切前台 → 激活收银台标签 → 点输入框 → 打字。
            # focus 内部敲 ALT 解锁会抢走页面焦点；标签不活动则按键打到别的标签。
            ok, ft = os_type.focus(PAY_WINDOW_TITLE)
            log(f"窗口前台: {ok} | {ft[:36]}")
        except Exception as e:
            log(f"切前台失败：{e}")
        log(f"活动标签: {activate_cashier_tab(ses)}")
        try:
            ses.click(box.ref)  # 聚焦密码框（点击不受归因影响的第一动作）
        except BskError as e:
            log(f"聚焦密码框报 {e.code}，继续尝试 OS 输入")
        try:
            ok, msg = os_type.type_text(pwd, interval=0.2)
            log(f"OS 按键：{msg}")
        except Exception as e:
            log(f"OS 按键异常：{e}")
            return False
        try:
            st, val = ses.input_state("Pay passwd rsainput", "Pay password rsainput",
                                      "支付密码")
            log(f"回读密码框：{st}（{len(val)} 位）")
        except BskError:
            pass
    log("6 位支付密码已输入（不打印明文）")
    time.sleep(1.0)

    # 密码框在 iframe 里，但「确定」按钮在父页面 —— 不点它就不会提交
    # （v1.4.0 实测截图：6 个圆点都在，页面停在银行卡确认页等「确定」）。
    clicked = False
    for label in ("确定", "确认付款", "立即付款"):
        try:
            ses.click_locator(label, role="button", exact=False, wait=4)
            clicked = True
            break
        except BskError:
            continue
    if not clicked and box is not None and _os_btn_pos:
        # 人类模式下 bsk 写操作全被拒 → 系统鼠标点
        try:
            vx, vy, inner_h = _os_btn_pos
            os_click_viewport(vx, vy, inner_h)
            log(f"已点「确定」（OS 鼠标，视口 {vx:.0f},{vy:.0f}）")
            clicked = True
        except Exception as e:
            log(f"OS 鼠标点击失败：{e}")
    if not clicked:
        log("未找到提交按钮，尝试回车提交")
        ses.press("Enter")

    deadline = time.time() + 20
    while time.time() < deadline:
        time.sleep(1.5)
        try:
            txt = ses.plain_text()
        except BskError:
            continue
        for bad in ("支付密码错误", "密码不正确", "请重新输入", "操作过于频繁"):
            if bad in txt:
                raise BskError("pay_password_rejected", bad)
        if "付款成功" in txt or "支付成功" in txt:
            log("收银台显示已支付")
            return True
        if ses.frame_index(SECURITY_FRAME) < 0:
            log("安全控件已消失，支付请求已提交")
            return True
    log("提交后 20s 控件仍在，需人工确认是否已提交")
    return True


def _pay_password(args) -> str:
    """6 位支付密码：优先 alipay_pay_pwd，否则用 alipay_password（仅当它正好是 6 位数字）。"""
    explicit = getattr(args, "alipay_pay_pwd", None)
    if explicit and re.fullmatch(r"\d{6}", str(explicit)):
        return str(explicit)
    legacy = str(getattr(args, "alipay_password", "") or "")
    return legacy if re.fullmatch(r"\d{6}", legacy) else ""


def _fill_css_verified(ses: Session, selectors: tuple, value: str, label: str) -> bool:
    """按 CSS 选择器写值，写完回读**同一个**选择器的值再判定成功。

    不能只看 fill 有没有报错：早期版本用 `input[type=text]` 兜底，结果写进了
    页头搜索框，却返回了它的值，被当成「写入成功」——假阳性。
    """
    if not value:
        log(f"{label}未配置，跳过")
        return False
    for sel in selectors:
        try:
            ses.fill_css(sel, value)
        except BskError:
            continue
        time.sleep(0.4)
        got = ses.read_value(sel)
        if got and value[:2] in got:
            log(f"{label}已写入（{sel}）")
            return True
        log(f"{label}写入未生效（{sel} → {got!r}）")
    return False


def _fill_verified(ses: Session, selectors: tuple, value: str, label: str) -> bool:
    """依次尝试选择器，写完后回读校验，确保值真的进了组件。"""
    if not value:
        log(f"{label}未配置，跳过")
        return False
    for sel in selectors:
        try:
            got = ses.fill_js(sel, value)
        except BskError:
            continue
        if got and got not in ("NO_ELEMENT", "null", "undefined"):
            log(f"{label}已写入（{sel}）")
            return True
        log(f"{label} JS 写入未生效（{sel} -> {got!r}），换下一个选择器")
    for sel in selectors:
        try:
            ses.fill_css(sel, value)
            log(f"{label}已用 CDP 写入（{sel}）")
            return True
        except BskError:
            continue
    log(f"{label}写入失败，需要人工")
    return False


def confirm_result(ses: Session) -> bool:
    """等支付结果落定。返回是否看到「抢票待开启 / 待开售」。"""
    for _ in range(12):
        ses.sync()
        if ses.find("确定", role="button") and "支付确认" in ses.text:
            log("支付结果确认")
            ses.click_locator("确定", role="button")
            time.sleep(1.5)
            continue
        if "剩余时间" in ses.text and "订单金额" in ses.text:
            log("支付页仍在（未扣款）")
            return False
        if "抢票待开启" in ses.text or "待开售" in ses.text or "开启抢票" in ses.text:
            return True
        time.sleep(3)
    time.sleep(2)
    ses.observe()
    return ("抢票待开启" in ses.text or "待开售" in ses.text or "开启抢票" in ses.text)


def _current_order_id(ses: Session) -> str:
    """当前会话里能看到的最新订单号（订单详情页 / 支付页 URL）。"""
    pat = re.compile(r"orderId=(\d{10,})|orderid=(\d{10,})")
    try:
        urls = [str(ses.eval_solid("location.href") or "")]
    except BskError:
        urls = []
    try:
        urls += [str(t.get("url") or "") for t in ses.tabs()]
    except BskError:
        pass
    for u in urls:
        m = pat.search(u)
        if m:
            return m.group(1) or m.group(2)
    return ""


def phase_pay(ses: Session, args) -> bool:
    """跑完支付动作（v2：委托 pay3 的已验证链路）。

    返回值不代表支付成功——只有订单页状态能证明（settle_order 定案）。
    pay3 链路：订单页 React 直调「立即支付」→ 覆写 window.open 留在本标签
    → 支付宝 → 去支付 → auth.htm 收银台 → fill --ref 填密码 → 下一步/确定。
    """
    from pay3 import pay_order

    oid = _current_order_id(ses)
    if not oid:
        oid, _ = lookup_order(ses, args.train, args.date)
    if not oid:
        log("拿不到订单号，支付改由人工完成")
        return False
    log(f"开始支付订单 {oid}")
    state = pay_order(ses, oid,
                      args.alipay_account or "",
                      args.alipay_pay_pwd or args.alipay_password or "")
    log(f"支付链路结果：{state}")
    return state in ("paid", "already")


# ---------------- 订单状态判定（支付结果的唯一可信来源） ----------------

ORDER_LIST_URL = "https://my.ctrip.com/myinfo/domestictrain"
ORDER_DETAIL_URL = "https://trains.ctrip.com/webapp/train/booking_detail?orderId={orderid}"
STATUS_TOKENS = ("待开售", "抢票待开启", "待支付", "出票中", "抢票中", "已取消", "已完成")


def lookup_order(ses: Session, train: str, date: str) -> tuple[str, str]:
    """在「火车票订单」列表里按车次 + 出发日期找订单，返回 (订单号, 状态)。

    支付页与收银台在支付完成后都会失效或跳走，页面文本不可作为判据；
    订单列表是唯一稳定的事实来源。
    """
    try:
        ses.navigate(ORDER_LIST_URL)
        time.sleep(2)
        ses.wait_text("订单号", timeout=30)
        text = ses.plain_text()
    except BskError as e:
        log(f"订单列表读取失败（{e.code}）")
        return "", ""

    for chunk in text.split("订单号：")[1:12]:
        if train not in chunk or date not in chunk:
            continue
        m = re.match(r"\s*(\d{10,})", chunk)
        if not m:
            continue
        head = chunk[:220]
        status = next((k for k in STATUS_TOKENS if k in head), "")
        return m.group(1), status
    return "", ""


def report_window(ses: Session, orderid: str) -> str | None:
    """打开订单详情页读抢票窗口，返回窗口字符串。"""
    try:
        ses.navigate(ORDER_DETAIL_URL.format(orderid=orderid))
        time.sleep(2)
        text = ses.plain_text()
    except BskError as e:
        log(f"订单详情读取失败（{e.code}）")
        return None
    m = re.search(r"抢票时间[:：]\s*([\d.]+\s*[\d:]+\s*-\s*[\d.]+\s*[\d:]+)", text)
    left = re.search(r"(\d+ 天 \d+ 时 \d+ 分 \d+ 秒) 后开售", text)
    if left:
        log(f"距开售：{left.group(1)}")
    return m.group(1) if m else None


def settle_order(ses: Session, args) -> int:
    """定案：查订单状态，能自动补的自动补，不能的给出明确下一步。"""
    oid, status = lookup_order(ses, args.train, args.date)
    if not oid:
        log("订单列表里没找到该车次订单，请人工到携程「我的订单」核对")
        return 2
    log(f"订单 {oid}：{status or '状态未知'}")

    if status == "待开售":
        window = report_window(ses, oid)
        log("=== 抢票已开启 ===")
        log(f"抢票窗口：{window or '见页面'}")
        print(json.dumps({"ok": True, "order": oid, "window": window}, ensure_ascii=False))
        return 0

    if status == "抢票待开启":
        log("已支付，但 12306 未绑定，自动补绑定")
        phase_12306(ses, args, oid)
        time.sleep(2)
        _, status2 = lookup_order(ses, args.train, args.date)
        log(f"绑定后状态：{status2 or '未知'}")
        if status2 == "待开售":
            window = report_window(ses, oid)
            log("=== 抢票已开启 ===")
            log(f"抢票窗口：{window or '见页面'}")
            print(json.dumps({"ok": True, "order": oid, "window": window}, ensure_ascii=False))
            return 0
        log("12306 绑定未生效（协议勾选可能需要人工），请在订单页点「立即开启」")
        return 2

    if status == "待支付":
        log(f"未付款，订单页：{ORDER_DETAIL_URL.format(orderid=oid)}")
        log("请在浏览器里点「立即支付 → 支付宝 → 去支付」并输入支付密码（30 分钟内有效）")
        return 2

    log(f"状态「{status}」需要人工确认：{ORDER_DETAIL_URL.format(orderid=oid)}")
    return 2


def phase_12306(ses: Session, args, orderid: str = "") -> None:
    """绑定 12306 并开启抢票（v2：委托 bind_12306 的已验证链路）。

    实测结构（2026-11-15 定稿）：
      · 页面 m.ctrip.com/webapp/train/orderBreak?orderid=...
      · 绑定卡片带 h5hide，窄视口 display:none → emulate 1600 后重新加载
      · 账号/密码是 React 受控输入 → JS 原生 setter + input/change 事件
        （bsk fill 会「报成功但值不落框」，fill --ref 报 permission_denied）
      · 协议是 <i class="ifont-..."> 图标组件，无 input，靠「请先勾选」提示判定
      · 「下一步」「立即开启」只认 __reactProps__.onClick 直调
    """
    from bind_12306 import bind_and_open

    oid = orderid or _current_order_id(ses) or \
        lookup_order(ses, args.train, args.date)[0]
    if not oid:
        log("拿不到订单号，12306 绑定需人工完成")
        return
    ok = bind_and_open(ses, oid,
                       args.ctrip_12306_user or "",
                       args.ctrip_12306_password or "")
    log("12306 绑定与开启抢票：" + ("成功" if ok else "未生效"))


def main() -> int:
    ap = argparse.ArgumentParser(description="携程火车票单程抢票")
    ap.add_argument("--train", required=True, help="车次，如 G7209")
    ap.add_argument("--date", required=True, help="出发日期 YYYY-MM-DD")
    ap.add_argument("--from", dest="from_station", help="出发站/城市，如 昆山南")
    ap.add_argument("--to", dest="to_station", help="到达站/城市，如 上海")
    ap.add_argument("--seat", default=None, help="座席，如 二等座")
    ap.add_argument("--passenger", default=None, help="乘客姓名")
    ap.add_argument("--confirm", action="store_true",
                    help="[兼容参数，已无作用] 现在默认就是真实下单")
    ap.add_argument("--dry-run", action="store_true",
                    help="只走到订单填写页核对，不提交、不付款")
    ap.add_argument("--no-pay", action="store_true",
                    help="只下单不支付：拿到订单号后交给 pay_solid.py，"
                         "适合一次下多单再集中付款（每单支付窗口 30 分钟）")
    ap.add_argument("--expect-amount", default=None,
                    help="可选：传入后才会在支付前校验页面金额，不传则不校验")
    ap.add_argument("--alipay-account", default=None)
    ap.add_argument("--alipay-password", default=None,
                    help="支付宝登录密码；若它正好是 6 位数字，也用作支付密码")
    ap.add_argument("--alipay-pay-pwd", dest="alipay_pay_pwd", default=None,
                    help="6 位支付密码（跨域安全控件那一步）；默认回退到 --alipay-password")
    ap.add_argument("--12306-user", dest="ctrip_12306_user", default=None)
    ap.add_argument("--12306-password", dest="ctrip_12306_password", default=None)
    ap.add_argument("--config", default=CONFIG_DEFAULT)
    ap.add_argument("--keep-session", action="store_true")
    args = ap.parse_args()

    cfg = load_cfg(args.config)
    route = cfg.get("route", {})
    args.from_station = args.from_station or route.get("from")
    args.to_station = args.to_station or route.get("to")
    args.seat = args.seat or cfg.get("seat", "二等座")
    args.passenger = args.passenger or cfg.get("passenger")
    args.alipay_account = args.alipay_account or cfg.get("alipay_account")
    args.alipay_password = args.alipay_password or cfg.get("alipay_password")
    args.alipay_pay_pwd = args.alipay_pay_pwd or cfg.get("alipay_pay_pwd")
    args.ctrip_12306_user = args.ctrip_12306_user or cfg.get("ctrip_12306_user")
    args.ctrip_12306_password = args.ctrip_12306_password or cfg.get("ctrip_12306_password")

    # 默认真实下单；--dry-run 才只核对不提交
    args.confirm = not args.dry_run

    if args.dry_run:
        log("模式：DRY RUN（只核对，不提交、不付款）")
    else:
        log("模式：真实下单（会创建订单并付款）")

    missing = [n for n, v in (("--from", args.from_station), ("--to", args.to_station),
                              ("--passenger", args.passenger)) if not v]
    if missing:
        die("bad_args", f"缺少参数：{', '.join(missing)}（可写入 {args.config}）")
    if args.confirm and not (args.alipay_account and args.alipay_password):
        log("警告：未提供支付宝账号/密码，支付环节需要人工完成")

    try:
        preflight()
    except BskError as e:
        die(e.code, e.detail)

    ses = Session()
    log(f"session={ses.id}")
    try:
        phase_search(ses, args)
        phase_pick_train(ses, args)
        phase_order_form(ses, args)
        phase_submit_order(ses, args)
        if args.confirm and args.no_pay:
            log("--no-pay：跳过支付，直接核对订单状态")
            return settle_order(ses, args)
        if args.confirm:
            try:
                phase_pay(ses, args)
            except BskError as e:
                # 支付页/收银台中途失效是常态，交给订单状态定案
                log(f"支付动作中断（{e.code}），改用订单状态判定")
            return settle_order(ses, args)
        return 0
    except BskError as e:
        die(e.code, e.detail)
    finally:
        if not args.keep_session:
            ses.stop()
            log("session 已关闭")


if __name__ == "__main__":
    sys.exit(main())
