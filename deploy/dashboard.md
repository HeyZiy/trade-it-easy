# 看板部署与排障

- 服务器连接参数见本地 `deploy/server_ssh.md`，迁移范围见[运行数据清单](data_manifest.md)。
- 账户盈亏与配比口径见看板内的「盈亏对账」和「配比说明」，策略规则见 [ALLOCATION.md](../docs/ALLOCATION.md)，定时任务见 [crontab.server](crontab.server)。

## 服务配置

生产服务 `trade-dashboard` 使用 `/root/miniconda/envs/rt/bin/python` 运行仓库内的 `/root/trade-it-easy/dashboard.py`，后端监听 `127.0.0.1:8765`。新装 [systemd 模板](trade-dashboard.service) 时，确认 `ExecStart` 指向仓库内的脚本。静态文件与后台代码使用同一份仓库。

- 在 `/etc/trade-dashboard.env` 中设置 `TRADE_DASHBOARD_USER` 和 `TRADE_DASHBOARD_PASSWORD`，文件权限为 `600`。改口令后重启服务。
- 在 `/etc/systemd/system/trade-dashboard.service.d/runtime-home.conf` 的 `[Service]` 下设置 `Environment=HOME=/root`，供 AmazingData/TGW 原生组件使用。改服务配置后执行 `systemctl daemon-reload` 并重启。

## 发布与验证

1. 在本地和服务器的项目环境验证 `tests/test_dashboard.py`、`tests/test_dashboard_quotes.py`、`tests/test_strategy_jobs.py` 和 `tests/test_etf_account.py`。
2. 更新服务器代码后立即执行 `systemctl restart trade-dashboard`。涉及 `src/portfolio_ledger/`、`src/strategy_jobs.py` 等共享代码时，同时重启已安装的 `trade-feishu-book`，确保两侧使用同一套代码。执行 `crontab deploy/crontab.server` 同步定时任务入口。
3. 执行 `systemctl is-active trade-dashboard`，确认服务运行。用本机地址请求 `/api/overview`，未登录应返回 `401`。从访问入口登录后，检查账户总览、估值刷新和策略报告。

## 飞书机器人

同一个自建应用机器人承担两件事：通知推送（`src/notify/service.py` 用 `im/v1/messages` 单聊发交互卡片）和私聊记账（`feishu_book.py` 长连接收消息）。不需要另外建群、也不需要群机器人 Webhook。

在项目的 `.env` 设置 `FEISHU_APP_ID`、`FEISHU_APP_SECRET` 和 `FEISHU_OPEN_ID`。启用自建应用的机器人能力，开通 `im:message.p2p_msg:readonly` 和 `im:message:send_as_bot`。

1. 在仓库根目录运行 `python feishu_book.py --identify`。程序连接后，在飞书开放平台的「事件与回调」选择长连接，添加「接收消息」（`im.message.receive_v1`）并发布应用。
2. 私聊机器人发「身份」，把回执里的 Open ID 填入 `.env` 的 `FEISHU_OPEN_ID`。退出身份模式，使用项目环境从仓库根目录常驻运行 `python feishu_book.py`。
3. 私聊发 `help` 查看当前指令与参数格式；账户建议里会附带记账指令模板，成交价等待成交后填写。场内买卖填份额和成交价；场外基金填申购金额或赎回份额（如 `buy c 110020 2500`、`sell c 020884 434.98`），申购按公布净值自动确认，赎回默认按 0% 费率自动确认并在预计到账日（默认 T+1 交易日）结转成可用现金，有差异可在看板调整费率、到账日或更正实收。推送和记账落在同一个会话：日报、再平衡提醒和日志告警直接发在这个私聊里，不需要看群。`FEISHU_OPEN_ID` 既是记账的鉴权白名单，也是推送的收件人。
4. 飞书私聊指令支持启动策略和查询任务。看板只读预览不改正式建议，手动正式重算仅在交易日盘中开放。推送报告和同步自选股需另行确认。手动与定时运行经 `src/strategy_jobs.py` 共用 `data/locks/` 下的文件锁，预览和正式状态分开写入 `data/strategy_jobs.json`。工作日 14:30–14:50 不接入手动任务，为 14:40 定时运行留出窗口。

## 账本更正与恢复

- 验证记账提交时使用隔离的测试账本。更正导入的场内买入时，关联入金金额会随成交价款和费用更新，补录前先核对是否已有入金。
- 看板更正历史流水或重算并覆盖收盘记录前，会将原账本保存在同目录的 `account_backups/`。恢复整份账本会回退备份后的所有流水，操作前先暂停写入并核对差异。备份含账户数据，不要提交到仓库。
- 收益曲线断线时先查缺价日期。重算会复用已有收盘价和当时记录的基金净值，缺失的净值公告时间无法从净值日推断。日常收盘任务会重试未完成的历史重算，按指定日期运行 `portfolio_report.py --date` 时跳过这一步。

## 访问与排障

- 对外入口由 [trade-dashboard-tunnel.service](trade-dashboard-tunnel.service) 提供。Cloudflare Quick Tunnel 重启后地址可能变化，在仓库根目录运行 `sh deploy/tunnel-url.sh` 查看当前地址。
- 页面打不开时查 `journalctl -u trade-dashboard -n 50`。服务正常而外部地址不可用时查 `journalctl -u trade-dashboard-tunnel -n 50`。
- 报告日期或收盘成绩停滞时，按 [crontab.server](crontab.server) 找到对应任务，再查看仓库 `logs/` 下的任务日志、`strategy_trigger_<key>.log` 和 `cron_error.log`。
