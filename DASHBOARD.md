# 📊 AI 签到台 · Web 控制台

> WorkBuddy × 豆包 多平台签到管理台：双平台总览、账号详情、积分趋势、套餐明细、签到活动、成长任务、豆包多账号签到与日历统计、排程与日志一屏掌握。
>
> 前端使用 **Vue 3 + Element Plus + Chart.js**（全部本地依赖，不依赖外网 CDN），后端为 Python 标准库 HTTP 服务，另附轻量调度器 `scheduler.py`。

![看板总览](assets/dashboard.png)

![账号详情](assets/dashboard-account.png)

![操作中心](assets/dashboard-operations.png)

> 截图为演示数据（示例号码），实际界面会展示你接入的真实账号。

## ✨ 功能

- **侧边栏多视图（v3.1.0 对称分组）**：总览 / WorkBuddy 组（签到操作中心 + 各账号详情）/ 豆包组（签到操作中心 + 各账号详情）/ 系统组（记录与日志四 Tab：签到流水、续期流水、任务运行、排程与日志；设置）
- **豆包签到模块（v3.1.0）**：内置 `doubao_core.py` 自包含核心（状态位于 `state/doubao/`）；支持扫码（可选本机无头浏览器官方扫码桥）/手机号/Cookie 添加，UID 去重、重命名、启用/停用开关、单号重新登录；详情页展示当前可用赠送额度、赠送批次到期明细（未用完优先、可展开已用完）、签到明细、阶段奖励、30 天日历与 Cookie 滑动续期状态；已签手动签到只读核实不重复领取；排程独立严格触发（`POST /api/doubao/schedule`，约 10 秒生效）
- **账号昵称**：账号优先显示 WorkBuddy 登录令牌里的昵称（`nickname` 声明），手机号作为副标识保留（历史记录也会自动补齐昵称）
- **总览**：账号总数、剩余积分合计、今日签到进度、最高签到连签；账号概览表（等级、积分、今日签到、连签、累计签到、能量、状态）；总积分趋势；下次排程；最近运行
- **账号详情**：KPI、积分趋势（全部 / 7 天 / 3 天 / 24 小时）、积分套餐进度与到期提醒、签到活动明细、成长任务环形进度与未完成任务、该账号运行记录；显示 Token 到期时间与凭据状态，提供「重新扫码登录」「删除账号」
- **豆包会话心跳保活**：调官方 CLI 同源 passport 接口 `POST accounts.doubao.com/passport/doubao/security_token_beat/` 续服务端会话活跃期（不改 Cookie 字符串、不领积分）；默认间隔 **144 小时（6 天，设置页可选 1/2/3/6 天，后端支持 2–168h）**；调度每 4 小时在 `:23` 做一次本地到期检查（0 外网），按每号上次成功时间判断是否真发；护栏含单号 10 分钟最小间隔硬闸（含手动与重启）、跨进程非阻塞互斥、失败当轮不重试、限流停本轮并全局冷却 24h、失效/停用/缺 sessionid 号本地跳过（纯本地保护，不做外部推送）、禁 HTTP 30x 跳转防 Cookie 转发、每号完成即 checkpoint 原子落盘、单轮时间预算（手动 90s/自动 900s，超预算顺延下轮不误报失败）、续期流水支持「部分成功」标签；设置接口 `POST /api/token-renewal/settings`（`db_beat_enabled` / `db_beat_interval_hours`），手动触发 `POST /api/token-renewal/run` 传 `{"platform":"doubao","force":true}`，CLI `token_renewal.py --run-beat` / `--run-beat-now`
- **操作中心**：手动签到、伙伴旅行领积分、刷新 Token 续期、**一键日常**（签到+旅行+全部玩法）、**一键领奖**（连登兑换+礼包补偿+徽章）、**全流程立即执行**、抽奖、盲盒、连签兑换、补签卡、礼包补偿、徽章；可选单个账号或全部账号，实时显示执行状态、输出与失败原因
- **Buddy 自动巡检**：每小时 :05 / :25 / :45 自动领取到达的旅行礼物积分、开盲盒、重新派出旅行（无需等到整点全流程）
- **运行记录**：记录按账号展开，支持按账号 / 模式（含手动任务）/ 状态筛选、分页与 **导出 CSV**
- **排程与日志**：调度器状态、下次任务倒计时、在线日志查看（文件 / 行数切换、**关键字搜索**、**只看异常**、自动换行、刷新、**一键复制**）
- **设置**：自动刷新间隔（30 秒 / 60 秒 / 2 分钟 / 手动）、浅色 / 深色主题、关于与安全提示
- **微信扫码添加账号**：与 WorkBuddy 客户端一致的官方登录链路，扫码即加，无需手填 Token
- **移动端适配**：窄屏自动折叠侧边栏；静态资源 gzip 压缩 + 浏览器缓存，减少手机流量

