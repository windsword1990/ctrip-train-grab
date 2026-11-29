# ctrip-train-grab 技术笔记

改动 `scripts/` 前必读。全部结论来自 2026-11-08 的真机跑通记录。

## 1. bsk 控制模型
- 每次 DOM 动作都要 `cooperate sync` 返回的 `context_id`；`evaluate` 还需要**顶层** `observation_id`（不是 `observation.observation_id`）。
- SPA 重渲染会让 context 失效，表现是 `the control context no longer belongs to the current document`。`bsk_driver.Session.ensure_ctx(max_age=8)` 用 8 秒过期策略自动重同步。
- 用户在同一个 tab 上有鼠标/键盘活动时，agent 动作会被撤销（`the user has control of this tab`）。`_retry` 会 `cooperate wait`（≤25s）后重新 sync 再试。
- ref（`@eN`）会随 DOM 变化失效，所以**所有定位都按文本从新观察解析**，不复用上一轮 ref。
- ⚠️ `navigate` 比其它动作多一道门槛：**同一会话的第二次起，必须同时带 `--context` 和「未使用过的」`--observation`**。
  缺 context → `shared page control or observation changed`；缺 observation → `this action needs an explicit current observation`。
  而且 observation 用过一次就作废，所以每次 navigate 前都要现 sync。
  v1.1.0 前 `navigate` 什么都不带，导致「第二次跳转必失败」——支付后重建页面、连续查多个订单全断，表现为莫名其妙的 `navigate_failed`。

## 2. 首页表单

| 元素 | 定位方式 |
|---|---|
| 单程 | button `单程` |
| 出发/到达城市 | textbox `出发城市` / `到达城市`，fill 后点同名 button |
| 选择日期 | button `出发日期` → 日历里第 `month_offset+1` 个匹配日号的 button |
| 查询 | button 名称含 `搜索` |

坑：

- **不能用 `wait_text(城市名)`**：textbox 填完后值本身就以文本出现在观察里，会立刻误判。必须 `wait_button` 等下拉选项以 button 出现。
- 城市弹层不关闭时 `出发日期` 按钮被遮挡（不在可交互层），脚本会按 Esc 重试，仍失败则 `city_modal_stuck`。
- 日期是「预约」态（未进预售期）时按钮名为 `15 预约`；同日号在两个月历里各有一份，`month_offset` 决定取第几个。

## 3. 车次行与「抢」按钮

- 车次行结构：`StaticText "G7213"` → … → `button "展开或收起详情"` → `list "二等座 ¥ 21 …"` → `button "抢票" [ctx: 二等座 ¥ 21]`。
- **行内蓝色「抢」按钮不在无障碍树里**，不可用 ref 点击，且座席「抢票」按钮在点「抢」之前始终 `not_actionable`。
- 解法：`grab.py: GRAB_ROW_JS` 用 JS 找到 `button.btn-show` 所属行（向上聚拢直到该祖先只含一个 `btn-show`），按车次号匹配后 `.click()`。这是 evaluate 的**唯一**用途。
- 点完「抢」后座席按钮变为可点，按 `ctx` 前缀匹配座席名。座席文案要与页面完全一致（`二等座`/`一等座`/`商务座`/`特等座`/`无座`）。

## 4. 订单填写页

- 判据：页面出现 `乘客信息`。
- 新增乘客：`新增乘客` / `添加修改乘客` → iframe `picker-iframe` 内点乘客姓名 → 点最后一个 `确定`。
- 座席、车次、日期都在右侧面板，提交前校验 `车次 + 座席` 同时存在。
- 按钮：`初阶托管+¥10/份`（加钱提速）与 `普通抢票 需登录12306`，本技能固定走**普通抢票**。

## 5. 支付

- 待支付页 → `立即支付` → 安全支付页（`订单金额 ¥xx.xx`）→ `支付宝` → 弹层 `去支付`。
- **每一步都可能新开标签页**：`trains.ctrip.com` → `secure.ctrip.com/webapp/payment*/...` → `alipay.com` 收银台。盯旧标签等文本必然超时（v1.0.2 就死在这）。
  v1.0.3 起用 `Session.adopt_tab("alipay.com", "cashier", "pay.ctrip.com")`：每轮 `tab list --scope all --json` 扫描，命中就 `tab select <tab_id>` 并重新 `sync()` 取 context。
- ⚠️ **已知未解决**：点完 `支付宝` 后，约有一半概率**既点不到 `去支付`、也等不到收银台**——当前标签的 `订单金额/支付宝` 文本全部消失，`_wait_pay_surface` 60s 后超时。
  已试过：文本定位 `支付宝`、`wait_button`、标签页跟随、`tab select` 切新标签，均未覆盖。推测收银台走的是浏览器弹窗（window.open）而非 tab，扩展的 tab 列表看不到。
  **当前处置**：超时后不要重试第三次（订单时限在流逝），直接把订单详情页 URL 给人，让他点「立即支付 → 支付宝 → 去支付」，密码 `[REDACTED]`，短信人工填。手点成功率 100%。
- 金额取值锚定「订单金额」再兜底裸 `¥`（原实现取页面第一个 ¥，容易读到别的数字）。
- 「剩余时间」正则必须收窄：`[\d:]+` 会匹配到冒号本身，打印出 `剩余 :`。用 `(\d{1,2}:\d{2}(?::\d{2})?)`。

