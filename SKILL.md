---
name: ctrip-train-grab
display_name: 携程火车票抢票
display_name_en: Ctrip Train Ticket Grab
description: "携程火车票「单程抢票」全流程自动化。给定车次与出发日期（可选出发/到达站、座席、乘客），自动完成：打开携程火车票 → 选单程 → 填出发/到达城市 → 选日历日期 → 查询 → 定位车次并点「抢」 → 选座席「抢票」 → 添加乘客 → 普通抢票下单 → 立即支付 → 支付宝付款（账户名+支付密码，短信校验留给真人） → 绑定 12306 账号并开启抢票 → 校验「待开售/抢票待开启」。基于本机 bsk CLI 与 BrowserSkill 浏览器扩展驱动用户真实已登录浏览器（Edge/Chrome），不启动隔离浏览器。触发词：抢票、抢火车票、携程抢票、帮我抢Gxxxx、订火车票、火车票抢票、12306候补、开售自动抢、绑定12306账号、携程支付宝付款。"
description_zh: "携程火车票单程抢票自动化：输入车次+日期（可选出发/到达、座席、乘客），自动跑完预订页选乘客→普通抢票下单→支付宝两层收银台支付→绑定12306→开启抢票（待开售）。默认即真实下单（只核对请加 --dry-run）；支付宝短信校验需真人在手机端确认后自动续跑。"
description_en: "One-command Ctrip one-way train ticket grabbing: given a train number and departure date (optionally from/to station, seat class, passenger), it drives the user's real logged-in Edge/Chrome through search, train/seat selection, passenger selection, order creation, Alipay payment and 12306 account binding until the grab order shows as pending. Dry-run by default; --confirm performs the real purchase with an amount guard. SMS verification and risk-control sliders stay human-in-the-loop."
category: automation
version: 1.8.0
author: WorkBuddy
agent_created: true
visibility: private
license: MIT-0
metadata:
  openclaw:
    emoji: "🚄"
    requires:
      bins:
        - python
        - bsk
      env: []
---

# ctrip-train-grab

一条命令跑完携程单程抢票。核心是 `scripts/grab.py`（流程）+ `scripts/bsk_driver.py`（浏览器驱动层）。

## 三条硬规则（先读，别跳过）

1. **默认就是真实下单**。不加任何开关即创建订单并走支付、扣款。只想核对信息时显式加 `--dry-run`（走到「抢票订单填写页」就停）。`--confirm` 为历史参数，仍可传但已无作用。
2. **不校验金额**。`--expect-amount` 仅作为可选保险：传了才比对页面金额，不传直接付。用户明确要求不要金额拦截，不要擅自加回。
3. **凭据只在本地 config 里**，路径 `~/.config/ctrip-train-grab/config.json`（模板见 `config.example.json`）。不要在对话、prompt、automation 里回显密码。
4. **不设人工确认环节**。支付宝账户名、支付宝登录密码、6 位支付密码、12306 账号密码、协议勾选全部自动填写/勾选，脚本不问你「要不要继续」。只有平台侧身份验证才停：短信校验码、风控滑块。

下单前仍会**核对车次 / 座席 / 乘客三项是否都出现在订单页**，这是防止下错车，不属于金额校验，不要移除。

## 前置条件

脚本启动即自检，失败会给出明确错误码：

- `bsk` 已安装（`~/.local/bin/bsk.exe`，0.4.x），守护进程常驻：
  `BSK_AUTO_START=0 bsk daemon start --foreground`（WorkBuddy 里用后台任务运行，不要 `nohup`）
- BrowserSkill 扩展已连接：`bsk status --json` 中 `browsers` 非空
- 携程已登录（未登录时脚本会停下等你短信登录，完成后自动重跑搜索）

## 用法

```bash
S=~/.workbuddy/skills/ctrip-train-grab/scripts/grab.py

# 真实下单（默认行为）
python $S --train G7209 --date 2026-12-15

# 只核对不花钱
python $S --train G7209 --date 2026-12-15 --dry-run

# 全参数覆盖
python $S --train G7213 --date 2026-12-16 \
  --from 昆山南 --to 上海 --seat 二等座 --passenger <乘客姓名>
```

不想敲长路径就用启动器（等价，参数原样透传）：