## 🧱 目录结构

| 文件 | 说明 |
| --- | --- |
| `dashboard_server.py` | 看板 HTTP 服务（页面、API、静态资源、gzip、微信扫码登录代理） |
| `dashboard.html` | 单文件前端应用（Vue 3 + Element Plus + Chart.js 组件化界面） |
| `assets/vendor/` | 前端依赖本地副本：Vue 3、Element Plus（JS/CSS/中文语言包/暗色变量）、Chart.js |
| `assets/dashboard*.png` | 文档截图（演示数据） |
| `scheduler.py` | 轻量统一调度器（替代 Termux 上不可用的 crond），带任务超时看门狗，支持豆包动态时间点 |
| `doubao_bridge.py` | 豆包看板接口桥（登录、账号 CRUD/启停/改名、排程读写、统计聚合、调用豆包子进程） |
| `doubao_core.py` | 内置豆包签到核心（只读 detail、每日最多一次领取、账本、上游滑动续期 Cookie 捕获） |
| `tests/test_dashboard_server.py` | 看板后端单元测试 |
| `tests/test_scheduler.py` | 调度器单元测试 |

## 🚀 快速开始

### 1. 前置条件

- Python 3.9+（Termux / Linux / Windows 均可运行）
- 已完成主脚本 `workbuddy_daily.py` 的配置（`state/wb_refresh_tokens.json` 或环境变量 `WORKBUDDY_REFRESH_TOKEN`）
- 安装依赖：`pip install -r requirements.txt`

### 2. 启动看板

```bash
cd ai-checkin
WORKBUDDY_STATE_DIR=$PWD/state python3 dashboard_server.py
```

默认监听 `0.0.0.0:8091`，浏览器打开 `http://<服务器IP>:8091/` 即可看到看板。

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WBDASH_HOST` | `0.0.0.0` | 监听地址 |
| `WBDASH_PORT` | `8091` | 监听端口 |
| `WORKBUDDY_STATE_DIR` | `./state` | 状态目录（与主脚本共用） |

> 建议在 `.env` 里加 `WORKBUDDY_SKIP_CAMPAIGN_APP=1`：跳过活动任务「解锁 App 强大能力」。该任务会真跑一轮 App 云端对话（prompt 固定「你只需要回复"Hi"」），判据长期不落库，且会在手机端「云电脑」任务列表留下问候会话（`Respond with Hi` 等）；开启后不再产生对话，也不领该项活动积分。

### 3. 启动调度器

```bash
WORKBUDDY_STATE_DIR=$PWD/state python3 scheduler.py
```

- 全流程签到：`07:00` / `12:00` / `23:30`
- 补签检查：`07:10–12:50` 每 10 分钟（避开整点全流程）
- Buddy 轻量巡检：每小时 `:05` / `:25` / `:45`（`--buddy-tick`），领取已到达的旅行礼物积分、空闲且能量 ≥ 10 时开盲盒、空闲且今日次数未用尽时重新派出旅行；无变化时只写一行汇总，有动作才记入运行记录
- 看门狗：全流程超时 45 分钟（3 账号全流程实测约 25–30 分钟）、补签超时 5 分钟、Buddy 巡检超时 3 分钟，超时会强制结束进程组，避免任务卡死阻塞后续调度
- 并发宽限：到点任务若因手动查询/操作占用而暂时无法启动，会在 5 分钟宽限期内继续重试，不会被一次并发直接撞掉
- 日志：`logs/cron.log`（任务输出）、`logs/scheduler.log`（调度记录）
- `python3 scheduler.py --print-plan` 可打印后续排程

### 4. 守护进程（runit 示例）

```sh
# $PREFIX/var/service/wbdash/run
#!/data/data/com.termux/files/usr/bin/sh
export PATH=$PREFIX/bin:$PATH
export WORKBUDDY_STATE_DIR=$HOME/apps/WorkBuddy-Daily/state
cd $HOME/apps/WorkBuddy-Daily || exit 1
exec python3 dashboard_server.py >> logs/dashboard.log 2>&1
```

```sh
# $PREFIX/var/service/wbdaily/run
#!/data/data/com.termux/files/usr/bin/sh
export PATH=$PREFIX/bin:$PATH
export WORKBUDDY_STATE_DIR=$HOME/apps/WorkBuddy-Daily/state
cd $HOME/apps/WorkBuddy-Daily || exit 1
exec python3 scheduler.py >> logs/scheduler.out.log 2>&1
```

非 Termux 环境可用 systemd / supervisor / nohup 等价守护。

## 🔐 微信扫码添加账号（官方链路）

看板的「添加账号」复用 WorkBuddy 客户端的外部浏览器登录流程，**不调用任何非官方接口**：

1. `POST https://www.workbuddy.cn/v2/plugin/auth/state?platform=workbuddy` → 返回 `state` 与 `authUrl`
2. 浏览器打开 `authUrl`（`https://www.workbuddy.cn/login?platform=workbuddy&state=...`），页面默认即「微信扫码登录」
3. 后台轮询 `GET https://www.workbuddy.cn/v2/plugin/auth/token?state=...`：`code=11217` 表示等待中，`code=0` 返回 `accessToken / refreshToken`
4. 校验 JWT（`typ` 与签发域）通过后写入 `state/wb_refresh_tokens.json`，同步重建 `WORKBUDDY_ACCESS_TOKEN.txt`，并后台触发一次 `./run.sh --query` 把新账号数据带入看板

