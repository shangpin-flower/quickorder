# serve 模式与自动建单说明（v2.3.0）

## 一、快速上手

```bash
# 1. 启动常驻服务（阻塞运行，建议放后台/开机自启）
python scripts/order_api.py serve

# 2. 之后每条微信消息只需一句：
python scripts/order_api.py auto "周容，19848755162，蓝光香江国际二期四区1栋601，明天上午送，红玫瑰x11束"

# 3. 查看状态 / 停止
python scripts/order_api.py daemon-status
python scripts/order_api.py daemon-stop
```

`serve` 启动后即进入**自动建单待命状态**：持有浏览器连接与登录态，每条消息进来按语义自动分流，无需人工选择命令。

## 二、自动建单的触发方式（核心规则）

每条消息进入统一入口（daemon 的 `POST /message` 或 CLI `auto` 命令），按以下顺序判定：

| 优先级 | 消息特征 | 自动动作 |
|---|---|---|
| 1 | 识别到 **电话 + 地址** | **立即渐进式建单**（create_fast）：基础单先写电话+地址，商品/备注随后增量补充；同时开启「建单会话」 |
| 2 | 缺电话/地址，但**会话窗口期内**（默认 30 分钟）有刚建的订单 | **自动补充**（append）到该订单：商品合并去重、同项累加数量、备注追加 |
| 3 | 消息无可写内容（无商品/备注/门牌，如寒暄） | `no_op`：不动订单，返回说明 |
| 4 | 缺电话/地址且无进行中会话 | `rejected`：返回核对清单与缺失项提示，不建单 |

设计对应目标流程：微信消息转发进来 → 自动识别电话/地址/时间/商品 → **识别到电话+地址立即写入订单**，不等人工犹豫 → 更多消息内容自动并入同一订单。

会话窗口的意图：同一位客户连续转发补充消息（加商品、改门牌、留言）时，30 分钟内全部自动归到最近建的订单，无需报订单号。窗口期过后再发消息会重新按规则 1 判定。

## 三、配置

配置文件：`C:\Users\超哥\.workbuddy\.myt_daemon_config.json`（首次运行自动生成，删除即恢复默认）

```json
{
  "port": 8765,                      // serve 监听端口（仅 127.0.0.1）
  "city": "南充",                    // 定位城市
  "auto_create": true,               // false 时只核对不建单（试运行期建议 false 观察）
  "session_window_minutes": 30,      // 建单会话窗口（分钟）
  "restore_idle_seconds": 10         // 建单后空闲多少秒把浏览器页面还原回 WorkBuddy
}
```

启动参数优先于配置文件：`python order_api.py serve --port 9000 --city 南充 --no-warm`。

相关文件：

| 文件 | 用途 |
|---|---|
| `~/.workbuddy/.myt_daemon_config.json` | serve / 自动建单配置 |
| `~/.workbuddy/.myt_session.json` | 建单会话（最近订单号+时间），daemon 重启后窗口期内仍可自动补充 |
| `~/.workbuddy/.myt_daemon.json` | daemon 运行状态（端口/pid/token），停止时自动清除 |
| `~/.workbuddy/.myt_credentials.json` | 麦芽田凭据（也可用环境变量 MYT_ACCOUNT/MYT_PASSWORD） |
| `~/.workbuddy/.myt_origin.json` | 浏览器来源页记录（自动返回 WorkBuddy 页面用） |

## 四、HTTP API（供程序化调用）

仅监听 127.0.0.1，请求须携带状态文件中的 token。

```bash
TOKEN=$(python -c "import json;print(json.load(open(r'C:\Users\超哥\.workbuddy\.myt_daemon.json'))['token'])")

# 自动建单（推荐，语义分流；带图片传 image_paths 数组，本地路径）
curl -X POST http://127.0.0.1:8765/message \
  -H "Content-Type: application/json" \
  -d "{\"token\":\"$TOKEN\",\"message\":\"消息原文\",\"image_paths\":[\"C:/tmp/order.jpg\"]}"

# 显式指定动作
curl -X POST http://127.0.0.1:8765/create_fast -d "{\"token\":\"$TOKEN\",\"message\":\"...\"}"
curl -X POST http://127.0.0.1:8765/append     -d "{\"token\":\"$TOKEN\",\"order_id\":\"123\",\"message\":\"...\"}"

# 图片订单：OCR 在常驻进程内执行（v2.6.0），CLI 只传路径，避免每次冷启动 OCR
curl -X POST http://127.0.0.1:8765/image \
  -d "{\"token\":\"$TOKEN\",\"path\":\"C:/tmp/order.jpg\",\"dry_run\":true}"
# 响应 result.ocr_text 为识别文本，dry_run=true 只识别+核对不建单

# 状态（含当前页面位置、会话窗口剩余分钟）
curl http://127.0.0.1:8765/status -H "X-Token: $TOKEN"
```