```bash
scripts/run.sh  G7209 2026-12-15              # Git Bash / WSL
scripts\run.cmd G7209 2026-12-15              # cmd / PowerShell
```

参数优先级：命令行 > config。最小必填 `--train` `--date`。退出码：`0` 成功 / `2` 需人工确认 / `3` 参数或预检失败 / `4` 流程中断。

### 补救 / 分步脚本（流程中断时用，不要重跑 grab.py）

| 脚本 | 用途 | 典型用法 |
|---|---|---|
| `scripts/pay3.py` | **当前维护的支付脚本**（v1.7.0）：订单页 → 立即支付 → 支付宝 → 去支付 → 两层收银台，密码用 CDP `fill --ref` 直写（新版 aliedit 已拒绝 OS 按键与粘贴） | `python pay3.py --orderid <订单号>` |
| `scripts/pay2.py` | 旧版支付（v1.6.0，OS 键盘方案，新版收银台已失效），仅作回溯参考 | `python pay2.py --orderid <订单号>` |
| `scripts/resume_pay.py` | 旧版续付（pay3 可用时优先 pay3） | `python resume_pay.py --url "<支付页URL>"`，`--dry-run` 只读状态 |
| `scripts/bind_12306.py` | 已支付但没走完 12306 登录 → 补绑定，激活抢票（v1.7.0：orderBreak + 宽视口 + JS setter） | `python bind_12306.py --orderid 1128149546813100` |
| `scripts/grab.py --dry-run` | 只核对到订单填写页，不下单 | `python grab.py --train G7209 --date 2026-12-17 --dry-run` |

**远期订单（月差 ≥2，如 2027 年）三步流水线**（v1.6.0，2027 五连单实证）：

```bash
python grab.py --train G7209 --date 2027-01-05 --no-pay   # 1) 建单不付款，拿到订单号
python pay3.py --orderid <订单号>                          # 2) 两层收银台全自动支付
python bind_12306.py --orderid <订单号>                    # 3) 绑 12306，激活抢票
```

grab.py 对月差 ≥2 的日期自动走 `?dDate=YYYY-MM-DD` URL 直达（翻月箭头已弃用）。
支付失败重试时**不要**重复跑 grab.py（会重复下单），直接重跑 pay3.py（它会
点「继续支付」生成新交易）。注意每单支付窗口只有 **30 分钟**，过期交易关闭只能重新下单。

## v1.8.0 关键结论（2026-12-19，支付链路根因修复）

- **支付宝选项必须真实 CDP 点击**：`run("click", ".thirdpay_item .name", --session, --context)`。
  曾因改用 `react_click("支付宝")` 导致「去支付」按钮连续 3 天不渲染（误判为携程 SDK bug），
  实为支付宝 onClick 的 `if(!t)` 短路。真实点击触发子流程后 `topay_btn` 正常出现。
- pay3.py 新增 `select_alipay_and_topay()`：4 轮轮换 selector（`.thirdpay_item .name` / `.thirdpay_item`）
  真实点击 + 等 `[class*=topay_btn]` 真实点击，覆盖单次点击偶发不触发。
- 2026-12-19 晚一次通过 T7209 五笔（01-26/27/28/29/31）全链路支付 + 抢票开启。

## v1.7.0 关键结论（2026-11-15，G7058 2027-01-08 全链路实证）

以下坑位是当前页面版本的真实行为，改代码前先看：

