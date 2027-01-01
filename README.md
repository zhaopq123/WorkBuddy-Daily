<div align="center">

# 🌱 AI 签到台 · ai-checkin

**WorkBuddy × 豆包 多平台自动签到与可视化管理控制台**

WorkBuddy 签到 / 积分 / 成长任务 · 豆包天天领额度与批次明细 · 双平台对称总览 · 多账号独立排程 · Token 自动续期 · 记录与日志四合一

[![GitHub](https://img.shields.io/badge/GitHub-zhaopq123%2Fai--checkin-181717?style=for-the-badge&logo=github&logoColor=white)](https://github.com/zhaopq123/ai-checkin)
[![Gitee](https://img.shields.io/badge/Gitee-zhaopq%2Fai--checkin-c71d23?style=for-the-badge&logo=gitee&logoColor=white)](https://gitee.com/zhaopq/ai-checkin)
[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Vue](https://img.shields.io/badge/Vue-3-42b883?style=for-the-badge&logo=vue.js&logoColor=white)](https://vuejs.org/)
[![Version](https://img.shields.io/badge/Version-3.3.0-0f766e?style=for-the-badge)](https://github.com/zhaopq123/ai-checkin)
[![License](https://img.shields.io/badge/License-MIT-2ea44f?style=for-the-badge)](LICENSE)

[✨ 功能特色](#-功能特色) · [🖼️ 界面预览](#️-界面预览) · [🚀 快速开始](#-快速开始) · [📁 项目结构](#-项目结构) · [🧪 测试](#-测试) · [📄 来源与许可](#-来源与许可说明)

</div>

---

## 📌 项目简介

**AI 签到台（ai-checkin）** 是一个自托管的多平台自动签到与额度管理控制台，统一管理 **WorkBuddy** 与 **豆包「天天领额度」** 的多账号签到、积分/额度查询、到期提醒和登录态维护。

- **内置自包含核心**：WorkBuddy 主模块（`workbuddy_daily.py`）与豆包核心模块（`doubao_core.py`）均内置在同一项目中，无需额外部署独立豆包子系统或 crond。
- **后端**：Python 标准库 HTTP 服务（`dashboard_server.py`）+ 轻量长驻调度器（`scheduler.py`），原子写与文件锁保护并发状态。
- **前端**：Vue 3 + Element Plus + Chart.js 单文件应用，**所有依赖本地化**，零外部 CDN、零构建步骤，手机与桌面自适应。

---

## ✨ 功能特色（v3.3.0）

### 1. 双平台对称看板与总览
- **侧边栏镜像分组**：WorkBuddy 组（签到操作中心 + 各账号）与豆包组（签到操作中心 + 各账号）结构对称，一眼直达。
- **总览一屏掌握**：WorkBuddy / 豆包双平台状态卡、今日已签汇总、自动签到倒计时；两平台合并为**一张账号状态表**（积分 / 可用赠送额度、连签、今日状态、到期提示）；积分到期预警合并为单条提醒，不再刷屏。
- **深浅色主题**：支持浅色 / 深色主题（未手动选择时跟随系统偏好），窄屏自动折叠侧边栏。

### 2. WorkBuddy 签到、玩法与自动续期
- **签到操作中心**：手动签到、伙伴旅行、抽奖、盲盒、连签兑换、补签卡、礼包补偿、徽章，以及一键日常 / 一键领奖 / 全流程执行；支持选全部账号或指定账号，顶部固定执行回执实时显示结果、耗时与完成时间。
- **账号详情**：积分与连签 KPI、积分趋势、套餐批次与到期明细、签到活动、成长任务进度、Token 到期状态与历史运行记录。
- **Token 自动续期（`token_renewal.py`）**：Refresh Token 剩余有效期 ≤ 阈值（默认 7 天，可在「设置」页修改）自动续期，并支持定期轮换保底；每日 08:55 自动检查，也可手动「立即检查续期」，续期流水完整可查。
- **豆包会话心跳保活**：基于官方 CLI 同源 `security_token_beat` 接口续服务端会话活跃期（Cookie 文本不变）；默认每 6 天（144h）一次、设置页可切 1/2/3/6 天；内置 10 分钟最小间隔、失败不重试、限流冷却 24h、死号/缺 sessionid 本地跳过、禁 30x 跳转防 Cookie 转发、每号即时落盘 checkpoint、单轮时间预算与部分成功标记等纯本地护栏（不做外部推送，状态看板查看）。

### 3. 豆包「天天领额度」签到与赠送额度明细（内置 `doubao_core.py`）
- **多方式登录添加**（弹窗三标签）：
  - **扫码登录**：支持接入本机可选的**官方无头浏览器扫码桥**，直接用豆包官网登录框生成原版二维码、由官网页面完成登录（手机请用**豆包 App 或飞书 App 内扫一扫**）；未启用扫码桥时可走直接 passport 二维码接口。Cookie 仅在服务端入库，不回显前端。
  - **手机号验证码登录**：官方 `mix_mode` 编码，60 秒限发一次、并发在途锁，绝不自动重试发码；遇滑块/二次验证给出明确引导。
  - **Cookie 导入**：提供一键复制提取代码指引，粘贴后只读校验入库。
- **去重与重登**：按账号 `uid` / `account_key` 去重，同账号重复登录原地更新 Cookie 并保留备注名与设备 `seed`；明文手机号不写入配置文件。
- **可用额度与批次到期明细**（详情页）：
  - 区分**当前可用赠送额度**与**累计获得（含已消耗，用于阶段里程碑）**，套餐名（如「免费体验」）实时拉取官方面板。
  - 「赠送额度明细与过期时间」表展示来源 / 总额 / 已用 / 剩余 / 到期时间 / 状态：默认**未用完优先、按到期日先后排序**，可一键勾选「显示已用完」展开全部批次。
  - 附签到明细流水、阶段奖励进度、登录态与自动续期状态、近 30 天签到日历。
- **多账号排程与预热浏览器链路**：定时时间点可在页面直接增删（保存约 10 秒生效，支持空列表暂停），默认 **`08:00` 单时点**（与 WB 补签相互独立严格触发）。签到写请求走 **vivo 常驻预热真浏览器链路**：优先复用 `doubao_sign_worker.mjs` 中该账号独立的 Chrome 进程与页面会话（预热已完成 UID/`msToken`/`bdms` 就绪），页内只读 `detail` 确认未签后单次发 `landing/checkin`，由官方 `bdms` 自动签 `a_bogus`，写后只读 `detail` 复核已签才算 `claimed`；Worker 未连接时回退单次冷启动脚本 `doubao_browser_sign.mjs`。
- **风控与写安全策略（2026-12-31 按用户指令取消当天硬熔断）**：`710010702`（`risk_fused`）、写失败、结果未知只记状态、不锁当天，下一个排程时点或手动点击可继续尝试；终态仅保留 `claimed`/`already`/`no_task`/`auth_expired`。仍保留硬安全闸：Fetch 出口强制 `a_bogus`+`msToken` 双齐才放行（缺任一本地 `failRequest` 掐死、0 字节外发）、单次运行最多放行 1 个签到写、错 UID 拒绝、客户端超时先 `/cancel` 撤销放行闸并按 `dispatched_total` 对账确认未发（绝不盲发双写）。Worker 只监听 `127.0.0.1` 且强制 Bearer 鉴权，Cookie 不落盘；上限同时 2 个 Chrome，单 Chrome 闲置 5 分钟回收、Worker 闲置 10 分钟退出。
- **手动签到安全核实**：对今日已签账号点「立即签到」只做实时只读核实并回报明确回执（如「已核实今日已签，奖励已入账」），**绝不重复领取**。
- **会话心跳与失效提醒**：默认每 6 天通过官方 passport `security_token_beat` 心跳保活服务端会话（上游业务接口实测通常不重发 `sessionid`/`sid_guard`，滑动 Cookie 捕获仅作辅助）；识别登录失效自动标红提醒。

### 4. 记录与日志（四合一）
侧边栏「记录与日志」一个入口四个 Tab：**签到流水**（两平台合并，可按平台/账号筛选）、**续期流水**（Token/Cookie 自动与手动续期记录）、**任务运行**（调度任务历史）、**排程与日志**（调度器状态、下次运行倒计时、在线日志查看）。

### 5. 统一轻量调度器（`scheduler.py`）
- **WorkBuddy 全流程**：`07:00 / 12:00 / 23:30`
- **补签轮询**：`07:10–12:50` 每 10 分钟（与全流程重合时点自动跳过）
- **Buddy 轻量巡检**：每小时 `:05 / :25 / :45`
- **Token 续期检查**：每日 `08:55`（阈值触发）
- **豆包自动签到**：默认 `08:00` 单时点（独立轨道，页面可改；真浏览器签名链路在 vivo proot Ubuntu 运行常驻 `doubao_sign_worker.mjs`，单次冷启动回退为 `doubao_browser_sign.mjs`；`unittest` 环境硬禁真浏览器）
- 带任务超时看门狗、跨分钟补算（手机休眠/卡顿漏点后最多回看 10 分钟补算）与跨进程互斥锁；不依赖系统 crond。

---

## 🖼️ 界面预览

### 总览（双平台合并视图）

![看板总览](assets/dashboard.png)

### 豆包账号详情（可用额度与赠送批次到期明细）

![豆包账号详情](assets/dashboard-account.png)

### 签到操作中心

![签到操作中心](assets/dashboard-operations.png)

> 界面截图均为**演示数据（示例号码）**，不包含任何真实账号信息；实际使用会展示你接入的账号数据。

---

## 🚀 快速开始

### 1. 环境依赖

```bash
pip install -r requirements.txt
```

Python 3.9+，支持 Linux / Windows / 手机 Termux（可用 runit、systemd、supervisor 等守护进程）。

### 2. 配置 WorkBuddy 账号

- **方式 A（推荐）**：启动看板后点「添加 WB 账号」，使用微信扫码登录。
- **方式 B**：在 `.env` 或环境变量中配置多账号刷新令牌（格式：`手机号:AT:RT`，每行一条）：

```bash
WORKBUDDY_REFRESH_TOKEN='手机号1:AT:RT
手机号2:AT:RT'
```

豆包账号可直接在启动后的「添加豆包账号」弹窗中通过扫码、短信或 Cookie 导入添加，无需写入 `.env`。

### 3. 启动看板与调度器

```bash
# 启动看板服务（默认 http://0.0.0.0:8091）
WORKBUDDY_STATE_DIR=$PWD/state python3 dashboard_server.py

# 另开进程启动统一调度器（或使用 ./run.sh）
WORKBUDDY_STATE_DIR=$PWD/state python3 scheduler.py
```

> 浏览器打开 `http://<服务器IP>:8091/` 即可使用。**改后端 Python 代码后请同时重启看板服务与调度器**（调度器为长驻进程，不会自动热加载代码）。

### 4. 常用 CLI 命令

```bash
python workbuddy_daily.py                  # WorkBuddy 全流程：续期 → 查询 → 任务 → 领奖
python workbuddy_daily.py --query          # 仅查询积分 / 用量 / 成长
python workbuddy_daily.py --refresh        # 仅刷新所有账号 Token
python workbuddy_daily.py --only 2         # 只跑第 2 个账号（严格校验序号范围）
python scheduler.py --print-plan           # 打印后续排程
python token_renewal.py --run-check        # 执行一次 Token 自动续期检查
python token_renewal.py --run-beat         # 按设定间隔（默认 6 天）执行一轮豆包会话心跳保活
python token_renewal.py --run-beat-now     # 立即执行一次豆包心跳（仍受单号 10 分钟最小间隔约束）
```

### 配置项

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WORKBUDDY_REFRESH_TOKEN` | — | WorkBuddy 多账号刷新令牌（每行 `手机号:AT:RT`）；也可用看板扫码添加 |
| `WORKBUDDY_TASKS` / `WORKBUDDY_SKIP_TASKS` | — | 子任务白名单 / 黑名单（逗号分隔） |
| `WBDASH_HOST` / `WBDASH_PORT` | `0.0.0.0` / `8091` | 看板监听地址与端口 |
| `WBDASH_TOKEN` | 空（不启用） | 可选看板访问令牌；设置后 `/api/*` 需带 `X-WBDash-Token` |
| `WORKBUDDY_STATE_DIR` | `./state` | 运行状态目录（令牌池、豆包配置账本、日志均存于此，已 gitignore） |
| `WORKBUDDY_NOTIFY` | `always` | 推送策略：`always` / `fail` / `0`（支持 PushPlus / Bark / WxPusher / Server酱 / 企微 / 钉钉等） |

---

## 📁 项目结构

| 路径 | 说明 |
| --- | --- |
| `workbuddy_daily.py` | WorkBuddy 主脚本：续期、查询、签到、成长任务、互动玩法、自动领奖、推送 |
| `doubao_core.py` | 内置豆包核心模块：官方接口查询、签到与账本、额度面板解析、事件流记录 |
| `doubao_bridge.py` | 豆包 Web 桥接：登录（扫码/短信/Cookie/扫码桥代理）、账号管理、排程保存、签到执行、详情聚合 |
| `token_renewal.py` | WorkBuddy Refresh Token 自动续期、豆包 `security_token_beat` 会话心跳保活与续期流水管理 |
| `dashboard_server.py` | 看板 HTTP 服务：页面、API、静态资源 gzip、CSRF 与访问令牌保护 |
| `dashboard.html` | 单文件前端应用（Vue 3 + Element Plus + Chart.js，全本地依赖） |
| `scheduler.py` | 轻量统一调度器（带超时看门狗、补算与并发互斥） |
| `run.sh` | 运行入口脚本（加载环境变量、指定状态目录） |
| `assets/vendor/` | 前端依赖本地副本（许可证见 `assets/vendor/README.md`） |
| `tests/` | 单元测试（接口、调度、并发锁、扫码桥代理、隐私安全红线等） |
| `DASHBOARD.md` | 看板部署、接口与异常处理详细说明 |

---

## 🧪 测试

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖了看板鉴权与 CSRF、调度器排程与互斥、并发配置锁、豆包多方式登录与额度解析、扫码桥代理与 Cookie 不泄露、以及仓库敏感信息扫描。

---

## ⚠️ 安全与使用提示

- 看板写接口默认开启**跨站写请求拦截（CSRF）**，支持可选 `WBDASH_TOKEN` 访问令牌鉴权；指定账号的删除/操作带 `name` 二次校验。
- 所有令牌、Cookie、配置文件均保存在本地 `state/` 与 `.env`（已加入 `.gitignore`、权限尽量 0600）；请勿提交凭据文件。
- 看板默认监听 `0.0.0.0:8091`，**建议仅在局域网或本机使用**，不要将端口直接暴露到公网；公网访问请使用 VPN 或带鉴权的反向代理。
- 避免与系统 crontab / 外部 CI 定时任务**重复触发**同一套签到脚本（本项目内置调度器与令牌刷新会轮换 RT，多路并发刷新可能导致令牌失效）。
- 本项目为非官方开源效率工具，与 WorkBuddy / 豆包平台官方无隶属或背书关系。仅供学习交流与自有账号自动化管理，请遵守相关平台服务条款，因使用不当造成的风险由使用者自负。

---

## 📄 来源与许可说明

- 本项目主脚本基于 [L0NE-6/WorkBuddy-Daily](https://github.com/L0NE-6/WorkBuddy-Daily) v67（MIT）修改扩展。
- 多账号可视化看板、操作中心、轻量调度器、内置豆包签到核心与豆包 Web 桥接、Token 自动续期、专项测试与文档由 **zhaopq** 新增 / 重构维护。
- 原始版权声明、MIT 许可证与使用边界完整保留在 [LICENSE](LICENSE) 与 [NOTICE.md](NOTICE.md) 中，使用前请一并阅读。

### 更新记录

| 日期 | 内容 |
| --- | --- |
| 2027-01-01 | **v3.3.0**：豆包可靠性升级——账本 `auth_expired` 自动自愈（HTTP 只读复核为 ready/already/no_task 时纠正误判并继续签到，不再被旧终态锁死）；新增自动补签轮询（用户设定时点后 +30/+90/+180 分钟触发 `doubao_retry`，仅处理未签成且当日未发过写请求的账号，已领/已签/已尝试写/风控均跳过，避免重复写）；`cmd_run --retry-pending` / `doubao_bridge --run-scheduled-retry`；调度器与看板新增「豆包补签检查」排程展示；失败事件记录浏览器/HTTP 具体原因 |
| 2027-01-01 | **v3.2.1**：修复豆包 08:00 定时签到全部误判「登录失效」——浏览器 worker 登录态探测把页面/网络瞬时失败直接当 `auth_expired` 并写入当天终态账本；现区分「上游明确未登录」与「查询异常/超时」（后者返回可重试 `read_failed`），面板复查无响应提前按瞬时失败返回，冷启动等待页面就绪；`post_checkin` 在浏览器未发写却报 `auth_expired` 时用 HTTP 只读详情复核，复核正常则按可重试失败处理（不写终态、不锁全天），写请求真实返回失效才确认；`cmd_run` 回写配置 `last_state` 与最终确认状态一致 |
| 2026-12-31 | **v3.2.0**：第二轮全面排查——豆包面板查询跨 detail/quota/summary 三次请求正确携带并汇总上游轮换 Cookie/过期时间（含 live_check 额度查询后的二次轮换），非 ok 面板响应也不丢 cookie；总览行补齐 `last_state` 修复详情页 Cookie 失效仍显示「有效/正常」；改名同步迁移 `events/*.jsonl` 历史明细；改名/删除/启停增加跨进程执行锁保护；总览/手动刷新/自动刷新同步刷新豆包账号数据（合并表与平台卡不再陈旧）；豆包运行失败或部分成功回执不再误报绿色「已完成」；停用账号详情日历/趋势保留历史且总览只统计启用账号；续期页 Cookie 过期时间坏值容错；`save_account_tokens` 容忍令牌池脏条目；短信 worker 异常返回可读提示；`run.sh` 改为脚本自定位；调度器下次排程展示 8 条覆盖全部 6 类任务 |
| 2026-12-31 | **v3.1.0**：全面 debug 与体验优化——修复豆包未签账号今日奖励面额被误标为「已入账」、详情页滑动续期 Cookie/过期时间未落盘、面板返回登录失效未标红、重命名合并同名账本丢历史、扫码过期自动刷新并发风暴、关闭登录弹窗后短信倒计时卡死、恢复默认排程仍写旧时点、复制 Cookie 提取代码按钮无实现、排程/下次执行把豆包心跳与 Token 续期错标成补签/WB 等问题；会话心跳预算耗尽立即顺延不再空睡间隔；豆包旧 Server 酱推送残留代码清理；调度器下次排程补充每日 08:55 Token 续期检查 |
| 2026-12-30 | **v3.0.0**：双平台对称总览与合并账号表、「记录与日志」四合一 Tab、豆包当前可用赠送额度与批次到期明细 / 阶段奖励 / 明细流水、Token 自动续期与阈值配置、官方无头浏览器扫码桥接入与多种登录体验优化 |
| 2026-12-30 | **v2.0.0**：整体更名为「AI 签到台 · ai-checkin」，豆包核心内置 `doubao_core.py` 自包含，彻底移除对独立 `Doubao-Checkin` 子系统的依赖 |
| 2026-12-16 | 开源发布：多账号可视化看板、操作中心、微信扫码登录、账号过期与删除、轻量调度器 |

<div align="center">

**把签到、积分、额度和账号状态收进一块屏幕里。**

<sub>如果这个项目对你有帮助，欢迎点个 Star ⭐</sub>

</div>