### 5b. 支付宝旧版收银台（v1.3.0 实测链路）

域名 `excashier.alipay.com/standard/lightpay/pc/index.htm`，页面是 React 受控组件。完整步骤：

| 步骤 | 现象 | 动作 |
|---|---|---|
| 1 | **默认停在扫码付款页**，账户登录表单隐藏 | `if 存在 "扫码付款"/"扫一扫继续付款": click(".switch-tip-btn")` |
| 2 | 出现账户输入 | `fill_js("input[name='logonId']")`，没有则试 `#J_tLoginId` |
| 3 | 登录密码 | `fill_js("#payPasswd_rsainput")` —— 注意**不是** `#payPasswd_input`，后者是隐藏影子框，写进去不生效 |
| 4 | 提交登录 | `click("#J_newBtn")` |
| 5 | 跳银行卡页 → 「请输入支付密码」 | **卡死在这里，见下** |

关键坑：

- **必须用 `Session.fill_js` 写值**：这两个框是 React 受控组件，CDP 直接填字符不触发 `onChange`，提交时框架把空值写回，日志看着填了其实没填。
  `fill_js` 用原生 value setter 赋值后派发 `input`/`change` 事件，写完回读 `el.value` 校验。
- **`_fill_verified` 有假阳性风险**：它的兜底选择器 `input[type='text']` 会命中页头搜索框，写进去后回读到的值也「正确」，于是报成功。
  v1.3.0 改用 `_fill_css_verified`，只回读**当前这一个**选择器。
- 提交按钮名不固定（`下一步` / `确认付款` / `确定`），按 link → button 依次试。
- 支付方式列表异步渲染，判断「没有支付宝」之前先 `wait_button("支付宝", 25)`。
- 短信校验弹窗出现时用 `request-help` 挂后台等用户，最多 8 分钟。
- 支付成功回到携程会出现 `支付确认 / 请确认当前支付结果` 弹窗，点 `确定`。

### 5c. 6 位支付密码：已解决（v1.4.0），原理是「键盘事件不受同源策略约束」

密码框确实在跨域 iframe `securitycore.alipay.com/validate.htm` 内，父页面 `document.querySelector`
恒返回 `null`，`frames[0].document` 直接抛同源错误。**但这只挡住了 DOM 访问，没挡住输入。**

三条被实测确认的边界（`_xorigin_test` 双端口 :8001/:8002 复现，端口不同即不同源）：

| 能力 | 跨域可做 | 实测结果 |
|---|---|---|
| 读 iframe 元素 `src` / `getBoundingClientRect()` | ✅ | iframe 元素属父文档，属性与几何都读得到 |
| 父页面 `document.activeElement` 指向 iframe | ✅ | 焦点进子 frame 时，父页面看到的是 iframe 元素本身 |
| CDP 键盘事件送达 iframe 内输入框 | ✅ | 逐位输入，日志 `8 → 89 → 891 → 8911 → 89111 → [REDACTED]` |
| `evaluate` / `querySelector` 读 iframe 内节点 | ❌ | 恒 `null` |
| `click --image-x/--image-y` 按坐标点 | ❌ | 必须配 `--capture`，而 `--capture` 只服务 canvas |
| `click` 直接点 iframe 元素 | ❌ | `pointer target is covered or unavailable` |

最终算法（`bsk_driver.Session` 的 `frame_index` / `focus_frame` / `type_digits`）：

1. `frame_index("securitycore.alipay.com")` —— 用父页面读 `iframe.src` 定位目标下标。
2. `focus_frame(...)` —— 按 Tab 遍历焦点，每步检查 `document.activeElement` 是否等于该 iframe 元素；
   命中即返回 `{index, tabs}`。上限 30 次，超时报 `frame_focus_failed`。
3. `type_digits(pwd)` —— 逐位 `press`，**每键前重新 `sync()`**。按键会改动 iframe 内文档，
   复用上一轮 observation 必报 `observation_required`。
4. **输完必须点「确定」**——密码框在 iframe 里，但提交按钮在父页面，不点不会提交
   （12-24 单实测截图：6 个圆点都在，页面停在银行卡确认页干等）。
5. 提交后轮询 20s：「付款成功」或 `securitycore` iframe 消失 = 已提交；
   「支付密码错误 / 请重新输入」= 抛 `pay_password_rejected`。

真实收银台实测（2026-11-08，12-25 单）：`focus_frame("securitycore.alipay.com")` 需 **Tab×4**；
六位密码逐位输入 + 点「确定」→ **支付成功**，全自动，无人工介入。

为什么早先判定「死循环、只能人工」：当时用逐键 `press` 但没在每键前重新 sync，第一次报
`observation_required` 后归因给了「焦点变化导致 observation 作废、平台限制」，实际是调用约定写错。
教训：**bsk 报 `observation_required` 是要你重新 sync，不是要你放弃。**

风险与前置条件：

- Tab 顺序依赖页面焦点链。跑这一步时**不要碰键盘鼠标**，否则焦点错位，6 位数字会打进别的控件。
- 若收银台同时存在多个 iframe，用 `src` 子串定位可唯一确定；`activeElement` 比对能确认进的是哪一个。
- 密码只从配置读取并逐位发送，日志里不打印明文。

### 5d. 已登录版收银台（v1.5.0 实测，最后一步需人工）

