# 看板部署与排障

- 服务器连接参数见本地 `deploy/server_ssh.md`，迁移范围见[运行数据清单](data_manifest.md)。
- 账户盈亏与配比口径见看板内的「盈亏对账」和「配比说明」，策略规则见 [ALLOCATION.md](../docs/ALLOCATION.md)，定时任务见 [crontab.server](crontab.server)。

## 服务配置

生产服务 `trade-dashboard` 使用 `/root/miniconda/envs/rt/bin/python` 运行仓库内的 `/root/trade-it-easy/dashboard.py`，后端监听 `127.0.0.1:8765`。新装 [systemd 模板](trade-dashboard.service) 时，确认 `ExecStart` 指向仓库内的脚本。静态文件与后台代码使用同一份仓库。

- 在 `/etc/trade-dashboard.env` 中设置 `TRADE_DASHBOARD_USER` 和 `TRADE_DASHBOARD_PASSWORD`，文件权限为 `600`。改口令后重启服务。
- 在 `/etc/systemd/system/trade-dashboard.service.d/runtime-home.conf` 的 `[Service]` 下设置 `Environment=HOME=/root`，供 AmazingData/TGW 原生组件使用。改服务配置后执行 `systemctl daemon-reload` 并重启。

## 发布与验证

1. 在本地和服务器的项目环境验证 `tests/test_dashboard.py`、`tests/test_dashboard_quotes.py`、`tests/test_strategy_jobs.py` 和 `tests/test_etf_account.py`。
2. 更新服务器代码后立即执行 `systemctl restart trade-dashboard`。涉及 `src/account_replay.py`、`src/strategy_jobs.py` 等共享代码时，同时重启已安装的 `trade-feishu-book`，确保两侧使用同一套代码；并执行 `crontab deploy/crontab.server` 同步定时任务入口。
3. 执行 `systemctl is-active trade-dashboard`，确认服务运行。用本机地址请求 `/api/overview`，未登录应返回 `401`。从访问入口登录后，检查账户总览、估值刷新和策略报告。

## 流水、场外订单与收盘收益

在持仓行点击「流水」，会清除原筛选并定位当前标的，在同代码下区分场内和场外。流水列表可组合筛选交易日期、代码或名称、交易账户、类型、策略和渠道。策略划转按转出方和转入方均可查到。流水行只保留一个入口：可更正的流水显示「修改」，直接打开对应表单；场外订单的确认、撤销、在途划转等投影行显示「订单」，定位到该订单。

场外基金按订单管理：持仓行的「订单」按基金代码打开该基金的全部订单，顶栏「场外订单」打开全部有效订单；修改申购、删除申购、预约卖出在订单列表中操作，赎回的到账日、实收和撤销登记在赎回进度区操作。

点击「更正场内流水」会带入当前筛选和排序，仅处理场内买卖与出入金，筛选为场外时提示改走订单入口。编辑时按原流水筛选，补录行始终可见。可逐笔撤销，或勾选「只看已修改」查看当前筛选内的变动。「预览改动」会校验所有变更，包括已被筛选隐藏的行。预览用本地最新收盘行情比较修改前后的现金、资产和盈亏，缺价时不推算金额。返回修改会保留草稿，选择「备份、保存并重算」后才写入账本。

也可在「账户总览 → 收盘收益」直接操作。