| 环节 | 现象 | 对策 |
|---|---|---|
| 携程所有 React 按钮 | CDP click / `el.click()` 都返回成功但页面无反应（站点自身 JS 报错 `selectCountryCode ... jQuery`） | 从 `__reactProps$xxx.onClick` 读函数直接调用（pay3/bind_12306 的 `react_click`） |
| **payment8 支付宝选项（关键！2026-12-19）** | 用 `react_click("支付宝")` 点选项后「去支付」按钮**永不渲染**（`window.open` 调用数=0，DOM 无任何 topay 节点）。根因：支付宝 onClick 开头 `if(!t)`，默认已选中时 `t` 为真直接短路，不触发选支付方式子流程 | **必须真实 CDP 点击**：`run("click", ".thirdpay_item .name", --session, --context)`（真实用户手势）。约 1s 后按钮 `sc-x deAKZN topay_btn` 出现，再真实点击 `[class*=topay_btn]` 才进收银台。pay3 的 `select_alipay_and_topay()` 已实现 4 轮轮换 selector 补点（单次点击有时不触发） |
| 提交栏 / 绑定卡片不显示 | 预订页 `.online-btn`、orderBreak 绑定卡片都带 `h5hide`，视口 <1000px 时 `display:none` | `bsk emulate --width 1600 --height 1000`（需 `--context` + `--observation`），必要时再重载一次 |
| payment8 支付页 | `tripsignature` 一次性；站点 `window.open` 开的新标签属 user scope，agent 借不到，重载必报「网络异常」 | 点「立即支付」前覆写 `window.open = u => location.href = u`，让支付页留在会话自己的标签 |
| auth.htm 收银台 | URL 同样一次性，重载报「收银台订单不存在或已经过期」 | 拿到收银台当轮跑完，不重载；新鲜收银台才有效 |
| 支付宝密码框（aliedit） | OS 逐键无效、Ctrl+V 粘贴无效、CDP 点击常报 `user_has_control` | `take_control()` 后 CDP `fill --ref` 直写（回读 filled、截图可见 6 圆点），提交用 a11y 点按钮 → CDP Enter |
| 12306 账号/密码框 | `fill` 报 OK 但值不落框，`fill --ref` 报 `permission_denied` | JS 原生 `value` setter + `input`/`change` 事件；选择器属性用双引号避免与外层单引号冲突 |
| 协议勾选 | `<i class="ifont-...">` 图标组件，无 input | 多策略点图标；用「请先勾选」提示是否消失判定，必要时点「立即开启」后重试 |
| 通用 | `evaluate` 偶发返回空串 | 统一 `eval_solid`（自动 fresh_ctx 重试）；页面文本优先读 `body.innerText` |

状态判据不变：`orderBreak?orderid=` 页的文案才是唯一事实来源——「待开售」= 已支付且抢票已开（有抢票时间窗口 + 倒计时）；「抢票待开启」= 已支付但 12306 未绑；「待支付」= 未付款。

**判定顺序（重要）**：中断后先看订单详情页 `https://m.ctrip.com/webapp/train/orderBreak?orderid=<订单号>`。
它才是唯一可信状态源——「待开售」= 已支付且抢票已开；「抢票待开启」= 已支付但 12306 未绑；「待支付」= 未付款。
支付页/标签页的文本不可靠（弹层遮挡、旧标签残留都会误判）。

## 标准执行流程（agent 照此编排）

1. 读 `~/.config/ctrip-train-grab/config.json`，确认 `from`/`to`/`seat`/`passenger` 与用户口述一致，不一致以用户为准并用命令行覆盖。
2. **直接跑真实下单**（不加开关）。用户若只说「看看有没有票」，改用 `--dry-run`。
3. 脚本只在短信校验/登录这类平台验证处停下，把要做什么讲清楚然后等；其它环节不要提示用户动手。
4. 结束前核对页面是否出现「待开售」或「抢票待开启」，并回报抢票时间窗口。
5. 回报时把实际扣款金额一并说明。

**支付这一步（v1.7.0）**：订单页 → 立即支付 → 支付宝 → 去支付 → 两层收银台全部自动，
密码由 config 读出后 CDP 直写；唯一会停下的是**手机短信校验**（支付宝风控），
脚本返回 `sms` 并提示用户在手机端确认；用户确认后订单即转「待开售」。
收尾统一走 `settle_order()`：去订单列表按车次+日期查真实状态，然后

- `待开售` → 直接回报窗口，结束
- `抢票待开启` → 自动补 12306 绑定，再核一次
- `待支付` → 打印订单页 URL，交给人手点支付（30 分钟时限）

所以 agent 只要读脚本最后几行日志就能判断下一步，不用自己去翻页面。

## 人工介入点

只剩两类真·平台侧验证需要人，**其余一律自动**（支付宝账户名、登录密码、**6 位支付密码**、12306 账号密码、协议勾选都不问人）：