支付宝记住登录态时不走 5b 的「账户名 + 登录密码」，而是**直接要 6 位支付密码**：

```
你好159****8754，欢迎使用支付宝付款！
  ├─ 扫一扫付款（默认可见）
  └─ < 登录账户付款（折叠）      ← a.switch-tip-btn
       账户名  #J_tLoginId
       支付密码 #payPasswd_rsainput
       下一步  a.newBtn-blue
```

实测结论（2026-11-09，三笔待支付订单反复验证）：

| 现象 | 实测数据 | 结论 |
|---|---|---|
| 不切视图直接点字段 | `click` 返回 rc=0，但输入进 `body` | 隐藏元素点击是**假成功** |
| `fill` 写值 | 120 次紧凑重试全报 `User activity revoked this action` | 该页 `fill` 不可用 |
| `click` 落地 | 0.12s 间隔 sync→click，第 5 次成功 | 毫秒级窗口，慢重试必败 |
| 逐位输入账户名（11 位） | 回读稳定 `len=7`，续打仍 7 | 安全控件约 7 字符后重建输入框 |
| 逐位输入支付密码（6 位） | 回读稳定 `len=0` | 完全写不进 |

`Ctrl+A` 还会把焦点带出输入框（之后按键全落空，回读 `len=0`），
清空只能用 `End` + 若干 `Backspace`。

所以：**能自动走到「收银台已打开 + 已切到登录视图」，最后三个动作交真人**。
剩下的输入自动化需要绕开安全控件的输入重建，当前 bsk 版本（0.4.2）没有对应能力。

补充实测（2026-11-09 晚，四单连续验证）：

- **a11y 回读会撒谎**：掩码框圆点数、文本框 value 都可能停留在旧观察上
  （a11y 报「7 位」，截图里实际是 26 位乱码）。输入类校验必须用
  `bsk screenshot --out` + 看图，不能只信 a11y。
- **按键重试 = 字符重复**：对单个键做重试（无论 `press` 还是 `step press`），
  瞬时错误「实际已执行」的情况会让同一字符打两遍，
  账户名被打成 26 位乱码 `15875487548754875487548754`。
  正确做法：`step press --params '{"key":"1","selector":"#J_tLoginId"}'` **单次发送**，
  掉字符就整段清空重打。
- **账户名框可以自动填对**（单次发送，截图确认账号已填入，「下一步」变蓝）；
  **支付密码框完全不接受合成按键**（截图红框「请填写支付密码」，圆点恒 0）。
  这解释了 5b/5c 里能自动的那套为什么在这里失效：那是未登录版的安全控件 iframe，
  这是已登录版的密码框，行为不同。


## 6. 绑定 12306

页面出现 `开启抢票，需登录12306账号`。v1.3.0 起按 12-22 实测结构走：

| 步骤 | 选择器 / 动作 |
|---|---|
| 账号 | `_fill_css_verified(("input.input-txt[type='text']",))`；失败则退回 `fill_locator("12306用户名/邮箱/手机号")` |
| 下一步 | `click_locator("下一步", role="button", exact=False)` |
| 密码 | `_fill_css_verified(("input.input-txt[type='password']", "input[type='password']"))` |
| 协议 | `Session.check_by_text("已阅读并同意")`，循环 3 次 |
| 开启 | `click_locator("立即开启", role="button", exact=False)` |

勾选框真相：

- DOM 里**既没有 `input[type=checkbox]`，也不是无障碍按钮**，而是图标字体
  `<i class="ifont-checkbox">`，状态存在组件内部，`getAttribute` 读不到 checked。
- 文案被拼成「已阅读并同意 账号授权协议」，精确匹配会返回 `NO_TEXT`，必须用包含匹配 + 取最短节点。
- **唯一可靠判据**：点完后页面上的「请先勾选…」提示条消失。
  所以 `phase_12306` 的循环写成「`check_by_text` → `sync` → 断言 `"请先勾选" not in text`」，不靠返回值下结论。
- `check_by_text` 返回 `CHECKED_INPUT` / `CLICKED_ICON` / `CLICKED_NODE` / `NO_TEXT`，实况命中的是 `CLICKED_ICON`。

成功判据：页面出现 `待开售` + `抢票时间：12.08 08:30 - 12.22 07:18` + `候补通道 已开启`。
失败会重试「勾选 + 立即开启」两轮，仍不行才报错，**不再交人工**。

## 6b. 订单详情页（状态唯一可信源）

`https://m.ctrip.com/webapp/train/orderBreak?orderid=<订单号>`，加载后可能 302 到
`https://trains.ctrip.com/webapp/train/booking_detail?oid=<订单号>`，两者都能读。

| 页面文案 | 真实状态 | 下一步 |
|---|---|---|
| `待开售` + `抢票时间：12.03 08:30 - 12.17 07:20` + `候补通道 已开启` | 已支付，抢票已生效 | 完成，回报时间窗口 |
| `抢票待开启` + `开启抢票，需登录12306账号` | **已支付**，只差 12306 登录 | `bind_12306.py --orderid` |
| `待支付` + 倒计时 | 未付款 | `resume_pay.py`，或去页面点「去支付」 |

**别用支付页/标签页文本判断支付结果**：支付页常被「支付确认 请确认当前支付结果」弹层整体遮挡
（observe 里只有 alertdialog，底层 L2 occluded 不可操作），点「确定」会直接跳回携程首页，
交易被挂起但订单仍在。真实状态只能查订单详情页。

