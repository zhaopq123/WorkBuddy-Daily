# 🌱 WorkBuddy Daily · 多账号签到看板

> WorkBuddy 每日签到自动化 + 多账号可视化管理台：积分趋势、成长任务、套餐明细、签到活动、运行日志、手动操作，一屏掌握。

![Python](https://img.shields.io/badge/Python-3.9+-3776AB?style=flat-square&logo=python&logoColor=white)
![Vue](https://img.shields.io/badge/Vue-3-42b883?style=flat-square&logo=vue.js&logoColor=white)
![Element Plus](https://img.shields.io/badge/Element%20Plus-2.9-409eff?style=flat-square)
![Chart.js](https://img.shields.io/badge/Chart.js-4.4-ff6384?style=flat-square)
![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)

**GitHub**: https://github.com/zhaopq123/WorkBuddy-Daily ｜ **Gitee**: https://gitee.com/zhaopq/WorkBuddy-Daily

![看板总览](assets/dashboard.png)

## ✨ 功能特性

### 📊 多账号可视化看板

- **总览**：账号总数、剩余积分合计、今日签到进度、最高签到连签；账号概览表；总积分趋势；下次排程；最近运行
- **账号详情**：KPI、积分趋势（全部 / 7 天 / 3 天 / 24 小时）、积分套餐进度与到期提醒、签到活动明细、成长任务环形进度、该账号运行记录；Token 到期时间与凭据状态
- **操作中心**：手动签到、伙伴旅行领积分、抽奖、盲盒、连签兑换、补签卡、礼包补偿、徽章、刷新 Token 续期；可选单个账号或全部账号，实时回显执行结果与失败原因
- **运行记录**：按账号 / 模式（含手动任务）/ 状态筛选，支持分页
- **排程与日志**：调度器状态、下次任务倒计时、在线日志查看（文件 / 行数 / 自动换行）
- **设置**：自动刷新间隔（30 秒 / 60 秒 / 2 分钟 / 手动）、浅色 / 深色主题

![账号详情](assets/dashboard-account.png)

![操作中心](assets/dashboard-operations.png)

> 截图使用演示数据（示例号码），实际界面显示你接入的真实账号。

### 🔐 官方微信扫码登录

- 「添加账号」复用 WorkBuddy 客户端的外部浏览器登录流程，不调用任何非官方接口
- 扫码即加，无需手动填写 Token；同一账号重新扫码会更新凭据
- 支持关闭弹窗 / 刷新页面后继续等待扫码结果

### 🗂️ 账号管理

- 自动检查各账号 Token 到期状态（访问令牌 / 刷新令牌）
- 账号过期时给出提示，支持「重新扫码登录」「刷新 Token 续期」
- 支持删除账号（同步清理令牌池、AT 文件与 `.env` 中的对应条目，历史记录保留）

### ⏰ 轻量调度器

- 不依赖系统 crond：全流程 `07:00 / 12:00 / 23:30`，补签检查 `07:10–12:50` 每 10 分钟
- 任务超时看门狗（全流程 20 分钟 / 补签 5 分钟），避免卡死阻塞后续签到
- 检测到看板手动操作运行时自动跳过当轮，避免并发

### 🤖 自动化脚本

- Token 自动续期、积分 / 用量查询、成长任务、互动玩法、自动领奖、多渠道推送
- 支持 `--tasks` 白名单 / `--skip-tasks` 黑名单按需执行子任务
- 支持多账号并行查询与单账号执行（`--only N`）

## 🚀 快速开始

### 1. 环境依赖

```bash
pip install -r requirements.txt
```

Python 3.9+，Termux / Linux / Windows 均可运行。

### 2. 配置账号

方式 A：启动看板后点击右上角「添加账号」，用微信扫码登录（推荐）。

方式 B：在 `.env` 或环境变量中配置多账号刷新令牌：

```bash
WORKBUDDY_REFRESH_TOKEN='手机号:AT:RT
手机号:AT:RT'
```

### 3. 启动看板

```bash
WORKBUDDY_STATE_DIR=$PWD/state python3 dashboard_server.py
```

默认监听 `0.0.0.0:8091`，浏览器打开 `http://<服务器IP>:8091/`。

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WBDASH_HOST` | `0.0.0.0` | 看板监听地址 |
| `WBDASH_PORT` | `8091` | 看板监听端口 |
| `WORKBUDDY_STATE_DIR` | `./state` | 状态目录（与主脚本共用） |

### 4. 启动调度器

```bash
WORKBUDDY_STATE_DIR=$PWD/state python3 scheduler.py
```

生产环境可用 runit / systemd / supervisor 守护，示例见 [DASHBOARD.md](DASHBOARD.md)。

### 5. 常用命令

```bash
python workbuddy_daily.py                  # 全流程：续期 → 查询 → 任务 → 领奖
python workbuddy_daily.py --query          # 仅查询积分 / 用量 / 成长
python workbuddy_daily.py --refresh        # 仅刷新所有账号 Token
python workbuddy_daily.py --tasks checkin,travel   # 只跑指定子任务
python workbuddy_daily.py --skip-tasks lottery      # 跳过指定子任务
python workbuddy_daily.py --only 2         # 只跑第 2 个账号
python workbuddy_daily.py --sign-retry-only        # 只处理到点的签到补签
python scheduler.py --print-plan           # 打印后续排程
```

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

更多看板文档与配置说明请见 **[DASHBOARD.md](DASHBOARD.md)**。

## 🧪 测试

```bash
python3 -m unittest tests.test_dashboard_server tests.test_scheduler -v
python3 -m unittest discover -s tests -q
```

## ⚠️ 安全提示

- 看板写接口（添加账号 / 操作中心 / 删除账号）没有鉴权，默认监听 `0.0.0.0:8091`，仅适合在局域网使用
- **不要将 8091 端口直接暴露到公网**；远程访问请使用 VPN 或反向代理加访问控制
- `.env`、`state/`、`logs/` 已加入 `.gitignore`，请勿提交凭据与运行数据

## 📄 开源协议

本项目基于 [L0NE-6/WorkBuddy-Daily](https://github.com/L0NE-6/WorkBuddy-Daily) 修改扩展。原始版权声明、MIT 许可证与使用边界完整保留在 [LICENSE](LICENSE) 与 [NOTICE.md](NOTICE.md) 中。