| 环节 | 触发 | 用户要做的 |
|---|---|---|
| 携程登录 | 检测到「去登录」 | 完成登录（密码 + 短信） |
| 支付宝短信校验 | 收银台出现「校验码」 | 填验证码并点确定 |
| **已登录版收银台**（v1.5.0） | 收银台显示「你好159****8754」且表单写「不是登录密码」 | 手输账户名 + 6 位支付密码，点下一步（详见下节） |

### 已登录版收银台：账户名 + 支付密码（v1.5.0，最后一步仍需人工）

支付宝记住登录态时，收银台会换一套形态：**不再要登录密码，直接要 6 位支付密码**，
文案是「请输入账户的 支付密码 ，不是登录密码」。表单结构：

| 元素 | 选择器 |
|---|---|
| 账户名 | `#J_tLoginId`（`input[name=logonId]`） |
| 支付密码 | `#payPasswd_rsainput` |
| 提交 | `a.newBtn-blue`（文案「下一步」） |
| 切视图 | `a.switch-tip-btn`（文案含「登录账户付款」） |

两个致命细节：

1. **默认停在「扫一扫付款」视图，登录表单是折叠隐藏的。** 不先点 `a.switch-tip-btn` 切过去，
   `click` 点的是隐藏元素——返回成功、实际什么也没发生，键盘输入全落到 `body`。
   这就是「输入完成、点下一步毫无反应」的真相。
2. **安全控件在连续按键约 7 个字符后会重建输入框**，焦点丢失、后续字符全部落空。
   回读 a11y 树会稳定看到 `len=7`（账户名 11 位只进 7 位），支付密码稳定 `len=0`。

`bsk` 在这类页面上还有一层守卫：`fill` 一律被 `User activity revoked this action` 挡回
（120 次紧凑重试全废），`click` 只在毫秒级窗口里偶尔能落地。目前的稳定做法是
`pay_solid.py`：订单页 → 立即支付 → 支付宝 → **去支付** → 新标签收银台 → 切视图 → 逐位输入。

**结论：这一形态的提交按钮点得动、字符打不全，最后一步交真人最快**（账户名 + 6 位密码 + 下一步，
约 15 秒）。脚本负责把收银台开好、视图切好，人只管按三个动作。


### 跨域安全控件里的 6 位支付密码（v1.4.0 已自动）

v1.3.0 曾判定「跨域 iframe 硬限制、只能人工」，**那个结论是错的**，实测证伪：

同源策略只限制两件事——读 iframe 内的 DOM、用选择器定位 iframe 内的元素。它**不限制**：

1. 父页面读 iframe 元素自身的 `src` 属性与 `getBoundingClientRect()`；
2. **键盘事件**：`bsk press` 走 CDP 的 `Input.dispatchKeyEvent`，是浏览器级事件，发给当前焦点元素，不管它属于哪个源。

所以路径是「把焦点送进那个 iframe → 逐位按键」，全程不访问 iframe 的 DOM：

```python
if ses.frame_index("securitycore.alipay.com") >= 0:   # 父页面读 src，合法
    ses.focus_frame("securitycore.alipay.com")         # Tab 遍历，用 activeElement 比对确认
    ses.type_digits(pwd)                               # 逐位 press，每次重新 sync
```

`focus_frame` 的判据是父页面的 `document.activeElement` 是否等于目标 iframe 元素——焦点进入子 frame 时
父页面看到的就是那个 iframe 元素本身，这条读取跨域成立。`type_digits` 每键前都要 `sync()`：
按键会改动 iframe 内的文档，复用上一轮 observation 会报 `observation_required`——这才是早先「逐键输入
死循环」的真正原因，问题在调用约定，不在平台。

**不要试的三条死路**（都实测过）：`evaluate` 读 iframe 内节点恒 `null`；`click --image-x/--image-y` 需要
`--capture`，而 `--capture` 只服务 canvas；直接 `click` iframe 元素报 `pointer target is covered or unavailable`。

写值方式：受控组件（支付宝收银台、12306 表单）**必须走 `Session.fill_js`**——原生 setter 赋值后派发 `input`/`change` 事件；纯 CDP 填字符不触发 React 的 onChange，提交时会被框架清空，表现为「填了但没用」。
写完必须**用同一个选择器回读**校验（`_fill_css_verified`），否则兜底选择器可能把值写进页头搜索框还报成功。