`/message` 响应中的 `action_taken` 字段说明实际动作：`create_fast(...)` / `append(...)` / `no_op` / `rejected` / `preview(...)`。

## 五、安全与可靠性设计

- **仅本机监听 + 随机 token 鉴权**：局域网与其他进程无法越权建单。
- **建单幂等**：10 分钟内同一内容重复提交返回原订单号；响应丢失绝不盲目重发，防重复下单。
- **防覆盖**：增量补充时电话/地址/定位字段锁定（disallow_modify_fields）。
- **连接自愈**：浏览器重启/标签页关闭自动重连；登录态失效自动重登。
- **页面自动还原**：建单后空闲 10 秒浏览器页面自动回到 WorkBuddy，不影响用户正常使用。

## 六、常见问题

- **端口被占**：改配置 `port` 或 `serve --port 9000`。
- **想先试跑不真建单**：配置 `"auto_create": false`，此时所有消息仅返回核对清单。
- **窗口期误补充**：调小 `session_window_minutes`；或用显式 `append`/`create` 指定订单。
- **daemon 未启动时调用 auto**：自动回退一次性连接模式（功能相同，每单多 ~3 秒连接成本）。

## 七、常驻服务运维（v2.5.0：定时重启 / 联网同步启动 / 健康检查归档）

脚本 `scripts/myt_service.py`（`order_api.py` 同名子命令等价）：

```bash
python scripts/order_api.py service-health           # 健康检查，退出码 0=全部通过
python scripts/order_api.py service-sync             # 与 WorkBuddy 联网状态同步（在线确保健康/按计划重启，离线待机）
python scripts/order_api.py service-sync --force-restart --reason manual  # 立即优雅重启
python scripts/order_api.py service-wait --timeout 900   # 等 WorkBuddy 启动并联网后同步（登录自启用）
python scripts/order_api.py service-install-startup  # 写登录自启脚本（Startup 目录 quickorder_service_sync.vbs）
python scripts/order_api.py service-archive --out-dir <目录>  # 健康检查通过后生成归档（md + json）
```

**判定与行为**：

| 场景 | `service-sync` 行为 | `action` |
|---|---|---|
| WorkBuddy 进程不在 或 外网不可达 | 待机：空闲常驻进程停止；不拉起 | `standby_stopped` / `standby_not_started` / `standby_kept_busy` |
| 在线 + 健康检查全过 + 未到重启间隔 | 保持现状（幂等） | `healthy_noop` |
| 在线 + 健康检查全过 + 运行 ≥ `restart_interval_hours` | 优雅重启 | `restarted` |
| 在线 + 未运行 / 不健康 | 拉起（必要时先清理失联进程） | `started` / `restarted` / `start_failed` |
| 在线 + 重启到期但正在建单 | 最多等 `busy_wait_seconds`，仍忙则本轮跳过 | `restart_deferred_busy` |

**配置新增**（`~/.workbuddy/.myt_daemon_config.json`）：

| 键 | 默认 | 说明 |
|---|---|---|
| `restart_interval_hours` | `6` | 按计划重启间隔（小时）；`0`=只在不健康时重启 |
| `online_check_url` | `https://www.workbuddy.cn` | 联网探测地址（收到任意 HTTP 响应即视为在线） |
| `online_timeout_seconds` | `4` | 联网探测超时 |
| `workbuddy_process_names` | `["WorkBuddy-app.exe","WorkBuddy.exe"]` | 判定 WorkBuddy 是否运行的进程名 |
| `busy_wait_seconds` | `25` | 重启前等待建单完成的最长秒数 |
| `start_timeout_seconds` | `30` | 拉起后等待健康就绪的最长秒数 |

**健康检查 5 项**：`state_file`（状态文件完整）、`process`（pid 存活）、`ping`（`/ping` 返回 ok 且 pid 一致）、`status_api`（`/status` 连接状态正常）、`port_match`（状态端口=配置端口）。

**运行态文件**（`~/.workbuddy/myt_service/`）：`serve.log`（常驻进程日志）、`health_latest.json`、`health_history.jsonl`、`service_state.json`（最近同步/重启/归档记录）。

**定时任务与同步启动**：
- 定时任务：WorkBuddy 自动化（rrule `FREQ=HOURLY;INTERVAL=6`）定时执行「service-sync → 健康通过则生成归档并上传/更新资料库节点 → 校验共享权限」；WorkBuddy 不在线时自动化不触发，恢复上线后下一次触发自动补齐。重启由 `restart_interval_hours` 判定，任务本身只负责按计划来敲一次门，不会在运行未到期时强制重启。
- 登录自启：Startup 目录 `quickorder_service_sync.vbs` 登录时运行 `service-wait`，轮询直到 WorkBuddy 进程启动且联网后才 `sync` 拉起常驻服务（最长等 900 秒）。
- 手动：`service-sync --force-restart` 立即重启；`daemon-stop` 停服务（下次 `service-sync`/定时任务会再拉起）。