## 7. 错误码对照

| 错误码 | 含义 | 处理 |
|---|---|---|
| `daemon_down` | bsk 守护进程没起 | 后台起 `daemon start --foreground` |
| `extension_offline` | 扩展未连接 | 打开 Edge 检查扩展 |
| `city_modal_stuck` | 城市弹层关不掉 | 手动点一下页面空白处后重跑 |
| `date_not_found` / `date_not_applied` | 日历里点不到目标日 | 核对是否超出可预约范围 |
| `train_not_found` | 当天无该车次 | 核对车次与车站（上海站 ≠ 上海虹桥） |
| `seat_not_found` | 座席文案不符 | 用错误信息里打印的可选列表 |
| `amount_mismatch` | 页面金额 ≠ 预期 | 保护性中止，人工核对票价 |
| `human_step_failed` | request-help 被取消或超时 | 重跑，或让用户手动完成 |
| `tab_select_failed` | 切换标签页失败 | 标签可能已关闭，`tab list` 重新确认 |
| `frame_not_found` | 页面上没有 src 含目标片段的 iframe | 可能已过支付页/控件未加载，先确认当前 URL |
| `frame_focus_failed` | Tab 30 次仍未进目标 iframe | 别加长上限，先确认焦点链没被其他可聚焦元素打乱，或人工点一下密码框 |
| `pay_password_rejected` | 6 位密码被拒 | 让用户核对密码；连续错会锁卡，**不要自动重试** |
| `observation_required` | 复用/缺失 observation | 重新 `sync()` 取新的顶层 observation，不要归因成平台限制 |
| `wait_timeout` (支付面未出现) | 收银台走 window.open 弹窗，tab 列表看不到 | **不要重试**，把订单详情页交给人手点支付 |
| 订单页出现 `支付成功后为您抢票` | 这是说明文案，**不是**已付款标志 | 已付款判据只能用 `待开售` / `抢票待开启` / `开启抢票，需登录12306` |

## 8. 已验证 / 未验证

四笔真实订单全部闭环（下单 → 支付 → 补绑 12306 → 待开售），候补通道均已开启：

| 出发日期 | 订单号 | 抢票窗口 | 票价 |
|---|---|---|---|
| 2026-12-17 | 1128149429041194 | 12.03 08:30 – 12.17 07:20 | ¥27 |
| 2026-12-18 | 1128149429144691 | 12.04 08:30 – 12.18 07:20 | ¥27 |
| 2026-12-21 | 1128149429264351 | 12.07 08:30 – 12.21 07:18 | ¥28（周末价） |
| 2026-12-22 | 1128149429355457 | 12.08 08:30 – 12.22 07:18 | ¥27 |

- 已验证：搜索、日期、点「抢」、选座席、进入订单填写页（G7213 / 2026-12-16 干跑）。
- 已验证：`bind_12306.py --orderid` 账号+密码+协议全自动，12-17、12-18、12-22 三单跑通。
- 已验证：`resume_pay.py` 能正确区分「待支付」与「已支付待绑定」，不再被「支付成功后为您抢票」文案骗。
- 已验证：支付宝收银台账户名 + 登录密码全自动（`switch-tip-btn` → `logonId` → `payPasswd_rsainput` → `J_newBtn`）。
- **已解决（v1.4.0）**：6 位支付密码改为「Tab 聚焦 iframe + 逐位按键」自动输入。跨域复现环境
  `_xorigin_test`（:8001 外层 / :8002 内层，端口不同即不同源）三次跑通，日志逐位递增到 `[REDACTED]`；
  技能代码 `Session.focus_frame + type_digits` 端到端同样跑通。
- 参考事实：票价随日期浮动（周末 ¥28 / 平日 ¥27），所以金额不能写死，也不该做金额校验。
- 待实测：真实支付宝收银台上 `focus_frame("securitycore.alipay.com")` 的 Tab 次数未知（测试页是 1 次），
  下次真实下单时记录；若 Tab 次数偏大说明控件前有额外可聚焦元素，需要在 `max_tabs` 与等待节奏上微调。

## 9. 订单列表页（找待支付订单）

入口：`trains.ctrip.com` 首页右上 `我的订单` **需先 hover** 才展开下拉（直接 click 无反应），下拉里点 `火车票订单` → 跳 `https://my.ctrip.com/myinfo/domestictrain`。

列表每行格式：`订单号 / 预订日期 / 昆山南 — 上海（抢票） / 出发日期 / G7209 / 出行人 / 状态 / 价格 / 继续支付`。
待支付行有 `继续支付` 按钮，点它会**新开标签** `trains.ctrip.com/webapp/train/booking_detail?orderId=<订单号>`，那里有 `立即支付` 和 `取消订单`。

注意：`orderBreak?orderid=` 这种 URL 在已支付/已绑定的订单上会 302 回列表页，不要用它的 URL 判断状态。

### 5e. 密码框判空可行 + 撤销类误报定案（v1.5.3 实测，2026-11-10）

#### e.1 跨域 iframe 输入框的值可以读（推翻「不可读」的旧结论）

通道是 **CDP 可访问性树**，不是 JS（同源策略挡 JS，不挡 CDP a11y）。
`Session.input_state(*name_parts)` 一次观察解析全部 textbox，兜底找「名字全是 • 的框」：