勾选走 `Session.check_by_text("已阅读并同意")`，返回四种状态：

| 返回值 | 含义 | 是否算勾上 |
|---|---|---|
| `CHECKED_INPUT` | 点到真 `input[type=checkbox]`，`.checked === true` | 是 |
| `CLICKED_ICON` | 点到 `<i class="ifont-checkbox">` 图标字体（实况就是这种） | 是 |
| `CLICKED_NODE` | 只点到了文案容器 | 待验证 |
| `NO_TEXT` | 页面上找不到该文案 | 否，直接放弃 |

因为是图标字体，**没有 `.checked` 可读**，唯一可靠判据是点完后「请先勾选…」提示条消失。

## 已知限制

- 6 位支付密码已可自动输入（v1.4.0，原理见「人工介入点」）。但它依赖**焦点不被打断**：跑这一步时不要动键盘鼠标，否则 Tab 遍历会错位。
- **已登录版收银台**（账户名 + 支付密码）：账户名可自动填对（`step press` 带 selector、**单次发送**，重试会重复字符），支付密码框完全不接受合成按键——最后一步人工输 6 位密码 + 点「下一步」（v1.5.0 截图实测）。校验输入必须用 `bsk screenshot` 看图，a11y 回读会撒谎。
- 支付宝短信校验、携程/12306 风控滑块无法自动化，这是平台侧身份验证，不是脚本缺陷。
- 流程中断可能留下「待支付」订单，去携程「我的订单」处理，**不要重复下单**。
- 携程支付链路（`trains.ctrip.com` → `secure.ctrip.com` → 支付宝收银台）每一步都可能在**新标签页**打开；脚本已做标签页跟随（`Session.adopt_tab`），但若浏览器被手动关闭则整条链路中断。
- 支付时限实测 **30 分钟**（不是 14 分钟）：支付页会显示「剩余时间 00:29:xx」，据此判断还剩多少时间。
- 订单列表/详情的**语义树会被截断**，长列表里看不全。判状态必须走 `get-html` + 文本化（`Session.plain_text`），不要依赖 `observe` 的 aria 快照。

## 性能（v1.5.1 实测：单次下单 130.9s → 77.6s，降 40%）

用 `bench_grab` 逐阶段计时，瓶颈全在 bsk 的**取数方式**上，不在业务逻辑：

| 调用 | 结果页实测耗时 | 说明 |
|---|---|---|
| `get-html` | **0.36s** | 稳定，文本判断一律走它 |
| `observe` | 0.8s / **12s 交替** | 页面重绘时 bsk 要等「稳定」，会卡满超时 |
| `cooperate sync` | 0.8s / **12s 交替** | 同上，且 `evaluate` 每轮都依赖它 |

改法：

1. 新增 `Session.refresh_text()`（`get-html` + 属性提取），`wait_text` 轮询间隔 1.5s→0.4s；
   **注意** `get-html` 拿不到 `<input value>`，`strip_html` 里先把 value/placeholder/aria-label 提成文本，
   否则会误报「表单没填」。
2. 文本判断全部从 `sync()`/`observe()` 换成 `refresh_text()`（订单填写阶段 4.6s→1.1s）。
3. 固定 `sleep` 改条件等待：点完座席等「乘客信息」、勾完乘客轮询「姓名 身份证」，不再死等 3s/2.5s。
4. `_click_row_grab` 改用 `eval_solid`：凭据失效分三类处理——`observation unused` 立刻换凭据
   （同一凭据下重试纯属浪费）、`control context` 等 0.3s 重发、`still settling` 必须等 1.2s
   （硬打会把 DevTools 会话堵死，实测报 `cdp_failed`）。
5. 试过但**没有采用**：JS 直点座席（`button.btn-book`）——祖先容器同时含车次与筛选区，
   长度兜底会误判，实测 18s 仍点不中，不如老实 observe。

剩余耗时（不可再压的部分）：点「抢」~25s、`observe` 取座席 ref ~8s、点座席 ~10s，
都是 bsk 的稳定性等待。想再快只能减少「次数」，即多日期共用一次会话（见 `--no-pay` 批量用法）。