> 全程不接触账号密码或短信验证码；Token 仅存放在服务器本地 `state/`（权限 0600）。
> 直接访问 `http://<IP>:8091/#add` 可打开添加账号弹窗。
> 关闭弹窗或刷新页面不会中断扫码等待：页面用 `sessionStorage` 恢复进行中的登录会话。
> 轮询遇到上游网络抖动/超时会自动继续重试（连续 5 次失败才结束登录会话），不会因为一次 502 就中断扫码。

## 🔧 账号操作与异常处理

看板「操作中心」通过 `./run.sh --tasks <任务代号> [--only N]` 调用主脚本已有能力（与定时任务同一套逻辑），每次执行结果与输出会回传页面：

| 操作 | 任务代号 | 说明 |
| --- | --- | --- |
| 手动签到 | `checkin` | 立即签到；瞬时失败（500/10001/网络）自动进入补签队列，由调度器在 07:10–12:50 每 10 分钟重试 |
| 伙伴旅行领积分 | `travel` | 派猫猫旅行并按官方回执领取旅行积分 |
| 一键日常 | `daily` | 依次执行签到、旅行、抽奖、盲盒、连登兑换、补签卡、礼包补偿、徽章（约 3 分钟） |
| 一键领奖 | `claims` | 只执行领奖类：连登兑换、礼包补偿、徽章（约 1 分钟） |
| 全流程（立即执行） | `full` | 与定时全流程一致：签到 + 成长任务 + 全部玩法与领奖；全部账号约 25–30 分钟，页面会二次确认 |
| 抽奖 / 盲盒 / 连签兑换 / 补签卡 / 礼包补偿 / 徽章 | 同名代号 | 对应互动玩法，可单独执行 |
| 刷新 Token 续期 | `--refresh` | 所有账号强制续期 Token（访问令牌过期时可立即恢复） |

说明：单个任务操作会同时执行「领取奖励 / 任务受理」等幂等步骤；旅行、盲盒、抽奖会消耗能量。执行期间调度器不会同时触发其它任务；看板服务重启后若原任务状态丢失，页面会提示重新查看日志。

**手动操作超时看门狗**：手动触发的操作自带时间上限（全流程 / 一键日常 45 分钟，`query` / `refresh` 5 分钟，其他单项操作 10 分钟）；超过上限会强制结束该进程组、标记失败并释放占用，不会永久卡在「已有操作正在执行（409）」。
**防错位保护**：手动指定账号操作与删除账号都会附带当前行 `name` 参数，后端执行前核对令牌池对应位置的账号是否一致；若页面未刷新导致序号错位，返回 `409` 拒绝执行，避免误操作或误删相邻账号。