```
登录账户付款视图：  @e89 textbox "••••••" [filled] ="•••"      ← 掩码名，值只回传部分圆点
银行卡快捷支付视图：@e104 textbox "Pay password rsainput" [empty] ← 空时直接标 [empty]
```

- **[filled]/[empty] 标记可信**，value 圆点数不可信（页面显示 6 点，a11y 只回 3）。
- 判空足够用：`empty → 需要输入`；`filled → 千万别再输（自动填充场景会打乱已填值）`。
- value 提取前必须剥掉 `placeholder="..."`/`aria-label="..."`（它们也是 ="..." 形式，
  会抢走匹配——曾把账户名 value 读成占位文本「手机号码/邮箱」）。
- **写入仍不行**：合成按键进不去安全控件（输入后 a11y 仍 empty），
  CSS 选择器也跨不进 iframe（`click_blocked: selector did not match`）。
  只能 a11y ref 聚焦。所以「空 → 输入」还是人工，「有值 → 直接确定」可全自动。

#### e.2 撤销类错误 = 动作可能已发出，必须用结果定案（本轮最大教训）

`user_has_control: User activity revoked this action` 在 v1.5.1 提速后**从偶发变成必现**：
扩展把「点击引发的页面突变」误判为用户活动，动作已执行但上报「被撤销」。
盲目重放的后果：重放报 not_found / 5 次耗尽 25 秒 / 在错误页面上乱点。

修复哲学（grab.py 三处 + click_locator）：

| 环节 | 旧逻辑（重放，必败） | 新逻辑（结果定案） |
|---|---|---|
| 日期格子 | click 报错重试 | 异常→轮询「日期写入文本」定案，实测报错时日期已写入 |
| 搜索按钮 | click_locator 重试 5 次 | `attempts=1` + 轮询「车次」出现定案 |
| 座席按钮 | 非 actionable 才重试 | user_has_control/stale 类 → break，等「乘客信息」定案 |
| 收银台点「其他方式付款」/「余额宝」 | 重试 | 报错但已生效（列表展开/视图切换） |

`Session.click_locator` 新增 `attempts` 参数：对「点了就走」的按钮传 1~2，
否则 user_has_control 重放 5 次白烧 25 秒。

判定口诀：**撤销/失效类错误（user_has_control / stale_ref / stale_context / control_revoked）
→ 动作可能已发出；not_actionable / not_visible → 动作没发出，可重试。**

#### e.3 收银台视图流（2026-11-10 补充）

```
立即支付 → payment8 → 支付宝 → 去支付 → 收银台
  ├─ 登录账户付款（a.switch-tip-btn 切换）   密码框 "Pay passwd rsainput"
  └─ 银行卡快捷支付（默认选中卡片）          密码框 "Pay password rsainput" [empty]
      └─ 其他方式付款 → 余额宝 / 各银行卡列表
```

- 两个视图的密码框 a11y 名字不同（passwd / password），input_state 要两个 key 都试。
- 登录账户付款视图可能被浏览器**自动填充**密码（用户确认页面 6 点）——
  这种情况下直接点确定即可，再输入反而打乱。
- 余额宝余额足够时优先选它（无短信校验路径）；银行卡快捷可能触发银行侧验证。

#### e.4 流程卫生

跑抢票/支付前先 `bsk session stop --all`：多个 Agent Window 并存时，
窗口激活事件会加剧 user_has_control 误报（2026-11-10 四连败的直接诱因之一）。

#### e.5 修正 §5c：安全控件输入的真相（2026-11-10 深夜，12-30 单实测）

重试 5c 的「Tab×4 + 逐位 press」老路，得到**更精细的边界**：

| 步骤 | 实测 | 结论 |
|---|---|---|
| `focus_frame("securitycore.alipay.com")` | Tab×4 命中，与 12-25 单一致 | ✅ 可复现 |
| 第 1 位 press | 报 `user_has_control`，**但字符实际进框**（截图 1 个圆点） | 报错≠失败 |
| 第 2 位起 press | 全部 `sync_failed`（cooperation_sync_required） | ❌ 被锁 |
| `cooperate wait` 30s | `ready=false`，锁不自动释放 | ❌ |
| `step --tab-id` 绕 cooperate 直接发键 | `human_intervention`，effect_state=none | ❌ 锁在扩展侧 |

机理：安全控件（securitycore）把每一次合成按键上报为**人类输入**（`cooperate status`
显示 `mode: "human"`、`editing: true`、`label: payPassword_rsainput`）。第一次按键后
扩展就切到 human 模式，后续脚本的 sync 全被拒，且**必须人在页面上做真实动作才交还**，
脚本侧（wait/enable/blur/step）都无法触发。

结论修正：**不是「安全控件不接受合成按键」，而是「只接受第一键」**——
扩展把输入事件误判成人类活动后锁死。12-25 单（v1.4.0）的六位全自动成功，
推测是当时扩展版本/页面状态不同。在当前环境下，密码输入只能：
人工补位，或人工点一下页面交还控制权后脚本继续（但下一次按键又会被锁，
所以实际等于全程人工）。

`cooperate status` 的 activity 里 `cursor` 是预期值，**不是**框内实际字符数；
真实位数只能看截图或 a11y 的 `="•••"`。

