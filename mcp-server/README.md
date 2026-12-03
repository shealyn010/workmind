# WorkMind MCP 服务器

把 WorkMind 的工单接口（`finance-transaction` 的 `/api/work-order`）包装成一个 stdio MCP 服务器，
让 Wise 等 MCP 客户端可以直接查工单、看统计、改状态、建工单。状态机、参数校验和利润计算仍以 Java 后端为准，
这里只转发请求并精简结果。

## 工具

| 工具 | 读/写 | 作用 |
|---|---|---|
| `work_orders_list(status?, service_type?, page=1, size=20)` | 读 | 按状态、服务类型分页列出工单，按工单时间倒序，`size` 最多 50 |
| `work_order_stats(kind, start?, end?, limit=20)` | 读 | `by_type` 按服务类型 / `monthly` 按月 / `profit_by_location` 按地点（`start`、`end` 为 `YYYY-MM-DD`，默认今年 1 月 1 日到今天）汇总 |
| `work_order_set_status(order_id, status)` | 写 | 改工单状态；非法流转由后端状态机拒绝，错误原样返回 |
| `work_order_create(customer, total_revenue, service_type="维修", ...)` | 写 | 新建工单，初始状态 `pending`，成本/利润由后端计算；`order_time` 默认现在 |

- 服务类型：`安装` `维修` `巡检` `保养` `定制`
- 状态：`pending → assigned → accepted → arrived → in_progress → completed → confirmed → settled → closed`，
  另有 `in_progress ⇄ parts_needed`、`assigned → pending`、`accepted → assigned`、`closed → completed`（关单 7 天内）
- 返回紧凑 JSON（`id`、`customer`、`status`、`status_label`、`order_time`、金额等）；出错时返回人能看懂的错误，
  例如 `工单 xxx 不存在`、`状态流转不合法: [assigned] → [settled]，允许: [accepted, pending]`

## 配置（环境变量）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `WORKMIND_URL` | `http://localhost:8082` | 后端地址（直连 finance-transaction，不经网关；8082 不需要鉴权头） |
| `WORKMIND_USER_ID` | `5` | 以哪个用户查询和建单。库里现有工单全部属于 `admin`（id 5）；`work_order.user_id` 有外键，必须是已存在的用户 |
| `WORKMIND_TIMEOUT` | `60` | 单次请求超时（秒）。两百万行时 `profit_by_location` 约需 10 秒 |

## 安装与运行（虚拟机上）

```bash
cd ~/projects/finance-java/mcp-server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q tests      # 用假后端（httpx.MockTransport）测试，不需要数据库
.venv/bin/python workmind_mcp.py         # stdio 服务器，一般由 MCP 客户端启动，不用手动运行
```

使用前要先启动 MySQL 和后端（8082），见 `~/start-finance.sh`。

## 在 Wise 里添加

Wise 在 Windows 上，用 ssh 把虚拟机上的服务器当作本地命令启动。「连接 → 你的系统（MCP）」里填写：

- 名称：`workmind`
- 命令：`C:\Windows\System32\OpenSSH\ssh.exe`
- 参数（每行一个）：
  ```
  -o
  BatchMode=yes
  -i
  C:\Users\Shealyn\.ssh\id_ed25519_debianvm
  shealyn@192.168.245.129
  /home/shealyn/projects/finance-java/mcp-server/.venv/bin/python
  /home/shealyn/projects/finance-java/mcp-server/workmind_mcp.py
  ```
- 环境变量：`PROGRAMDATA=C:\ProgramData`（**必须**：MCP SDK 默认只传少数几个环境变量，缺了 `PROGRAMDATA`
  时 Windows 自带的 OpenSSH 会直接以 255 退出且不输出任何信息）
- 说明：`WorkMind 工单系统（虚拟机上）`

添加后把 `work_orders_list`、`work_order_stats` 设为「只读：直接运行」，两个写入工具保持「需要你批准」。

要换用户或后端地址，把变量写在远端命令前面，例如在 `.venv/bin/python` 那一行之前加一行 `env`，再加一行
`WORKMIND_USER_ID=2`（ssh 会把这些参数拼成远端命令）。
