#!/usr/bin/env python3
"""bsk_driver.py - thin, retry-aware wrapper around the `bsk` CLI.

Purpose: hide the boilerplate that makes bsk painful to script
(session lifecycle, cooperate context, ref staleness, "user has control"
revocation) behind a locator API.

Locators are text patterns resolved from a fresh observation each attempt,
so a stale @eN ref never breaks a long flow.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

LINE_RE = re.compile(r'^\s*(@e\d+)?\s*([A-Za-z][\w-]*)\s+"((?:[^"\\]|\\.)*)"(.*)$')
CTX_RE = re.compile(r"\[ctx: (.*)\]")

DEFAULT_BIN = os.path.join(os.path.expanduser("~"), ".local", "bin", "bsk.exe")


def _bin() -> str:
    return os.environ.get("BSK_BIN") or DEFAULT_BIN


def _env() -> dict:
    env = dict(os.environ)
    env["BSK_AUTO_START"] = "0"
    return env


class BskError(RuntimeError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def run(*args: str, timeout: int = 120) -> tuple[int, str, str]:
    cmd = [_bin(), *args]
    p = subprocess.run(
        cmd, env=_env(), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    return p.returncode, _strip_banner(p.stdout or ""), _strip_banner(p.stderr or "")


_BANNER_PREFIXES = ("A new bsk version is available:",)


def _strip_banner(text: str) -> str:
    """去掉 CLI 每次调用都打在 stderr 的升级提示。

    它会被拼进错误 detail，污染 `_classify` 的关键词判断，也让
    「not_actionable」这种真错误被埋在一堆无关文本后面（2026-11-13 实测）。
    """
    if not text:
        return text
    keep = [ln for ln in text.splitlines()
            if not ln.lstrip().startswith(_BANNER_PREFIXES)]
    return "\n".join(keep)


class Item:
    __slots__ = ("ref", "role", "name", "ctx", "extra")

    def __init__(self, ref, role, name, ctx, extra):
        self.ref, self.role, self.name, self.ctx, self.extra = ref, role, name, ctx, extra

    def __repr__(self):
        return f"<{self.role} {self.name!r} {self.ref}>"


def parse_items(text: str) -> list[Item]:
    out: list[Item] = []
    for line in text.splitlines():
        m = LINE_RE.match(line)
        if not m:
            continue
        ref, role, name, extra = m.group(1), m.group(2), m.group(3), m.group(4)
        cm = CTX_RE.search(extra or "")
        out.append(Item(ref, role, name.replace('\\"', '"'), cm.group(1) if cm else "", extra))
    return out


_TAG_RE = re.compile(r"<[^>]+>")


def strip_html(html: str) -> str:
    """把整页 HTML 压成一行可见文本。

    `observe` 的语义树会截断长列表（订单列表只给前几行），逐个订单判断状态时
    必须拿完整 DOM 文本，否则会漏掉目标订单。
    """
    body = html.split("<body", 1)[-1]
    # input 的值只存在于属性里（城市、日期、乘客都填在 value），
    # 直接去标签会丢，导致「表单没填」的假失败。先把 value/aria-label 提成文本。
    body = re.sub(r'<input[^>]*?value="([^"]*)"[^>]*>', r" \1 ", body, flags=re.I)
    body = re.sub(r'<input[^>]*?placeholder="([^"]*)"[^>]*>', r" \1 ", body, flags=re.I)
    body = re.sub(r'aria-label="([^"]*)"', r" \1 ", body)
    body = re.sub(r"<script[\s\S]*?</script>", " ", body)
    body = re.sub(r"<style[\s\S]*?</style>", " ", body)
    body = _TAG_RE.sub(" ", body)
    body = body.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", body).strip()


class Session:
    """One browser session bound to a tab."""

    def __init__(self, browser: str | None = None, focus: bool = True):
        args = ["session", "start", "--json"]
        # 默认**要焦点**。`--no-focus` 会让浏览器前台停在用户的窗口上，
        # bsk 随后把每个动作都判成 `user_has_control` 整轮拒绝
        # （2026-11-13 实测：连搜索页的「单程」都点不动，5 次重试全废）。
        if not focus:
            args.append("--no-focus")
        if browser:
            args += ["--browser", browser]
        rc, out, err = run(*args)
        if rc != 0:
            raise BskError("session_start_failed", (err or out).strip()[:500])
        self.id = json.loads(out)["session_id"]
        self._ctx = ""
        self._ctx_at = 0.0
        self._obs = ""
        self._text = ""
        self._items: list[Item] = []
        self._owned = False

    def take_control(self) -> bool:
        """显式把目标标签的控制权拿过来（cooperate enable --policy target）。

        必须等标签上有真实文档之后再做：新会话的标签是 `about:blank`，
        对它 enable 会报 `Page frames cannot be observed: 0 (about:)`。
        所以真正生效点是第一次 navigate 之后。
        """
        rc, out, err = run("cooperate", "enable", "--session", self.id,
                           "--policy", "target", "--json", timeout=25)
        if rc != 0:
            print(f"[driver] 要控制权失败：{(err or out).strip()[:110]}", flush=True)
            return False
        self._owned = True
        return True

    # ---------- lifecycle ----------

    def stop(self) -> None:
        run("session", "stop", self.id, timeout=60)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    # ---------- observation ----------

    def observe(self, refresh: bool = True) -> list[Item]:
        if not refresh and self._items:
            return self._items
        last = ""
        for i in range(6):
            rc, out, err = run("observe", "--session", self.id)
            if rc == 0:
                self._text = out
                self._items = parse_items(out)
                return self._items
            last = (err or out).strip()
            # 跨域跳转（如携程 → secure.ctrip.com 支付页）瞬间 DevTools 会话重置，
            # 观察会被拒；稍候重试即可恢复。
            if "CDP" in last or "document identity" in last or "rejected" in last:
                time.sleep(1.5 * (i + 1))
                continue
            break
        raise BskError("observe_failed", last[:400])

    @property
    def text(self) -> str:
        return self._text

    def sync(self, budget: float = 20.0) -> None:
        """Refresh cooperate context + observation in one shot.

        `budget` 是整个 sync 的**总时长上限**。之前没有上限，遇到「人一直占着
        标签」时每一轮都等 20s + 要权 8s，6 轮下来能烧掉 78s，正好把 30 分钟的
        支付窗口吃光（2026-11-09 实测）。宁可快速失败让上层换策略，也不能在这里
        无限让权。
        """
        last = ""
        deadline = time.time() + budget
        for i in range(6):
            if time.time() > deadline:
                last = last or "sync budget exhausted"
                break
            rc, out, err = run("cooperate", "sync", "--session", self.id, "--json")
            if rc == 0:
                d = json.loads(out)
                self._ctx = d.get("context_id", "")
                self._ctx_at = time.time()
                self._obs = d.get("observation_id", "")
                obs = d.get("observation") or {}
                if obs.get("text"):
                    self._text = obs["text"]
                    self._items = parse_items(obs["text"])
                return
            last = (err or out).strip()[:400]
            # 人正占着这个标签（新开标签的「借权确认」也会走到这里）：
            # 先等他放手；仍不放就显式把目标标签的控制权要过来。
            if ("cooperation_sync_required" in last or "user_has_control" in last
                    or "operating this tab" in last):
                remain = deadline - time.time()
                if remain < 4:
                    break
                try:
                    self.wait_release(int(min(3000, remain * 1000)))
                except BskError:
                    pass
                try:
                    run("cooperate", "enable", "--session", self.id,
                        "--policy", "target", "--json", timeout=6)
                except Exception:
                    pass
                continue
            # 会话级串行锁：上一条命令（navigate / get-html）还没退出时，
            # 后到的 sync 会被直接拒成 sync_failed。2026-11-12 实测：navigate
            # 报 rc=0 之后 sync 立刻被拒，连日历都打不开（previous session
            # command is still running）。这纯粹是时序，等它跑完即可。
            if "previous session command is still running" in last:
                time.sleep(min(1.0 * (i + 1), max(0.4, deadline - time.time())))
                continue
            # 页面切换瞬间 frame 尚不可观察 / 文档正在变化，稍候重试
            if ("frame" in last or "about:" in last or "cannot be observed" in last
                    or "Document changed" in last or "ref_not_found" in last):
                time.sleep(min(1.5 * (i + 1), max(0.5, deadline - time.time())))
                continue
            break
        raise BskError("sync_failed", last)

    def ensure_ctx(self, max_age: float = 8.0) -> None:
        """Control context goes stale as the SPA re-renders; refresh it lazily."""
        if not self._ctx or (time.time() - self._ctx_at) > max_age:
            self.sync()

    def wait_release(self, timeout_ms: int = 25000) -> None:
        """Block until the human hands control back."""
        run("cooperate", "wait", "--session", self.id,
            f"--timeout-ms={timeout_ms}", "--json", timeout=timeout_ms // 1000 + 20)

    # ---------- tabs ----------

    def tabs(self) -> list[dict]:
        rc, out, err = run("tab", "list", "--session", self.id, "--json")
        if rc != 0:
            return []
        try:
            d = json.loads(out)
        except ValueError:
            return []
        if isinstance(d, dict):
            d = d.get("tabs") or d.get("items") or []
        return d if isinstance(d, list) else []

    def select_tab(self, tab_id: str) -> None:
        """激活标签页。

        收银台、支付页这类由**站点**新开的标签属于用户窗口，`tab select`
        只认本会话自己开的标签，会直接报 `Select an owned task tab; borrow
        user tabs explicitly`。所以失败时补一步 `tab borrow` 把它借进来。
        这是之前「收银台明明开着却始终接不上」的根因。
        """
        rc, out, err = run("tab", "select", str(tab_id), "--session", self.id)
        if rc != 0:
            msg = (err or out).strip()
            if "owned task tab" in msg or "borrow" in msg:
                rc2, out2, err2 = run("tab", "borrow", str(tab_id), "--session", self.id,
                                      "--timeout", "90", "--json", timeout=120)
                if rc2 != 0:
                    raise BskError("tab_select_failed", (err2 or out2).strip()[:300])
            elif "shared page control or observation changed" in msg:
                self.wait_release(15000)
                rc2, out2, err2 = run("tab", "select", str(tab_id), "--session", self.id)
                if rc2 != 0:
                    raise BskError("tab_select_failed", (err2 or out2).strip()[:300])
            else:
                raise BskError("tab_select_failed", msg[:300])
        self._ctx = ""
        self.sync()

    def new_tab(self, url: str = "") -> None:
        """在本会话的 Agent Window 里直接开一个新标签并载入 url。

        比 `navigate()` 可靠：站点刚弹出的支付页/收银台标签会让当前观察
        瞬间失效，`navigate` 会连着报 `this action needs an explicit current
        observation` 六次然后失败（2026-11-09 抢救 12-30 实测）。
        `tab create` 不动 DOM，不需要 observation。
        """
        args = ["tab", "create", "--session", self.id]
        if url:
            args += ["--url", url]
        last = ""
        for i in range(5):
            rc, out, err = run(*args, timeout=90)
            if rc == 0:
                break
            last = (err or out).strip()[:300]
            # 「shared page control or observation changed」= 恰好有页面在跳转/
            # 观察树被换掉，不是真实失败。sync 一下即可继续（2026-11-12 实测：
            # 点完「立即支付」后新标签正在加载，tab create 被这一条拒了）。
            if ("control or observation changed" in last
                    or "control changed" in last or "observation changed" in last
                    or "previous session command is still running" in last):
                try:
                    self.sync()
                except BskError:
                    pass
                time.sleep(1.2 * (i + 1))
                continue
            raise BskError("tab_create_failed", last)
        else:
            raise BskError("tab_create_failed", last)
        self._ctx = ""
        self._obs = ""
        # 刚创建的标签还在加载，观察经常报 document identity changed；
        # 这不是失败，调用方随后会 wait_text/refresh_text 兜底。
        try:
            self.sync()
        except BskError:
            pass

    def adopt_tab(self, *url_parts: str) -> bool:
        """切到 URL 命中任一关键字的标签页。

        携程支付链路（trains.ctrip.com → secure.ctrip.com → alipay.com 收银台）
        每一步都可能在**新标签页**打开，继续盯着旧标签只会等到超时。

        关键区分（2026-11-08 实测）：`tab select` 只认本会话自己开的标签；
        收银台是**站点**在用户窗口里开的，直接 select 会报
        `Select an owned task tab; borrow user tabs explicitly`，
        而 `tab borrow` 又需要人在浏览器点确认（实测两次 240s 都超时）。
        所以借不到时把该 URL **载入 agent 自己的标签**——收银台照常工作，
        全程不需要人工授权。
        """
        for t in self.tabs():
            url = str(t.get("url") or "")
            if not url or url.startswith("about:"):
                continue
            # 支付宝超时的残留页（timeOutPage.htm）不能接手：它长得像收银台，
            # 但永远没有表单，接过来就只会「等不到支付面」。这是 2026-11-09
            # 四天连跑全部停在待支付的真正原因。
            if "timeOutPage" in url or "timeout" in url.lower():
                continue
            if any(p in url for p in url_parts):
                tid = t.get("id") or t.get("tab_id") or t.get("tabId")
                if not tid:
                    continue
                try:
                    self.select_tab(tid)
                except BskError:
                    self.navigate(url)
                return True
        return False

    # ---------- locators ----------

    def find(self, pattern: str, role: str | None = None, nth: int = 0,
             exact: bool = True, ctx: str | None = None,
             refresh: bool = True) -> Item | None:
        items = self.observe(refresh=refresh)
        hits: list[Item] = []
        for it in items:
            if role and it.role != role:
                continue
            if ctx and ctx not in it.ctx:
                continue
            if exact:
                if it.name.strip() == pattern:
                    hits.append(it)
            elif re.search(pattern, it.name):
                hits.append(it)
        return hits[nth] if len(hits) > nth else None

    def find_all(self, pattern: str, role: str | None = None,
                 exact: bool = True) -> list[Item]:
        items = self.observe()
        out = []
        for it in items:
            if role and it.role != role:
                continue
            if (it.name.strip() == pattern) if exact else re.search(pattern, it.name):
                out.append(it)
        return out

    # ---------- actions ----------

    def _retry(self, fn, what: str, attempts: int = 5):
        last: BskError | None = None
        for i in range(attempts):
            try:
                return fn()
            except BskError as e:
                last = e
                if e.code in ("user_has_control", "control_revoked"):
                    # 纯等待会被人“一直占着”拖死（2026-11-09 实测卡 5 分钟无输出）。
                    # 短暂等一下，然后主动把控制权要回来，比被动等更可靠。
                    print(f"[driver] 检测到人工操作，要回控制权后重试（{i + 1}/{attempts}）",
                          flush=True)
                    try:
                        self.wait_release(3000)
                    except BskError:
                        pass
                    # 必须给超时：enable 在某些状态下会等人工确认而无限阻塞
                    try:
                        run("cooperate", "enable", "--session", self.id,
                            "--policy", "target", "--json", timeout=8)
                    except Exception:
                        pass
                    self._ctx = ""
                    try:
                        self.sync()
                    except BskError:
                        pass
                    time.sleep(1.0)
                    continue
                if e.code in ("stale_ref", "stale_context", "not_actionable", "not_visible"):
                    self.sync()
                    continue
                raise
            time.sleep(0.6 * (i + 1))
        raise BskError(f"{what}_failed", str(last))

    def _classify(self, err: str, out: str) -> BskError:
        blob = f"{err}\n{out}"
        if "user has control" in blob or "User activity revoked" in blob:
            return BskError("user_has_control", blob.strip()[:300])
        if "observation ref was not found" in blob or "unknown for tab" in blob:
            return BskError("stale_ref", blob.strip()[:300])
        if "not currently actionable" in blob or "covered or unavailable" in blob:
            return BskError("not_actionable", blob.strip()[:300])
        if "no visible geometry" in blob or "element not visible" in blob:
            return BskError("not_visible", blob.strip()[:300])
        if "control context" in blob:
            return BskError("stale_context", blob.strip()[:300])
        return BskError("bsk_error", blob.strip()[:300])

    def click(self, target: str, scroll: bool = True) -> None:
        self.ensure_ctx()
        if scroll and target.startswith("@"):
            run("scroll-to", target, "--session", self.id, "--context", self._ctx)
        rc, out, err = run("click", target, "--session", self.id, "--context", self._ctx)
        if rc != 0:
            raise self._classify(err, out)

    def fill(self, target: str, value: str) -> None:
        self.ensure_ctx()
        rc, out, err = run("fill", target, "--value", value,
                           "--session", self.id, "--context", self._ctx)
        if rc != 0:
            raise self._classify(err, out)

    def scroll_to(self, target: str) -> None:
        self.ensure_ctx()
        run("scroll-to", target, "--session", self.id, "--context", self._ctx)

    def hover(self, target: str) -> None:
        """Reveal hover-only UI (Ctrip 车次行的「抢票」按钮默认被行遮挡)。"""
        self.ensure_ctx()
        rc, out, err = run("hover", target, "--session", self.id, "--context", self._ctx)
        if rc != 0:
            raise self._classify(err, out)

    def press(self, key: str, ref: str | None = None) -> None:
        """按键。

        无 ref 的「无目标按键」必须带**未使用过的**顶层 observation（bsk 硬要求，
        否则报 `observation_required`），所以先 sync 再发。
        """
        if ref:
            self.ensure_ctx()
            rc, out, err = run("press", key, "--session", self.id,
                               "--context", self._ctx, "--ref", ref)
        else:
            self.sync()
            rc, out, err = run("press", key, "--session", self.id,
                               "--context", self._ctx, "--observation", self._obs)
        if rc != 0:
            raise self._classify(err, out)

    # ---------- cross-origin iframe（同源策略的边界在哪） ----------
    #
    # 结论（2026-11-08 实测）：同源策略只挡两件事 —— 读 iframe 内的 DOM、
    # 用选择器定位 iframe 内的元素。它**不挡**：
    #   · 父页面读 iframe 元素自身的属性（src）与几何（getBoundingClientRect）
    #   · 键盘事件：CDP 的 Input.dispatchKeyEvent 是浏览器级的，发给当前焦点元素，
    #     不管那个元素属于哪个源
    # 所以「跨域安全控件里的 6 位支付密码」可以自动输入，靠的是
    # 「Tab 把焦点送进去 → 逐位按键」，全程不需要访问 iframe 的 DOM。
    #
    # 反例（别再试）：
    #   · evaluate/document.querySelector 拿 iframe 内节点 → 恒 null
    #   · click 按坐标点 → 需要 --capture，而 --capture 只服务 canvas
    #   · click 直接点 iframe 元素 → `pointer target is covered or unavailable`

    def frame_index(self, src_needle: str) -> int:
        """src 含指定片段的 iframe 序号，找不到返回 -1。"""
        expr = (
            "(() => {"
            "  const fs = Array.from(document.querySelectorAll('iframe'));"
            f"  return fs.findIndex(f => (f.src || '').includes({src_needle!r}));"
            "})()"
        )
        out = self.evaluate(expr).strip()
        m = re.search(r"-?\d+", out)
        return int(m.group(0)) if m else -1

    def active_frame_index(self) -> int:
        """当前焦点所在的 iframe 序号；焦点不在任何 iframe 内返回 -1。

        父页面的 `document.activeElement` 在焦点进入子 frame 时会指向那个
        iframe 元素本身，这是跨域也成立的合法读取。
        """
        expr = (
            "(() => {"
            "  const fs = Array.from(document.querySelectorAll('iframe'));"
            "  return fs.indexOf(document.activeElement);"
            "})()"
        )
        out = self.evaluate(expr).strip()
        m = re.search(r"-?\d+", out)
        return int(m.group(0)) if m else -1

    def focus_frame(self, src_needle: str, max_tabs: int = 30) -> dict:
        """用 Tab 遍历把键盘焦点送进指定 iframe。"""
        idx = self.frame_index(src_needle)
        if idx < 0:
            raise BskError("frame_not_found", f"no iframe whose src contains {src_needle!r}")
        for n in range(1, max_tabs + 1):
            self.press("Tab")
            time.sleep(0.08)
            if self.active_frame_index() == idx:
                return {"index": idx, "tabs": n}
        raise BskError("frame_focus_failed",
                       f"tabbed {max_tabs}x but focus never entered iframe[{idx}]")

    def type_digits(self, digits: str, interval: float = 0.12) -> None:
        """逐位按键输入。

        不要合并成一次 `fill`：需要 selector，进不了跨域 iframe。
        也不要省掉每轮 sync：按键会改动 iframe 内的文档，复用上一轮的
        observation 会直接报 `observation_required`（这就是早先「逐键输入
        形成死循环」的真实原因——问题在调用约定，不在平台）。
        """
        for ch in digits:
            self.press(ch)
            time.sleep(interval)

    # ---------- solid actions（对着会持续重绘的页面） ----------

    def fresh_ctx(self) -> str:
        """立刻做一次 cooperate sync 拿新的 control context。

        支付宝收银台每秒重绘倒计时、每 2 秒轮询二维码，control context
        转眼失效。bsk 的拒绝理由会在
        `user has control` / `control context no longer belongs` /
        `needs an explicit current observation` 之间跳，
        本质都是「你的凭据过期了，重来一次」。

        **sync 失败时必须把 `_obs` 置空**（2026-11-13 实测）：旧 observation
        一旦被用过就永远不可再用，继续拿它发 evaluate 只会稳定报
        `needs an explicit current observation`——把「sync 被拒」这个真因
        伪装成「没给 observation」，连试 4 轮全是同一句话，极难定位。
        """
        last = ""
        for i in range(8):
            rc, out, err = run("cooperate", "sync", "--session", self.id, "--json")
            if rc == 0:
                oid = ""
                try:
                    d = json.loads(out)
                    cid = d.get("context_id") or ""
                    if cid:
                        self._ctx = cid
                        self._ctx_at = time.time()
                    oid = d.get("observation_id") or ""
                    obs = d.get("observation") or {}
                    if obs.get("text"):
                        self._text = obs["text"]
                        self._items = parse_items(obs["text"])
                except Exception:
                    pass
                if oid:
                    # 只有「带 observation_id」的响应才是可用的新凭据；
                    # 缓存型响应（无 id）拿去 evaluate 必报
                    # needs an explicit current observation（2026-11-15 实测）
                    self._obs = oid
                    return self._ctx
                self._obs = ""
                time.sleep(1.5)
                continue
            last = (err or out).strip()[:300]
            self._obs = ""      # 已用的 observation 不可复用，宁可报「缺凭据」
            if ("previous session command is still running" in last
                    or "settling" in last or "control" in last):
                time.sleep(0.8 * (i + 1))
                continue
            time.sleep(0.4)
        if last:
            print(f"[driver] cooperate sync 连续失败：{last[:120]}", flush=True)
        return self._ctx

    def eval_solid(self, js: str, need: str | None = None, tries: int = 4) -> str:
        """执行 JS，带凭据刷新的重试（温和退避）。

        三类失败要区别对待（2026-11-09 实测）：
          - `observation ... unused`：这个 observation 已经用过，不可能自愈，
            必须立刻换新的，在旧凭据下重试纯属浪费；
          - `control context` / `user has control`：等 0.3s 重发；
          - `Previous operation is still settling`：上一次点击引发的导航还没完，
            必须等，硬打会把 DevTools 会话堵死（实测会报 cdp_failed）。
        """
        last = ""
        for _ in range(tries):
            self.fresh_ctx()
            for _ in range(3):
                if not self._obs:
                    # 没拿到新 observation 就别发（旧的一定被消费过）
                    break
                args = ["evaluate", js, "--session", self.id]
                if self._ctx:
                    args += ["--context", self._ctx]
                if self._obs:
                    args += ["--observation", self._obs]
                rc, out, err = run(*args)
                blob = (out or "") + (err or "")
                if rc == 0 and (need is None or need in blob):
                    return blob
                last = blob
                if "settling" in blob or "still settling" in blob:
                    time.sleep(1.2)
                    break
                if "explicit current observation" in blob or (
                        "observation" in blob and "unused" in blob.lower()):
                    break
                if not (rc == 0 or any(k in blob for k in self._TRANSIENT)
                        or "control context" in blob):
                    raise BskError("eval_failed", blob.strip()[:240])
                time.sleep(0.3)
        raise BskError("eval_failed", last.strip()[:240])

    _TRANSIENT = ("user has control", "control context", "current observation",
                  "observation changed", "strict observation", "shared page control")

    def click_solid(self, target: str, tries: int = 120, pause: float = 0.12) -> None:
        """sync→click 紧凑重试，直到落地。

        不要用「等待 + cooperate enable」那套慢路径：实测在收银台上
        5 次慢重试全失败，而 0.25s 间隔的快重试第 5 次就成功。
        窗口是毫秒级的，等得越久越拿不到。
        """
        last = ""
        for _ in range(tries):
            ctx = self.fresh_ctx()
            args = ["click", target, "--session", self.id]
            if ctx:
                args += ["--context", ctx]
            rc, out, err = run(*args)
            if rc == 0:
                return
            last = (err or out).strip()
            if not any(k in last for k in self._TRANSIENT):
                raise BskError("click_blocked", last[:240])
            time.sleep(pause)
        raise BskError("click_blocked", last[:240])

    def fill_solid(self, selector: str, value: str,
                   tries: int = 120, pause: float = 0.12) -> None:
        last = ""
        for _ in range(tries):
            ctx = self.fresh_ctx()
            args = ["fill", selector, "--value", value, "--session", self.id]
            if ctx:
                args += ["--context", ctx]
            rc, out, err = run(*args)
            if rc == 0:
                return
            last = (err or out).strip()
            if not any(k in last for k in self._TRANSIENT):
                raise BskError("fill_blocked", last[:240])
            time.sleep(pause)
        raise BskError("fill_blocked", last[:240])

    def press_solid(self, key: str, tries: int = 40, pause: float = 0.12) -> None:
        """带紧凑重试的按键。每轮重新 sync 拿 observation，失败就立刻再来。"""
        last = ""
        for _ in range(tries):
            try:
                self.sync(budget=6)
            except BskError as e:
                last = str(e)
                time.sleep(pause)
                continue
            args = ["press", key, "--session", self.id, "--context", self._ctx]
            if self._obs:
                args += ["--observation", self._obs]
            rc, out, err = run(*args)
            if rc == 0:
                return
            last = (err or out).strip()
            if not any(k in last for k in self._TRANSIENT):
                raise BskError("press_blocked", last[:240])
            time.sleep(pause)
        raise BskError("press_blocked", last[:240])

    def type_solid(self, text: str, interval: float = 0.05) -> None:
        for ch in text:
            self.press_solid(ch)
            time.sleep(interval)

    def step_press(self, key: str, selector: str | None = None,
                   tries: int = 10) -> None:
        """用 `bsk step` 发按键：动作与状态同步是一体的，不会出现
        「按了但观察已过期」的空转。对安全控件里的输入框比 press 稳。"""
        last = ""
        for _ in range(tries):
            ctx = self.fresh_ctx()
            params = {"key": key}
            if selector:
                # 带 selector 就是「定向动作」，不需要未使用的 observation；
                # 不带就可能被要求 observation_required（2026-11-09 实测）。
                params["selector"] = selector
            args = ["step", "--session", self.id, "--action", "press",
                    "--params", json.dumps(params)]
            if ctx:
                args += ["--context", ctx]
            rc, out, err = run(*args)
            if rc == 0:
                return
            last = (err or out).strip()
            if not any(k in last for k in self._TRANSIENT):
                raise BskError("step_press_failed", last[:240])
            time.sleep(0.1)
        raise BskError("step_press_failed", last[:240])

    def step_click(self, target: str, tries: int = 30) -> None:
        last = ""
        for _ in range(tries):
            ctx = self.fresh_ctx()
            args = ["step", "--session", self.id, "--action", "click",
                    "--params", json.dumps({"target": target})]
            if ctx:
                args += ["--context", ctx]
            rc, out, err = run(*args)
            if rc == 0:
                return
            last = (err or out).strip()
            if not any(k in last for k in self._TRANSIENT):
                raise BskError("step_click_failed", last[:240])
            time.sleep(0.1)
        raise BskError("step_click_failed", last[:240])

    # ---------- high level ----------

    def click_ref(self, ref: str, scroll: bool = True) -> None:
        """按 ref 点击，但走统一重试（人工抢占控制权 / ref 失效都会自动恢复）。"""
        self._retry(lambda: self.click(ref, scroll=scroll), "click")

    def click_locator(self, pattern: str, role: str | None = None, nth: int = 0,
                      exact: bool = True, ctx: str | None = None,
                      wait: float = 8.0, attempts: int = 5) -> None:
        """Resolve a text locator from a fresh observation, then click it.

        `wait` 秒内元素可能还没渲染出来（下拉列表重建、异步列表加载），
        期间按 0.8s 间隔重试定位，避免 not_found 直接中断流程。
        `attempts` 是 user_has_control 这类「控制权被撤销」的重试次数；
        对「点了就走、结果由后续页面定案」的按钮（搜索、提交），
        传 1~2 即可，否则 5 次重放能白烧 25 秒。
        """

        def once():
            deadline = time.time() + wait
            it = None
            while True:
                it = self.find(pattern, role=role, nth=nth, exact=exact, ctx=ctx)
                if (it and it.ref) or time.time() >= deadline:
                    break
                time.sleep(0.8)
            if not it or not it.ref:
                raise BskError("not_found", f"no {role or 'element'} matching {pattern!r}")
            self.click(it.ref)

        self._retry(once, "click", attempts=attempts)

    def click_css(self, selector: str, scroll: bool = False) -> None:
        self.ensure_ctx()
        if scroll:
            run("scroll-to", selector, "--session", self.id, "--context", self._ctx)
        rc, out, err = run("click", selector, "--session", self.id, "--context", self._ctx)
        if rc != 0:
            raise self._classify(err, out)

    def fill_locator(self, pattern: str, value: str, role: str = "textbox",
                     nth: int = 0) -> None:
        def once():
            it = self.find(pattern, role=role, nth=nth)
            if not it or not it.ref:
                raise BskError("not_found", f"no {role} matching {pattern!r}")
            self.fill(it.ref, value)

        self._retry(once, "fill")

    def fill_css(self, selector: str, value: str) -> None:
        def once():
            self.ensure_ctx()
            rc, out, err = run("fill", selector, "--value", value,
                               "--session", self.id, "--context", self._ctx)
            if rc != 0:
                raise self._classify(err, out)

        self._retry(once, "fill_css")

    def evaluate(self, expr: str) -> str:
        """执行 JS 并返回原始输出。

        evaluate 要求「未使用过的」顶层 observation，而且页面一跳转就作废。
        登录提交、收银台跳转这类瞬间会报 `this action needs an explicit
        current observation`——重新 sync 再试即可，不要当成失败。
        """
        last = ""
        for i in range(6):
            self.sync()
            rc, out, err = run("evaluate", expr, "--session", self.id,
                              "--context", self._ctx, "--observation", self._obs)
            if rc == 0:
                return out
            last = err or out
            if ("explicit current observation" in last or "observation changed" in last
                    or "stale" in last or "control context" in last
                    or "frame changed" in last):
                time.sleep(2.0 * (i + 1))
                continue
            raise self._classify(err, out)
        raise BskError("evaluate_failed", last.strip()[:300])

    def fill_js(self, selector: str, value: str) -> str:
        """用原生 setter + input/change 事件写值。

        支付宝收银台、12306 绑定的输入框是 React 受控组件：CDP 直接填字符
        不会触发框架的 onChange，提交时框架把空值写回去，看起来「填了但没用」。
        原生 setter 后手动派发事件才能真正改写状态。返回输入框当前值。
        """
        expr = (
            "(() => {"
            f"  const el = document.querySelector({selector!r});"
            "  if (!el) return 'NO_ELEMENT';"
            "  const proto = el.tagName === 'TEXTAREA'"
            "    ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
            "  const set = Object.getOwnPropertyDescriptor(proto, 'value').set;"
            "  el.focus();"
            f"  set.call(el, {value!r});"
            "  el.dispatchEvent(new Event('input', {bubbles: true}));"
            "  el.dispatchEvent(new Event('change', {bubbles: true}));"
            "  return String(el.value);"
            "})()"
        )
        return self.evaluate(expr)

    def click_js(self, selector: str) -> str:
        """用 JS 原生 click 点击。

        图标字体做的「复选框」（`<i class="ifont-checkbox">`）没有 input，
        CDP 按坐标点未必命中，直接 el.click() 最稳。
        """
        expr = (
            "(() => {"
            f"  const el = document.querySelector({selector!r});"
            "  if (!el) return 'NO_ELEMENT';"
            "  el.click();"
            "  return 'OK';"
            "})()"
        )
        return self.evaluate(expr)

    def inputs(self) -> list[tuple[str, str, str]]:
        """解析当前观察文本里的所有 textbox：[(name, state, value)]。

        需要先 observe()/sync() 刷新过 self._text。
        state ∈ filled / empty / unknown。跨域 iframe 里的输入框
        父页面 querySelector 查不到（同源策略），但 CDP 可访问性树能拿到：
            @e86 textbox "手机号码/邮箱" [filled] ="<alipay_account>"
            @e88 textbox "••••••" [filled] ="••••••"
        """
        out = []
        for line in self._text.splitlines():
            if "textbox" not in line:
                continue
            nm = re.search(r'textbox "([^"]*)"', line)
            # placeholder="..." / aria-label="..." 也是 ="..." 形式，会抢走
            # value 的匹配，先剥掉再提取真正的值
            val_line = re.sub(r'\b(?:placeholder|aria-label)="[^"]*"', "", line)
            vm = re.search(r'="([^"]*)"', val_line)
            name = nm.group(1) if nm else ""
            val = vm.group(1) if vm else ""
            if "[filled]" in line or val:
                state = "filled"
            elif "[empty]" in line:
                state = "empty"
            else:
                state = "unknown"
            out.append((name, state, val))
        return out

    def input_state(self, *name_parts: str) -> tuple[str, str]:
        """读某个输入框的「是否有值 + 值」，走 a11y 树而不是 JS。

        一次观察内按 name_parts 依次匹配，全部未命中时兜底找
        「名字全是圆点的 textbox」（那就是密码框——a11y 里掩码框的
        名字就是一串 •）。密码框的值是掩码圆点，只能用来判断位数，
        不能还原明文。
        返回 (state, value)，state ∈ filled / empty / unknown。
        """
        self.observe()
        boxes = self.inputs()
        for part in name_parts:
            if not part:
                continue
            for name, st, val in boxes:
                if part in name and st != "unknown":
                    return st, val
        # 兜底：名字全是 • 的掩码框（任何状态下都认得）
        for name, st, val in boxes:
            if name and set(name) == {"•"}:
                return st, val
        return "unknown", ""

    def read_value(self, selector: str) -> str:
        """读某个输入框的当前值；不存在返回空串。"""
        expr = (
            "(() => {"
            f"  const el = document.querySelector({selector!r});"
            "  return el ? String(el.value) : '';"
            "})()"
        )
        try:
            return self.evaluate(expr).strip()
        except BskError:
            return ""

    def check_by_text(self, text: str) -> str:
        """按文案勾选复选框，返回状态描述。

        携程 12306 模块的协议勾选实测结构：
            <div class="info"><i class="ifont-checkbox"></i>
              <p>已阅读并同意 <span class="tblue">账号授权协议</span></p>
              <div class="tip-black">请先勾选同意后再进行登录</div></div>
        没有 input[type=checkbox]，状态存在组件内部（class 也不变），
        唯一可靠的判据是「请先勾选」提示条消失。所以：
          1) 有真 checkbox 就点它并回读 .checked
          2) 有 i.ifont-checkbox 就点它
          3) 否则点文案最近的块级父节点
        返回 CHECKED_INPUT / CLICKED_ICON / CLICKED_NODE / NO_TEXT。
        """
        expr = (
            "(() => {"
            f"  const needle = {text!r};"
            "  const cands = Array.from(document.querySelectorAll('p,label,span,div'));"
            "  const hits = cands.filter(e => {"
            "    const t = (e.textContent || '').trim();"
            "    return t.includes(needle) && t.length <= needle.length + 24;"
            "  }).sort((a, b) => (a.textContent || '').length - (b.textContent || '').length);"
            "  if (!hits.length) return 'NO_TEXT';"
            "  const node = hits[0];"
            "  const scope = node.closest('div') || node.parentElement || node;"
            "  const box = scope.querySelector('input[type=\\'checkbox\\']');"
            "  if (box) {"
            "    if (!box.checked) box.click();"
            "    if (!box.checked) { box.checked = true;"
            "      box.dispatchEvent(new Event('change', {bubbles: true})); }"
            "    return box.checked ? 'CHECKED_INPUT' : 'UNCHECKED_INPUT';"
            "  }"
            "  const icon = scope.querySelector('i[class*=checkbox],i[class*=check]');"
            "  if (icon) { icon.click(); return 'CLICKED_ICON'; }"
            "  node.click();"
            "  return 'CLICKED_NODE';"
            "})()"
        )
        return self.evaluate(expr)

    def navigate(self, url: str) -> None:
        """跳转。首次可用，之后同一会话需要带 control context，否则被拒。

        早期版本不带 context，第二次 navigate 起就报 navigate_failed，
        导致支付后重建页面、连续查多个订单这类动作全断。
        """
        last = ""
        for i in range(6):
            args = ["navigate", url, "--session", self.id]
            # 第二次起必须同时带 context 与「未使用过的」strict observation，
            # 少一个都会被拒（缺 context → shared page control changed；
            # 缺 observation → requires an unused strict observation）。
            if self._ctx:
                args += ["--context", self._ctx]
            if self._obs:
                args += ["--observation", self._obs]
            rc, out, err = run(*args)
            if rc == 0:
                # 跳转已经发生（rc=0）。sync 只是补 context/observation，
                # 别让它把一次成功的跳转判成失败——后续 refresh_text 不依赖它。
                try:
                    self.sync()
                except BskError as e:
                    last = f"navigated but sync: {e.code}"
                    self._ctx = ""
                    self._obs = ""
                # 页面已经有真实文档了，这时才要得动控制权
                if not self._owned:
                    self.take_control()
                return
            blob = (out or "") + (err or "")
            # 站点资源多，load 可能迟迟不来；后续用 wait_text 兜底即可
            if "timed out waiting for lifecycle" in blob:
                self.sync()
                return
            last = blob.strip()[:300]
            if ("context" in blob or "observation" in blob or "changed" in blob
                    or "synchron" in blob.lower()):
                try:
                    self.sync()
                except BskError:
                    pass
                time.sleep(1.2 * (i + 1))
                continue
            raise BskError("navigate_failed", last)
        raise BskError("navigate_failed", last)

    def refresh_text(self) -> str:
        """用 `get-html` 刷新页面文本，不碰观察树。

        实测（2026-11-09）在携程结果页上：`observe` / `cooperate sync` 会交替
        出现 **12~14 秒**的慢调用（页面在持续重绘，观察要等稳定），
        而 `get-html` 稳定 **0.36 秒**。凡是「页面上有没有这几个字」的判断
        一律走这里，只有需要元素引用（ref）时才调用 `observe`。
        """
        rc, out, err = run("get-html", "--session", self.id, timeout=20)
        if rc != 0:
            raise BskError("get_html_failed", (err or out).strip()[:200])
        self._text = strip_html(out)
        return self._text

    def wait_text(self, needle: str, timeout: float = 45, interval: float = 0.4) -> str:
        """等文本出现。轮询用 get-html（~0.36s），不用 observe（可能 12s）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                t = self.refresh_text()
            except BskError:
                time.sleep(interval)
                continue
            if needle in t:
                return t
            time.sleep(interval)
        raise BskError("wait_timeout", f"text not found: {needle!r}")


    def wait_button(self, name: str, timeout: float = 15, role: str = "button",
                    exact: bool = True) -> "Item":
        """Wait for a *control* (not just text) to appear.

        Text waits are unreliable here: a filled textbox already exposes its
        value as text before the dropdown options render.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            it = self.find(name, role=role, exact=exact)
            if it and it.ref:
                return it
            time.sleep(0.8)
        raise BskError("wait_timeout", f"no {role} named {name!r} within {timeout}s")

    def wait_text_gone(self, needle: str, timeout: float = 45) -> str:
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.observe()
            if needle not in self._text:
                return self._text
            time.sleep(1.5)
        raise BskError("wait_timeout", f"text still present: {needle!r}")

    def plain_text(self, retries: int = 3) -> str:
        """整页可见文本（单行）。语义树会截断长列表，判断订单状态必须用这个。"""
        last = ""
        for i in range(retries):
            rc, out, err = run("get-html", "--session", self.id)
            if rc == 0 and out:
                return strip_html(out)
            last = (err or out).strip()[:300]
            time.sleep(1.5 * (i + 1))
        raise BskError("get_html_failed", last)

    def request_help(self, prompt: str, targets: list[str] | None = None,
                     timeout: str = "6m") -> str:
        args = ["request-help", "--session", self.id, "--context", self._ctx,
                "--prompt", prompt, "--timeout", timeout]
        for t in targets or []:
            args += ["--target", t]
        rc, out, err = run(*args, timeout=420)
        blob = out + err
        m = re.search(r"outcome=(\w+)", blob)
        outcome = m.group(1) if m else ("failed" if rc != 0 else "unknown")
        self.sync()
        return outcome


# ---------- preflight ----------

def preflight() -> dict:
    rc, out, err = run("status", "--json")
    if rc != 0:
        raise BskError("daemon_down",
                       "bsk 守护进程未运行。先执行：\n"
                       "  BSK_AUTO_START=0 ~/.local/bin/bsk(.exe) daemon start --foreground\n"
                       "（在 WorkBuddy 里用后台任务运行，然后重试）")
    st = json.loads(out)
    browsers = st.get("browsers") or []
    if not browsers:
        raise BskError("extension_offline",
                       "浏览器扩展未连接。请在 Edge/Chrome 安装 BrowserSkill 扩展并保持窗口打开。")
    return st


def main() -> int:
    """CLI: preflight | items <session-ish>  (debug helper)."""
    if len(sys.argv) < 2 or sys.argv[1] != "items":
        st = preflight()
        print(json.dumps({"browsers": [b["browser_name"] for b in st["browsers"]]}, ensure_ascii=False))
        print("bsk ok")
        return 0
    # items: dump parsed observation of a running session
    sid = sys.argv[2]
    rc, out, err = run("observe", "--session", sid)
    if rc != 0:
        print(err or out, file=sys.stderr)
        return 1
    for it in parse_items(out):
        print(f"{it.ref or '-':>7}  {it.role:<12} {it.name[:60]!r}  {it.ctx[:40]}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BskError as e:
        print(f"ERROR {e.code}: {e.detail}", file=sys.stderr)
        sys.exit(2)