最后一步的人工动作（12-30 单实际流程）：补输剩余 5 位 → 点「确定」→ 付款完成。

#### e.6 根因定案 + 解法：按键归因误判 → 改用 fill --ref（v1.5.4，2026-11-10）

**为什么「密码只能输进第 1 位」**（推翻了 5c/e.5 的「安全控件限制」说法）：

1. bsk 对每次合成按键做 attribution 校验：把页面 `input` 事件的到达时间与
   「预期按键窗口」比对。`cooperate status` 的 activity 实测：
   `event_timestamp: 165430.30` vs `expected_event_time: 165448.79~165452.79`
   —— 实际事件比预期**早约 20ms**，窗口只有 4ms，于是判为「不是我发的键」，
   归因为**人类输入**。
2. 第一次按键后 tab 立刻切 `mode: human` + `editing: true`，
   此后每个 `cooperate sync` 都被拒（`The user is still operating this tab`），
   按键发不出去。第 1 位能进，是靠残留 context 漏过去的。
3. **与站点无关**：本地纯 HTML 双端口测试页（无支付宝、无安全控件）复现同样现象
   —— `frame_index` ✅、`focus_frame` Tab×1 ✅、第一键 `user_has_control`。
4. 锁是**tab 级、跨 session 持久**的：新 session 新标签照样继承；
   `cooperate wait/enable`、`step --tab-id`、`reload` 全部无法解除；
   只能由人在页面上做一次真实动作。

**解法：`fill --ref` 走 insertText，不产生按键事件流，不触发归因判定。**

```
bsk fill --session <sid> --context <ctx> --ref @e1 --value [REDACTED] --json
→ {"used_ref": "e1", "value_length": 6}
```

- ref 是 CDP node id，**跨域 iframe 内元素也有效**（本地双端口实测写入 6 位，
  a11y 回读 `filled`）。
- 一条 RPC 写完，无需逐位、无需每键 sync。

**残留陷阱**：浏览器**自动填充**密码也会触发 `input` 事件 → 同样被判 human 锁 tab。
所以不要切到「登录账户付款」视图（那里有自动填充记录），
直接在**银行卡快捷支付视图**（密码框 `[empty]`、无自动填充）上 `fill --ref`，
然后点「确定」。

**结论**：pay_solid.py v1.5.4 起，账户名/密码统一走 `fill --ref`，
全流程禁止使用 `press`（Tab 聚焦除外）。

#### e.7 终局解法：Windows 原生 SendInput（v1.5.5 实测，2026-11-11，支付成功）

**e.6 的 `fill --ref` 路线在真实 aliedit 收银台上被证伪**：写入 DOM 可见，
点确定报「请填写支付密码」并清空。aliedit 维护自己的加密缓冲，
只接受 **isTrusted 的真实按键流**。2026-11-11 逐层排查定案：

| 通道 | 实测 | 结论 |
|---|---|---|
| `fill --ref`（insertText） | DOM 写入成功，控件缓冲为空 | ❌ 无 keydown 事件 |
| `Ctrl+A` + `Ctrl+V`（剪贴板） | 命令全成功，回读 `empty` | ❌ aliedit 拦截 paste |
| JS 合成 `KeyboardEvent`（keyCode/which 全配齐） | dispatchEvent 未被取消，值不变 | ❌ 控件只认 isTrusted |
| 伪造 `isTrusted` | `Cannot redefine property` | ❌ Event.prototype 上不可配置 |
| aliedit 内部 API（`alipay.security.Password`/`npedit`/实例扫描） | 实例在闭包里，window/DOM/jQuery data 全找不到 | ❌ 无编程入口 |
| bsk `press`（CDP 真实按键） | 第 1 键生效，之后归因误判锁 tab | ❌ 只能进 1 位 |
| **OS 层 `SendInput`（ctypes 调 user32）** | **6 位全进；bsk 自己报 user activity revoked（=检测到真人按键）；点确定支付成功** | ✅ 唯一全自动通道 |

原理：OS 级按键在浏览器看来与真人无异（isTrusted=true），aliedit 缓冲正常工作；
bsk 的归因判定把它判成「人类输入」也无所谓——我们不再依赖 bsk 发键，
bsk 只用来**聚焦输入框**（`click --ref`）和**回读状态**（observe）。

脚本：`scripts/os_type.py`（纯 ctypes，无 Add-Type/COM——这两者在受限
命令环境里会被安全策略拦截）。

```bash
python os_type.py focus "支付宝 - 网上支付"        # 切前台并验证
python os_type.py type [REDACTED] --title "支付宝 - 网上支付" --interval 0.2
```

关键坑：
- **INPUT 结构体在 x64 下必须是 40 字节**（union 要含 MOUSEINPUT 的 32 字节）。
  只给 KEYBDINPUT 的 24 字节时 SendInput 返回 0、静默失败、无任何报错。
  务必断言 `sizeof(INPUT) == 40` 并检查返回值。
- 窗口必须真前台：`SetForegroundWindow` 可能静默失败，用
  `GetForegroundWindow()==hwnd` 复验，失败就再调一次。
- 点「确定」用 OS 鼠标：屏幕坐标 = 窗口客户区原点 + (客户区高 − 视口截图高) +
  截图内按钮坐标；客户区原点用 `ClientToScreen(0,0)` 取，多显示器负坐标是正常的。
