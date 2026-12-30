<div align="center">

# 🌱 AI 签到台 · ai-checkin

**WorkBuddy × 豆包 多平台自动签到与可视化管理控制台**

WorkBuddy 签到/积分/成长任务 · 豆包天天领额度 · 多账号排程 · 自动续期与失效提醒 · 签到日历 · 运行日志

[![GitHub](https://img.shields.io/badge/GitHub-zhaopq123%2Fai--checkin-181717?style=for-the-badge&logo=github&logoColor=white)](https://github.com/zhaopq123/ai-checkin)
[![Gitee](https://img.shields.io/badge/Gitee-zhaopq%2Fai--checkin-c71d23?style=for-the-badge&logo=gitee&logoColor=white)](https://gitee.com/zhaopq/ai-checkin)
[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Vue](https://img.shields.io/badge/Vue-3-42b883?style=for-the-badge&logo=vue.js&logoColor=white)](https://vuejs.org/)
[![License](https://img.shields.io/badge/License-MIT-2ea44f?style=for-the-badge)](LICENSE)

[✨ 功能特色](#-功能特色) · [🖼️ 界面预览](#-界面预览) · [🚀 快速开始](#-快速开始) · [🖱️ 操作中心](#-操作中心) · [📄 说明](#-来源与许可说明)

</div>

---

## 📌 项目简介

**AI 签到台（ai-checkin）** 是一个自托管的多平台签到管理控制台，统一整合 **WorkBuddy** 与 **豆包「天天领额度」** 两条业务线，内置各自独立签到核心模块（`workbuddy_daily.py` 与 `doubao_core.py`），无需外部子系统。后台由统一轻量调度器执行定时签到，前台通过 **Web 控制台** 一屏查看双平台进度、积分与额度趋势、套餐到期、签到日历与运行日志。

- **后端**：Python 标准库 HTTP 服务 + 轻量统一调度器（内置豆包核心 `doubao_core.py`），不依赖系统 crond
- **前端**：Vue 3 + Element Plus + Chart.js，全部依赖本地化，不依赖外部 CDN，无需构建
- **部署**：单机 / Termux / 手机 Termux+runit / 青龙均可运行

> 界面截图使用演示数据（示例号码），实际界面显示你接入的真实账号。

---

## ✨ 功能特色

<table>
<tr>
<td width="50%" valign="top">

### 📊 多账号可视化看板

- **总览**：账号总数、剩余积分合计、今日签到进度、最高签到连签、账号概览表、总积分趋势、下次排程、最近运行
- **账号详情**：KPI、积分趋势（全部 / 7 天 / 3 天 / 24 小时）、积分套餐进度与到期提醒、签到活动、成长任务环形进度、账号运行记录
- **运行记录**：按账号 / 模式 / 状态筛选与分页
- **排程与日志**：调度器状态、任务倒计时、在线日志（文件 / 行数 / 自动换行）
- **设置**：自动刷新间隔、浅色 / 深色主题、移动端适配

</td>
<td width="50%" valign="top">

### 🖱️ 操作中心与账号管理

- **手动签到**：立即签到；瞬时失败自动进入补签队列由调度器重试
- **伙伴旅行领积分**、抽奖、盲盒、连签兑换、补签卡、礼包补偿、徽章
- **刷新 Token 续期**：访问令牌过期可立即续期
- **官方微信扫码登录**：复用 WorkBuddy 客户端同款外部浏览器登录链路，扫码添加或更新账号
- **账号过期处理**：Token 到期检查、状态提示、重新扫码登录
- **删除账号**：清理令牌池 / AT 文件 / `.env` 对应条目，历史保留

</td>
</tr>
<tr>
<td width="50%" valign="top">

### ⏰ 轻量调度器

- 全流程：`07:00 / 12:00 / 23:30`
- 补签检查：`07:10–12:50` 每 10 分钟
- 任务超时看门狗（全流程 20 分钟 / 补签 5 分钟），避免卡死阻塞后续签到
- 检测到看板手动操作运行时自动跳过当轮，避免并发

</td>
<td width="50%" valign="top">

### 🤖 自动化脚本

- Token 自动续期、积分 / 用量 / 成长查询
- 成长任务自动执行、自动领奖、互动玩法
- 支持 `--tasks` / `--skip-tasks` 按需过滤子任务
- 支持 `--only N` 单账号执行
- 多渠道推送：PushPlus / Bark / WxPusher / Server酱 / 企业微信 / 钉钉 / 青龙

</td>
</tr>
</table>

### 🍀 豆包「天天领额度」签到（内置 `doubao_core.py`）

- **内置自包含**：核心签到模块内嵌于项目，账号配置与每日账本存放于本地 `state/doubao/`（已加入 `.gitignore`）
- **多方式添加账号**：扫码登录（官方抖音 APP 扫码体系，异常自动换干净会话）/ 手机号验证码 / Cookie 导入；同账号重登原地更新 Cookie 并保留备注与配置
- **账号管理**：备注名原地重命名（历史账本同步迁移）、账号启用/停用开关、手动签到二次确认
- **自动续期与失效提醒**：自动捕获上游响应下发的滑动续期 Cookie 并安全回写；只读巡检识别登录失效（710012001）自动红标并在总览告警
- **签到统计**：近 30 天签到日历热力格、近 14 天完成趋势图、每日账本明细
- **页面可配排程**：在控制台直接增删每天自动签到时间点（保存约 10 秒内生效），支持暂停/恢复自动签到；与 WorkBuddy 补签冲突时刻自动错峰

---

## 🖼️ 界面预览

### 总览

![看板总览](assets/dashboard.png)

### 账号详情

![账号详情](assets/dashboard-account.png)

### 操作中心

![操作中心](assets/dashboard-operations.png)

---

## 🚀 快速开始

### 1. 环境依赖

```bash
pip install -r requirements.txt
```

Python 3.9+，Termux / Linux / Windows 均可运行。

### 2. 配置账号

- **方式 A（推荐）**：启动看板后点击右上角「添加账号」，使用微信扫码登录
- **方式 B**：在 `.env` 或环境变量中配置多账号刷新令牌：

```bash
WORKBUDDY_REFRESH_TOKEN='手机号:AT:RT
手机号:AT:RT'
```

### 3. 启动看板

```bash
WORKBUDDY_STATE_DIR=$PWD/state python3 dashboard_server.py
```

默认监听 `0.0.0.0:8091`，浏览器打开 `http://<服务器IP>:8091/`。

### 4. 启动调度器

```bash
WORKBUDDY_STATE_DIR=$PWD/state python3 scheduler.py
```

生产环境可用 runit / systemd / supervisor 守护，配置示例见 [DASHBOARD.md](DASHBOARD.md)。

### 5. 常用命令

```bash
python workbuddy_daily.py                  # 全流程：续期 → 查询 → 任务 → 领奖
python workbuddy_daily.py --query          # 仅查询积分 / 用量 / 成长
python workbuddy_daily.py --refresh        # 仅刷新所有账号 Token
python workbuddy_daily.py --tasks checkin,travel   # 只跑指定子任务
python workbuddy_daily.py --skip-tasks lottery      # 跳过指定子任务
python workbuddy_daily.py --only 2         # 只跑第 2 个账号（严格校验 1~账号总数，0/负数/越界/非数字直接报错退出，不会误跑最后一个号）
python workbuddy_daily.py --sign-retry-only        # 只处理到点的签到补签
python workbuddy_daily.py --help           # 查看完整帮助（在加载账号前直接退出，不联网、不执行签到）
python scheduler.py --print-plan           # 打印后续排程
```

### 配置项

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WORKBUDDY_REFRESH_TOKEN` | — | 多账号刷新令牌（每行 `手机号:AT:RT`）；也可用看板微信扫码添加 |
| `WORKBUDDY_TASKS` | — | 子任务白名单（逗号分隔），如 `checkin,travel` |
| `WORKBUDDY_SKIP_TASKS` | — | 子任务黑名单 |
| `WBDASH_HOST` | `0.0.0.0` | 看板监听地址 |
| `WBDASH_TOKEN` | 空（不启用） | 可选看板访问令牌；设置后 `/api/*` 请求需带 `X-WBDash-Token`（浏览器在「设置 → 访问令牌」填写） |
| `WBDASH_PORT` | `8091` | 看板监听端口 |
| `WORKBUDDY_STATE_DIR` | `./state` | 状态目录（与主脚本共用） |
| `WORKBUDDY_NOTIFY` | `always` | 推送策略：`always` / `fail` / `0` |

---

## 🖱️ 操作中心

侧边栏「操作中心」可选**全部账号**或**单个账号**执行以下操作，并实时回显执行输出：

| 操作 | 任务代号 | 说明 |
| --- | --- | --- |
| 手动签到 | `checkin` | 立即签到；瞬时失败自动进入补签队列 |
| 伙伴旅行领积分 | `travel` | 派猫猫旅行并按官方回执领取旅行积分 |
| 抽奖 / 盲盒 / 连签兑换 / 补签卡 / 礼包补偿 / 徽章 | 同名代号 | 对应互动玩法，可单独执行 |
| 刷新 Token 续期 | `--refresh` | 所有账号强制续期 Token |

### 常见问题处理

- **签到失败**：瞬时失败（500/网络异常）自动进入补签队列，调度器在 `07:10–12:50` 每 10 分钟重试；凭据失效会提示重新扫码；账号受限/企业版会给出原因
- **账号过期**：账号详情页显示访问令牌 / 刷新令牌到期时间与状态；访问令牌过期可点「刷新 Token 续期」，刷新令牌过期点「重新扫码登录」
- **删除账号**：账号详情页右上角「删除账号」→ 二次确认，移除本地凭据并保留历史记录

更详细的接口、部署与异常处理说明见 [DASHBOARD.md](DASHBOARD.md)。

---

## 📁 项目结构

| 路径 | 说明 |
| --- | --- |
| `workbuddy_daily.py` | 主脚本：续期、查询、签到、成长任务、互动玩法、自动领奖、推送 |
| `dashboard_server.py` | 看板服务：页面、API、静态资源、gzip、微信扫码登录代理、账号操作 |
| `dashboard.html` | 单文件前端应用（Vue 3 + Element Plus + Chart.js，本地依赖） |
| `scheduler.py` | 轻量调度器（替代 crond，带超时看门狗与并发保护） |
| `run.sh` | 任务入口脚本（加载 `.env`、设置状态目录） |
| `assets/vendor/` | 前端依赖本地副本（版本与许可证见 `assets/vendor/README.md`） |
| `tests/` | 单元测试（含看板 / 调度器专项与隐私检查） |
| `DASHBOARD.md` | 看板部署、接口、操作中心与异常处理说明 |

---

## 🧪 测试

```bash
python3 -m unittest tests.test_dashboard_server tests.test_scheduler -v
python3 -m unittest discover -s tests -q
```

---

## 豆包签到整合（v1.5.0）

本看板（`:8091`）可直接管理本机豆包子系统（`Doubao-Checkin`）的多账号签到：侧边栏「豆包多账号」或总览页「豆包多账号签到」入口进入。

- 添加账号与 WorkBuddy 一样在弹窗里完成：支持**扫码登录**（官方二维码 + 自动轮询/换码）、**手机号验证码登录**（60 秒限发、官方 `mix_mode` 编码、滑块安全验证自动提示改扫码）以及 Cookie 导入兜底。
- 签到动作复用豆包子系统原生 `doubao_checkin.py run` 与每日账本，定时签到已收编进 WorkBuddy `wbdaily`（`scheduler.py`）统一排程（原 `doubaosched` 已停用，不会双跑）。详见 `DASHBOARD.md`。

## ⚠️ 安全提示

- 看板写接口（添加账号 / 操作中心 / 删除账号）默认开启**跨站写请求拦截（CSRF）**，并支持可选 `WBDASH_TOKEN` 访问令牌鉴权（设置后所有 `/api/*` 需带 `X-WBDash-Token`）；删除与指定账号操作带 `name` 二次校验防旧页面序号错位
- 手动操作带超时看门狗（全流程 45 分钟、查询/续期 5 分钟、其他 10 分钟），超时自动终止并释放占用；扫码登录后台自动查询会回收子进程防僵尸进程
- 日常调度由 runit 托管的 `wbdaily`（`scheduler.py`）承担；crontab 中旧的 WorkBuddy 三行与 GitHub Actions 的 `schedule` 均已停用，防止双跑互踢 RT
- 看板默认监听 `0.0.0.0:8091`，仅适合在局域网使用；**不要将 8091 端口直接暴露到公网**，远程访问请使用 VPN 或反向代理加访问控制
- `.env`、`state/`、`logs/` 已加入 `.gitignore`，请勿提交凭据与运行数据
- 本项目仅供学习与个人账号自动化管理交流，请遵守相关平台服务条款；因使用不当造成的账号风险由使用者自负

---

## 📄 来源与许可说明

- 本项目主脚本基于 [L0NE-6/WorkBuddy-Daily](https://github.com/L0NE-6/WorkBuddy-Daily) v67（MIT）修改扩展
- 多账号可视化看板、操作中心、官方微信扫码登录代理、Token 到期检查与账号删除、轻量调度器、专项测试与文档为本项目新增 / 重写，由 **zhaopq** 维护
- 原始版权声明、MIT 许可证与使用边界完整保留在 [LICENSE](LICENSE) 与 [NOTICE.md](NOTICE.md) 中，使用前请一并阅读

### 更新记录

| 日期 | 内容 |
| --- | --- |
| 2026-12-16 | 开源发布：多账号可视化看板、操作中心、官方微信扫码登录、账号过期与删除、轻量调度器、专项测试 |
| 2026-12-15 | 基于 v67 主脚本完成看板化改造与文档整理 |

<div align="center">

**把签到、积分、任务和账号状态收进一块屏幕里。**

<sub>如果这个项目对你有帮助，欢迎点个 Star ⭐</sub>

</div>