**签到失败怎么办**：页面会显示失败原因与建议——瞬时失败已自动进入补签队列（可稍后再点手动签到）；账号受限需到官方客户端确认；企业版账号无个人签到体系。

**账号过期怎么办**：
- 账号详情页显示 Token 到期时间与状态（访问令牌过期可续期 / 刷新令牌过期需重新登录）
- 访问令牌过期：下次运行会自动续期，也可到操作中心点「刷新 Token 续期」
- 刷新令牌过期或凭据失效：点账号页「重新扫码登录」用微信扫码更新凭据（同一账号会覆盖更新，历史保留）

**删除账号**：账号详情页「删除账号」→ 二次确认；会移除本地令牌池、AT 文件与 `.env` 中的对应条目（历史记录保留）。删前会把历史里的脱敏账号固化为完整账号，避免序号偏移串号。

## 🧩 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 看板页面（gzip，`/index.html`、`/dashboard.html` 同样可访问） |
| GET | `/assets/*` | 前端静态资源（本地依赖、图片，gzip + 长缓存） |
| GET | `/api/overview` | 最新摘要、历史、排程、调度器状态、默认日志尾（gzip） |
| GET | `/api/logs?file=cron.log&lines=200` | 指定日志尾部（仅 `logs/` 下 `.log`，最多 2000 行） |
| GET | `/healthz` | 健康检查 |
| POST | `/api/query` | 立即后台执行一次只读查询（有任务在跑时返回 409） |
| POST | `/api/actions` | 执行账号操作 `{ "action": "checkin", "idx": 1, "name": "..." }`（`idx` 省略或 `null` 表示全部账号；`name` 可选用于防序号错位校验） |
| GET | `/api/action-status` | 当前或最近一次操作的执行状态、退出码与输出 |
| DELETE | `/api/accounts/<idx>` | 删除本地账号凭据（同步清理令牌池、AT 文件与 .env；支持 `?name=` 防错位误删） |
| POST | `/api/login/wechat/start` | 创建官方扫码登录会话 |
| POST | `/api/login/wechat/poll` | 轮询登录结果 `{ "state": "..." }` |

## 🗂 数据与隐私

- 看板优先展示账号昵称（来自登录令牌的 `nickname` 声明），同时保留完整手机号作为副标识（手机号不做打码）；历史记录按账号序号回填完整账号与昵称
- `state/dashboard_history.jsonl`：每次运行写入的摘要（无 Token），看板直接读取
- `state/wb_refresh_tokens.json` / `state/WORKBUDDY_ACCESS_TOKEN.txt`：凭据，权限 0600
- 接口返回与日志展示仍会脱敏令牌：`JWT / Bearer / token=` 替换为 `***`
- `.gitignore` 已忽略 `state/`、`logs/`、`.env*` 与本地备份文件
- 文档截图使用演示数据，不包含真实账号

## 豆包多账号签到（v3.0.0 自包含）

豆包核心已直接内置在项目的 `doubao_core.py` 中（不依赖任何外部独立豆包目录或旧 `:8092` 服务），账号配置、每日账本与赠送额度缓存统一保存在项目 `state/doubao/`（0600，已 gitignore）：

- **添加豆包账号**：点击「添加豆包账号」打开弹窗（默认「扫码登录」，可切「手机号登录」/「Cookie 导入」）：
  - **扫码登录**：支持通过本机可选的「无头浏览器扫码桥」生成豆包官网登录框原版二维码（用手机**豆包 App 或飞书 App 内「扫一扫」**，不要用抖音 App、微信或相机扫）；手机确认后由官网页面完成登录，Cookie 经鉴权通道回传服务端，只读校验后入库，不下发前端、不写日志。未配置扫码桥时走直接 passport 二维码会话。
  - **手机号登录**：11 位手机号 → 获取验证码 → 输入验证码登录。发码与验码统一在常驻预热浏览器（`doubao_sms_worker.mjs`）同源页面内执行，共享 CookieJar/设备指纹/`bdms` 签名（同时带 `a_bogus`+`msToken`）；服务端强制同号 60 秒限发与在途并发锁、单命令最多放行 1 个上游请求，绝不自动重试发码；遇滑块/二次安全验证提示改用扫码或稍后重试。
  - **Cookie 导入**：弹窗提供一键复制的提取代码指引（在已登录豆包官网的浏览器控制台执行复制 `document.cookie`），填备注名粘贴后只读校验入库。