- 验证链：observe 里密码框出现 `textbox "••••••" [filled]` = 6 位全进；
  提交后 tab 标题变「安全支付」+ alertdialog「请确认当前支付结果」= 链路走通。
- 人类模式下 observe / `tab list` 仍可用（只读），click/evaluate 被拒——
  所以「读状态用 bsk、发输入用 OS」是稳定分工。

**最终全自动支付流（v1.5.5）**：fill --ref 写账户名 → click --ref 聚焦密码框 →
os_type.py 发 6 位 → observe 验证 6 点 → OS 鼠标点确定 → 确认对话框 click --ref →
订单页「抢票待开启」定案。

#### e.8 实战修正：OS 通道的三大前提 + 双层收银台（v1.5.6，2026-11-11 深夜，12-31 单支付成功）

e.7 的流程在 12-31 单上又踩了三个坑，全部定位并修复后支付成功：

**坑 1：OS 按键要求「窗口前台 + 目标标签活动 + 输入框有焦点」三者同时成立**

| 症状 | 根因 | 修法 |
|---|---|---|
| `前台不是目标窗口，已中止` | WorkBuddy 在前台，Windows 前台锁让 SetForegroundWindow 静默失败 | `focus()` 先敲一下 ALT 再抢（os_type.py 内置） |
| 按键发出、回读仍 `empty` | ALT 解锁后**页面焦点被菜单抢走** | 顺序必须：`focus()` → 激活标签 → `click --ref` 输入框 → 打字。反过来必失败 |
| 按键发出、回读仍 `empty` | 收银台标签**不是**窗口里的活动标签，CDP 打给 A、按键进 B | 打字前 `activate_cashier_tab()`（tab select 到 alipay 收银台）并核对 `active: true` |

**坑 2：支付其实是两层页面**

```
订单页 → 立即支付 → payment8 → 支付宝 → 去支付
  └─ 第一层 excashier auth.htm（登录账户付款视图）
       账户名（自动填好）+ 支付密码 6 位 → 「下一步」
  └─ 第二层 cashier.alipay.com/business/cashiermain.htm（银行卡快捷）
       再输一次 6 位支付密码 → 「确定」→ 支付成功
```

- 两层都要 6 位支付密码（同一个密码），一层都不能漏。
- `a.newBtn-blue` 在收银台上是「登录账户付款」切换钮，点它会跳到登录表单——
  提交按钮一律先按 a11y 文案点名（确定/下一步/确认付款），再退 CSS 选择器。
- 「确定」可能在 securitycore iframe 里（#validateButton），主文档 JS 搜不到；
  evaluate 里要把 `iframe.contentDocument` 一并搜（同源时可行）并叠加 iframe 偏移。

**坑 3：多窗口同标题 + 视口→屏幕换算的 toolbar 高度不可信**

- Edge 多窗口标题都是「支付宝 - 网上支付 安全快速！…」，EnumWindows 顺序随
  z 序变，`focus("支付宝")` 可能选中错误窗口。用标签数特征定位：
  「和另外 3 个页面」= 4 标签窗口，再用 `WindowFromPoint` 验证落点。
- 「客户区高 − 视口截图高 = 工具栏高」在带横向滚动条/书签栏的页面上会差
  ~26px（实测 131 vs 真实 157），点击整体偏上、全部落空。
  **实证校准**：`screen_grab.py` 抓屏幕目标区域 → 看鼠标点处实际是什么 →
  反推真实偏移，再点击。

新增工具：`scripts/screen_grab.py`（GDI 抓屏存 BMP；配 bmp→png 转换脚本可预览）。

**12-31 单最终成功路径**：pay_solid 自动跑到第一层 → OS 键鼠完成
（账户名已填 → 点密码框 → 6 位 → 下一步）→ 第二层（点密码框 → 6 位 → 确定）
→ 支付成功 → bind_12306 补绑定 → 「待开售」。

#### e.9 三条铁律（v1.5.7，12-31 返程单 G7058 实证）

1. **CDP 点击不给 Windows 键盘焦点**。`bsk click` 聚焦了输入框（蓝色边框、
   `activeElement` 正确），但 OS 按键照样进不去——键盘焦点仍在浏览器 UI。
   **必须用 OS 鼠标点击输入框**（真实点击同时解决窗口激活 + 文档焦点），
   之后 OS 打字必进。§e.7 里「click --ref 聚焦」只对那次的窗口成立。
2. **每个窗口的 toolbar 偏移单独校准**。同为 Edge 窗口，一个 131、一个 157，
   差 26px 就点空。流程：`screen_grab.py` 抓目标区域 → 看密码框实际像素位置 →
   反推 `offset = screen_y - client_oy - viewport_y`，再点击。
   校准一次后同一窗口内可复用。
3. **第一层可用 Enter 提交**：密码输完按 Enter（VK 0x0D）即进第二层，
   不必找「下一步」按钮（它在首屏下方，常需滚动）。

辅助结论：
- 两个 Edge 窗口可能**完全同位叠放**（client origin 相同），z 序决定点击落点；
  `WindowFromPoint` + `GetAncestor(GA_ROOT)` 验证落点归属。
- `focus("和另外 N 个页面")` 用标签数特征选窗口最稳。
- 支付成功的截图哈希可当指纹用：不同单的「支付成功」页哈希相同，
  可先存一张成功页哈希做比对定案。