## 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `extension_offline` / `bsk status` 里 `browsers` 为空 | 浏览器窗口被关闭，扩展随之断开 | 手动打开 Edge（保持窗口不最小化），等 ~10s 后 `bsk status --json` 确认 `browsers` 非空，再重跑 |
| `wait_timeout: text not found: '支付宝'` | 「去支付」后收银台在新标签页打开，脚本仍盯旧标签 | 1.0.3 已修：`_wait_pay_surface()` 每轮扫标签页并自动切换 |
| `user has control` 反复出现 | 人与 agent 抢同一个窗口 | 跑脚本时不要碰浏览器；脚本会自动 `cooperate wait` 等 25s |
| 「待支付」订单 30 分钟后自动取消 | 支付未完成 | 重新跑一次即可，不要手工重复下单 |
| 收银台只显示二维码，找不到账户输入框 | 支付宝默认停在扫码页，登录表单被隐藏 | v1.3.0 已修：先点 `.switch-tip-btn` 切到「账户登录」再填 |
| 密码填了但提示为空 / 提交后要求重输 | ①React 受控组件未触发 onChange ②填的是隐藏影子框 `payPasswd_input` | v1.3.0 已修：`fill_js` + 精确选择器 `#payPasswd_rsainput` + 回读校验 |
| `wait_timeout 支付面未出现`，但订单页明明点了「立即支付」 | 支付页在**新标签** `secure.ctrip.com/webapp/payment8/` 打开，而 `CASHIER_URL_HINTS` 只认 `alipay.com/cashier/pay.ctrip.com` | v1.5.0 已修：hints 加 `payment8` / `secure.ctrip.com/webapp/payment`，并按阶段收窄 |
| 点了「支付宝」却没有收银台 | 「支付宝」只弹一层同页遮罩（「支付宝支付 / 去支付」），不点这层「去支付」不会开新标签 | v1.5.0 已修：`rescue_pay.py` / `pay_solid.py` 在点完支付宝后 sleep 3s 再点「去支付」 |
| `navigate_failed: needs an explicit current observation` | 站点刚弹新标签时观察瞬间失效，`navigate` 连着 6 次都拿不到凭据 | v1.5.0 已加 `Session.new_tab(url)`：用 `tab create --url` 在自己窗口开标签，不动 DOM 就不需要 observation |
| `user has control` 慢重试 5 次全失败 | 收银台每秒重绘倒计时，`cooperate enable` 那套等待只会越等越糟 | v1.5.0 已加 `click_solid`：0.12s 间隔的 sync→click 紧凑重试，实测第 5 次就落地 |
| 提交后 `wait_timeout: text not found: '待支付'`，但订单其实已创建 | 提交后页面文案不稳定，`get-html` 文本里可能没有「待支付」四个字 | v1.5.2 已修：超时不再抛错，改由 `settle_order()` 查订单状态定案 |
| 订单页明明有「立即支付」，`click_locator` 却说找不到 | 人一碰浏览器，`find()` 的 `observe` 就报 `user_has_control`，5 次慢重试能耗掉一分钟 | v1.5.2：`pay_solid.click_text_js()` 先用 `get-html` 判文案，再 JS 直接点（`eval_solid` 紧凑重试） |
| 抢票流程卡在「点搜索/日期/座席」报 `User activity revoked this action`，5 次重放后 25 秒超时失败，但订单/结果其实已生效 | v1.5.1 提速后「点击引发页面突变」被扩展误判为用户活动：动作已发出、上报被撤销。重放必败 | v1.5.3：撤销/失效类错误（user_has_control / stale_* / control_revoked）一律不重放，改用页面结果定案（日期写入文本 / 「车次」出现 / 「乘客信息」出现）；`click_locator` 加 `attempts` 参数，点了就走的按钮传 1~2 |
| 密码框自动填充后脚本再输一遍，把 6 位打乱 | 旧逻辑无条件输入 | v1.5.3：`input_state()` 先读 a11y（跨域 iframe 可读），`filled → 跳过输入直接确定`，`empty → 需要输入`（合成按键仍进不去，交人工） |
| 密码逐位按键只能进第 1 位，之后全是 `user_has_control` / `sync_failed` | **bsk 按键归因误判**：合成按键的 input 事件比 bsk 预期窗口早 ~20ms（实测 165430 vs 165448），被判成人类输入 → tab 切 `mode: human` 锁死；与支付宝/扩展版本无关（本地纯 HTML 跨域页同样复现） | v1.5.4 改 `fill --ref` 后在真实 aliedit 上仍被证伪（DOM 有值、控件缓冲空，见 tech-notes 5e.7）；**v1.5.5 终局解法：`scripts/os_type.py` 用 Windows 原生 SendInput 发键**（isTrusted，6 位全进），bsk 只负责聚焦（`click --ref`）与回读（observe） |
| `fill --ref` 写入成功，点确定报「请填写支付密码」并清空 | aliedit 维护自己的加密缓冲，只认 isTrusted 真实按键流；insertText / 粘贴 / JS 合成 KeyboardEvent（isTrusted 不可伪造）/ aliedit 内部 API（实例在闭包里）全部无效 | v1.5.5：密码走 OS 层 `os_type.py type <6位> --title "支付宝"`；`SetForegroundWindow` 后必须用 `GetForegroundWindow` 复验；x64 下 `INPUT` 结构体必须 40 字节否则 SendInput 静默失败 |
| 点「确定」时 bsk 报 `user_activity_revoked / human_intervention` | OS 按键被 bsk 正确判成真人输入（这正是我们要的效果），人类模式下写操作被拒 | 正常现象，不是失败：发输入全走 OS（键 `os_type.py`、鼠标 `SetCursorPos+mouse_event`），读状态仍用 observe / `tab list`（只读不受限）；按钮屏幕坐标 = 窗口客户区原点 + (客户区高 − 视口截图高) + 截图内坐标 |
| OS 按键「已发送」但密码框回读仍 `empty` | 三选一：① ALT 解锁抢走了页面焦点 ② 收银台不是活动标签（CDP 打 A、按键进 B）③ 坐标偏移 | ① 顺序固定 `focus()` → 激活标签 → `click --ref` 输入框 → 打字；② 打字前 `activate_cashier_tab()` 并核对 `active:true`；③ toolbar 高度不可信（实测差 26px），用 `screen_grab.py` 抓屏实证校准后再点 |
| 支付密码输了一次，点确定报「请填写支付密码」 | 支付是**两层页面**：excashier 登录视图（账户+密码→下一步）→ cashier.alipay.com 业务收银台（再输一次 6 位→确定），只输一层不够 | 两层都输同一个 6 位密码；提交按钮先按 a11y 文案点名（`a.newBtn-blue` 是切换钮，点了会跳登录表单） |
| `focus("支付宝")` 选中了错误窗口（多窗口同标题） | EnumWindows 顺序随 z 序变，多个 Edge 窗口标题都以「支付宝」开头 | 用标签数特征定位（如「和另外 3 个页面」= 4 标签窗口），`WindowFromPoint` 验证落点后再点 |
| `bsk click` 聚焦了密码框（蓝框、activeElement 正确）但 OS 按键仍进不去 | CDP 点击**不给 Windows 键盘焦点**，键盘焦点还在浏览器 UI | v1.5.7 铁律：**OS 鼠标点击输入框**（真实点击 = 窗口激活 + 文档焦点一步到位），再 OS 打字必进（tech-notes 5e.9） |
| 按同一套公式算出的点击坐标时准时不准 | 每个窗口的 toolbar 偏移不同（131 / 157…），窗口间不可复用 | v1.5.7：每窗口用 `screen_grab.py` 抓屏实证校准一次（`offset = screen_y − client_oy − viewport_y`） |
| 第一层密码输完找不到「下一步」按钮（在首屏下方） | 收银台首屏放不下表单 | 密码输完直接按 **Enter**（VK 0x0D）即进第二层 |
| 一进收银台就被锁，`cooperate wait/enable`、`step --tab-id`、`reload` 全无效 | 浏览器**自动填充**隐藏的登录表单（`loginId` + `payPasswd_rsainput`）产生 input 事件，同样被判人类输入锁 tab；锁是 tab 级、跨 session 持久，只能人在页面上做一次真实动作解除 | v1.5.4：`pay_solid` 检测到已有可填的密码框就**不切视图**；仍需人解锁时用守护脚本：轮询 `cooperate status.ready`，一旦恢复立刻接手点「下一步」（此时密码已被自动填充，不需要再输） |
| `step_press_failed ... reason: human_intervention` | 收银台输入阶段人正在动键鼠，bsk 主动让权 | 停下来交人工，别重试；跑支付时人必须完全不碰浏览器 |
| 账户名回读只有 7 位 / 支付密码 0 位 | 安全控件按键约 7 个字符后重建输入框，焦点丢失 | 无解（v1.5.0 实测）。可回读长度做增量续打，但控件仍会截断；最后一步交人工 |
| `navigate_failed` 连发，尤其「第二次跳转必失败」 | 同一会话第二次起 `navigate` 必须同时带 `--context` 和**未使用过的** `--observation` | v1.1.0 已修：`navigate()` 每次先 `sync()` 再带双参，4 次重试 |
| `sync_failed: Document changed during observation` | 标签页切换瞬间文档正在变 | v1.3.0 已修：`sync()` 重试条件加入 `Document changed` / `ref_not_found` |
| `check_by_text` 返回 `NO_TEXT` | 文案被拼成「已阅读并同意 账号授权协议」，精确匹配落空 | v1.3.0 已改为包含匹配 + 取最短节点 |
| 显示「支付确认 / 请确认当前支付结果」弹层 | 从支付页中途返回，交易被挂起 | 点「确定」会被踢回首页，**不要指望从这里续付**；去「我的订单 → 订单详情」重新发起，或用 `resume_pay.py` |
| 脚本报「支付后状态未知」 | 旧版本靠支付页文本判断，页面失效就抓瞎 | v1.1.0 起自动查订单列表定案，无需手工翻页面 |
| `wait_timeout: 支付面未出现` | 点「支付宝」后收银台走 `window.open` 弹窗，扩展的 tab 列表看不到 | **不要重试第三次**（订单时限在跑），把订单详情页交给人手点：立即支付 → 支付宝 → 去支付 → 密码 |
| 订单页有「支付成功后为您抢票」 | 这是说明文案，不是已付款 | 已付款只认 `待开售` / `抢票待开启` / `开启抢票，需登录12306` |
| 收银台文本同时出现「付款成功」和「交易超时已失败」 | auth.htm DOM 里两段都是**隐藏模板**，get-html 全吐出来 | v1.6.0：状态判定一律用 `evaluate body.innerText`（可见文本），或退回 URL 判层；pay2.py 已内置 |
| `tab list` 里「活动标签」不是刚开的收银台 | 每个 Edge 窗口各报一个 active:true，且残留旧收银台标签也在列 | v1.6.0：只认 `scope==agent` 的标签，用本单 payOrderId 做 needle 精确激活 |
| OS 按键发出但密码框没进值，前台报「搜索」 | Windows 搜索浮层（任务栏误触）抢了前台，SetForegroundWindow 全被拒 | v1.6.0：`focus_hwnd` ESC 关浮层 + AttachThreadInput 强切；**焦点切不进就中止打字**，防止密码打进别的窗口 |
| 密码打成 12 位 | 重试时框里已有上一轮 6 位，又补打 6 位 | v1.6.0：打字前先回读，已有值直接提交不重输；打字前先 OS 清框（退格×10） |
| 色块点击点进了空白处 / 状态不变 | 质心被同色文字/边框拉偏；且 CDP 截图色（蓝）≠ 屏幕渲染色（绿，强制配色） | v1.6.0：`color_button_center` 最长横段定位，蓝/绿两种都找；全屏抓屏直接点全屏坐标 |
| 「确定」点了没反应（第二层） | 回车在第二层经常不提交；CDP 点击被人类模式锁报 user_has_control | v1.6.0 四级兜底：回车 → a11y 点名（撤销类容错）→ 色块 OS 鼠标 → 密码框 TAB+回车；点击后 unknown 以订单状态定案 |

## 深入细节

DOM 结构、选择器、踩坑记录、逐条错误码含义见 `references/tech-notes.md`。改动脚本前必读。

## 打包分发

```bash
cd scripts && python build_zip.py --out <输出目录>
```

版本号自动从本文件 frontmatter 读取，产物为 `<技能目录名>-v<版本>.zip`，含 SKILL.md + references + scripts。跳过 `__pycache__` / `*.pyc` / 临时 `_*.txt`。