- **重算收益**适合修复已改过流水造成的断线。已有场内收盘价优先复用，仅按缺口查询未复权行情。场外基金沿用已有记录中当时使用的单位净值，缺少原始记录时按账本净值日期和确认流水回放，无法反推确切公告时间。
- **更正场内流水**用于修改场内成交日期、数量、成交单价和手续费，修改出入金，或补录这四类流水。可以一次改多笔。提交前逐笔检查策略、交易账户的余额和持仓，校验失败不会落账。补录入金先于同日交易处理，其他补录排在原有同日流水之后。
- 迁移或导入时将所有截面持仓按原估值单价和数量转换成买入，并为每笔生成等额入金。原有现金按策略分别生成入金。尚未修正的日期和价格只是原截面的估计值。单价不含手续费，输入已含费用的平均成本时将手续费设为零，避免重复计费。
- 关联入金可提前，金额随买入价款和费用更新。勾选解除关联后，该笔入金保留，下一次打开即可独立编辑。导入的已交收持仓保留原估值日基点，修改买入日期后按正常交易交收。普通账户净值从最早入金前一个自然日的 1 起算，首日费用和价格变化计入收益。定期申购、确认和赎回沿用原订单操作。
- 历史更正和重算覆盖前在账本同级的 `account_backups/` 目录保存原始 JSON。更正时 `history_edits` 记录对应备份文件名。恢复整份备份会同时回退之后的新流水，恢复前需核对差异并暂停写入。备份包含账户数据，不要提交。
- 后台任务会重新计算账户和策略净值并补基准。缺价日期在图上断开，可展开查看原因。不指定 `--date` 执行 `portfolio_report.py` 时会重试未完成的历史任务及五日窗口外已过期的记录。

## 飞书机器人

同一个自建应用机器人承担两件事：通知推送（`src/notify/service.py` 用 `im/v1/messages` 单聊发交互卡片）和私聊记账（`feishu_book.py` 长连接收消息）。不需要另外建群、也不需要群机器人 Webhook。

在项目的 `.env` 设置 `FEISHU_APP_ID`、`FEISHU_APP_SECRET` 和 `FEISHU_OPEN_ID`。启用自建应用的机器人能力，开通 `im:message.p2p_msg:readonly` 和 `im:message:send_as_bot`。

1. 在仓库根目录运行 `python feishu_book.py --identify`。程序连接后，在飞书开放平台的「事件与回调」选择长连接，添加「接收消息」（`im.message.receive_v1`）并发布应用。
2. 私聊机器人发「身份」，把回执里的 Open ID 填入 `.env` 的 `FEISHU_OPEN_ID`。退出身份模式，使用项目环境从仓库根目录常驻运行 `python feishu_book.py`。
3. 私聊发 `help` 可查看格式。`pos 510300` 按策略和交易账户查账面份额。`buy r 510300 100 4.200` 登记已成交的场内买入，卖出用 `sell`。策略简称为 `c` 长期配置、`r` 跨资产动量、`q` 质量动量、`h` 待定组合，也可用中文全称。交易账户沿用看板规则，也可在成交价后加上看板中的交易账户名称。日期取消息发送时的北京时间，手续费按账户配置计算。
4. 推送和记账落在同一个会话：日报、再平衡提醒和日志告警直接发在这个私聊里，不需要看群。`FEISHU_OPEN_ID` 既是记账的鉴权白名单，也是推送的收件人。
5. `run q` / `run r` 可手动启动质量动量或跨资产动量，`status` 查看任务状态；看板顶部也有同样的启动按钮。定时任务由 cron 触发，但和手动任务一样经 `src/strategy_jobs.py` 执行，共用 `data/locks/` 下的文件锁，状态写入 `data/strategy_jobs.json`。交易日 14:30–14:50 不接入手动启动，避免抢锁让 14:40 定时任务被跳过。

## 访问与排障

- 对外入口由 [trade-dashboard-tunnel.service](trade-dashboard-tunnel.service) 提供。Cloudflare Quick Tunnel 重启后地址可能变化，在仓库根目录运行 `sh deploy/tunnel-url.sh` 查看当前地址。
- 页面打不开时查 `journalctl -u trade-dashboard -n 50`。服务正常而外部地址不可用时查 `journalctl -u trade-dashboard-tunnel -n 50`。
- 报告日期或收盘成绩停滞时，按 [crontab.server](crontab.server) 找到对应任务，再查看仓库 `logs/` 下的任务日志、`strategy_trigger_<key>.log` 和 `cron_error.log`。