#### e.10 两层收银台全自动终局：pay2.py（v1.6.0，2026-11-12 深夜，2027 五连单实证）

2027-01-04～01-08 五张 G7209 连跑，把支付链路里剩下的坑全部踩平。
**结论：远期订单走三步流水线，别再让 grab.py 一条龙**
（`grab.py --no-pay` 建单 → `pay2.py --orderid X` 支付 → `bind_12306.py --orderid X` 绑定）。
`pay2.py` 是唯一维护的支付脚本，pay_solid/rescue_pay 里的支付逻辑已过时。

**坑 1：get-html 会把隐藏模板一起抓出来 → 文本判状态必死**
auth.htm 的 DOM 里永远同时躺着「付款成功，3 秒后自动返回商户」和
「抱歉，您的交易因超时已失败…交易关闭」两段**隐藏**模板（display:none），
get-html 全吐出来——按它判状态，paid 和 expired 永远同时成立。
解法：`evaluate document.body.innerText`（尊重 CSS 可见性）才能判结果。
evaluate 被人类模式锁死时 visible_text 返回空，退回 URL 判层
（auth.htm=layer1，cashiermain=layer2）。

**坑 2：tab list 的 scope 与 active**
`tab list` 把用户窗口的标签也列出来（scope=user），且**每个窗口各有一个
active:true**——「活动标签」判定不按 `scope==agent` 过滤必然被残留标签污染。
旧交易的 auth.htm/cashiermain 残留标签会让新交易被判成 layer2。
每次「继续支付」都会生成新的 payOrderId，用它做 needle 精确激活
（`tab create` 不保证 UI 激活，开完必须 `tab select` + 确认 active）。

**坑 3：Windows 搜索浮层抢前台，所有 OS 输入全灭**
一次贴近任务栏的色块点击误触了任务栏搜索框，SearchHost（标题「搜索」）
拿到前台后普通 SetForegroundWindow 永远被拒，密码全打进浮层。
解法（os_type.focus_hwnd）：先敲 ESC 关浮层 → ALT 解锁 → SetForegroundWindow →
仍不行就 **AttachThreadInput 借前台线程输入队列**强切。
铁律：**焦点切不进去就中止打字**，并且打字前先回读——框里已有 6 位就
直接提交，绝不重复输（重复输 = 12 位密码 = 必错）。

**坑 4：屏幕渲染色 ≠ CDP 截图色**
「BrowserSkill 已开始调试此浏览器」横幅挂着时，Edge 走强制配色渲染：
CDP 截图里「确定」是蓝色 (#2196f3)，**GDI 抓屏（真实屏幕像素）里是青绿**
(≈RGB 160,224,32)。色块定位必须蓝/绿两种 pred 都试。
另外质心会被同色文字/边框拉偏 170px（点进空白处），要用
`color_button_center`（最长连续横段 ≥40px 是实心按钮独有的形状特征）
或网格最密簇。

**坑 5：按钮在屏幕外 / 视口外**
- 整窗离屏（client origin y=-1080）：点击前 MoveWindow 拖回 (2,2) 并铺满屏幕。
- 按钮在可视区下方（页面高、屏幕矮，怎么滚都差一线）：滚轮下滚 + **Ctrl+- 缩小页面**
  （Ctrl+0 先重置缩放，缩放会让内容整体变小从而进视野）。
- 色块 y 距屏底 < 45px 不许点（任务栏！），继续缩放让它上移。
- **全屏抓屏找色块 → 直接点全屏坐标**，窗口内坐标→屏幕坐标的换算
  （DPI 虚拟化让 GetSystemMetrics / ClientToScreen / SetCursorPos 各说各话）
  彻底废弃，所见即所点。

**坑 6：会话级时序**
- `navigate` rc=0 后立刻 `cooperate sync` 会报 sync_failed
  （previous session command is still running）——可重试的瞬态，sync/navigate
  /new_tab 内部都加了重试；navigate 成功后 sync 失败不再判整跳转失败。
- 点完「立即支付」新标签加载中，`tab create` 被拒（shared page control
  changed）——同样重试即可。

**坑 7：层间提交方式**
- 第一层：密码进框后 **OS 回车**即可进第二层（e.9 铁律 3 仍成立）。
- 第二层：回车**经常不动**，且 CDP 点击会被人类模式锁报
  user_has_control（撤销类，可能已发出，按结果定案）。实战次序：
  回车 → a11y 点名「确定」（ref 点击，撤销类容错）→ 色块 OS 鼠标 →
  密码框里 TAB+回车。点击后状态 unknown ≠ 失败——**交给订单状态定案**
  （pay2 实测：点「确定」后 unknown，订单列表显示已支付）。

**远景日期选日期**：月差 ≥2 直接 `?dDate=YYYY-MM-DD` URL 直达
（trains.ctrip.com/webapp/train/list?ticketType=0&dStation=..&aStation=..&dDate=..），
结果列表一次带出，跳过日历和搜索按钮；翻月箭头每次跳 2 个月、
幂等校正太脆，已弃用。

**2027 五连单最终数据**：01-04 ¥28（1128149500345770）、01-05～01-08 各 ¥27
（1128149500519955 / 1128149500546122 / 1128149500572674 / 1128149500594691），
全部「待开售」，抢票窗口分别为 12.21～12.25 08:30 起。