- **去重与命名**：按 `uid`（或手机号哈希 `account_key`）去重；同账号重登原地更新 Cookie 并保留备注名与设备 `seed`；明文手机号不写入配置文件。
- **赠送额度与签到明细**：详情页实时查询官方额度面板，展示当前可用赠送额度（区别于含已消耗的累计获得）、套餐名、赠送批次明细（默认未用完优先按到期升序，可勾选显示已用完）、签到流水与阶段奖励进度。
- **签到与定时分工**：定时签到由 `wbdaily`（`scheduler.py`）在独立轨道触发（默认 `08:00` 单时点，页面修改约 10 秒生效，空列表暂停），执行 `doubao_bridge.py --run-scheduled`（不碰 WorkBuddy Token）。签到优先走常驻预热 Worker `doubao_sign_worker.mjs`（每账号独立 Chrome 进程+直连页面 WS，预热复用 `msToken`/`bdms`；会话间不空睡、仅按真实写间隔），Worker 未连接时回退 `doubao_browser_sign.mjs` 冷启动；写后 `detail` 复查已签才算 `claimed`。按用户 2026-12-31 指令已取消当天硬熔断，`710010702`/写失败只记状态、下轮可继续重试（终态仅 `claimed`/`already`/`no_task`/`auth_expired`）；保留出口双签名硬闸、错 UID 拒绝、单次最多放行 1 写与超时撤销对账。历史记录中旧版只读熔断拦截显示「未发请求·仅核实」且不进入「只看签到」。「刷新积分与状态」多账号并行只读查询，绝不领取。
- **相关接口与设置**：`POST /api/doubao/schedule`（保存时间点）、`POST /api/doubao/account-detail`（详情聚合，`refresh` 实时只读拉面板）、`POST /api/doubao/events`（签到事件流）、`GET /api/token-renewal`（续期状态）；`DOUBAO_SMS_TYPE`（默认 `24`）可覆盖短信 `type`。
- 注意：豆包会话 Cookie 无长期 refresh token，过期失效后页面会红标提醒重新登录；所有 `/api/doubao/*` 接口均走统一 CSRF 写保护与可选 `WBDASH_TOKEN` 鉴权，Cookie/token 在日志与接口中一律脱敏或不下发。

## ⚠️ 安全提示

- **跨站写保护（默认开启）**：所有 `POST` / `DELETE` 写接口会校验 `Origin` / `Referer` / `Sec-Fetch-Site`，拦截浏览器跨站请求（CSRF）；同源看板页面和本机/局域网 `curl` 脚本正常使用不受影响
- **可选访问令牌鉴权 `WBDASH_TOKEN`（默认未启用）**：在 `.env` 中设置 `WBDASH_TOKEN=<随机长字符串>` 并重启 `wbdash` 后，所有 `/api/*` 接口（除 `/healthz`）都要求携带 `X-WBDash-Token` 请求头；在浏览器看板「设置 → 访问令牌」填入相同值保存即可（保存在当前浏览器 `localStorage`）。设置后「添加账号」等写接口也必须带有效令牌
- 看板默认监听 `0.0.0.0:8091`，设计用途仍是**本机局域网访问**（手机、电脑同一 Wi-Fi）；**不要把 8091 端口直接暴露到公网**，远程访问请用反向代理加 HTTPS 与访问控制（VPN / Tailscale 等）
- 不希望被局域网其他设备访问时，可设置 `WBDASH_HOST=127.0.0.1` 再通过 SSH 端口转发访问

## 🧪 测试

```bash
python3 -m unittest tests.test_dashboard_server tests.test_scheduler -v
```

覆盖：脱敏、日志尾部读取、令牌池写入、历史账号回填与防串号、Token 到期状态、操作执行（手动签到/旅行/查询/忙碌 409/失败 500）、删除账号（令牌池 + AT 文件 + .env + 历史固化）、微信扫码会话、调度时刻与看门狗配置。
