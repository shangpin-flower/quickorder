---
name: quickorder
display_name: 自动建单
display_name_en: QuickOrder
description: 麦芽田同城配送订单自动建单技能。当用户转发或粘贴客户订单消息——尤其是微信聊天记录里包含收货地址与送达时间的消息（文字、截图、wechat-chat-history 附件）——即使没有明确说"建单/下单"，也应自动触发本技能并直接进入单据创建流程，无需用户手动召唤。自动解析收货人、电话、地址、门牌号、商品数量、单价、送达时间、备注，逐项与原消息核对，定位强制南充区域，备注写入内部字段（跑腿不可见），直接在麦芽田后台创建订单，发单按钮留给用户手动确认。显式触发词：自动建单、快单、建单、下单、进单、生成订单、麦芽田、导入麦芽田、/quickorder；英文触发词：quickorder、quick order、create order、place order。
description_zh: 麦芽田同城配送自动建单。微信转发的客户订单消息（含地址+时间，文字或截图）即使未说"建单"也应自动触发，直接解析要点（收货人、电话、地址、门牌、商品、单价、送达时间、备注）、逐项核对、定位强制南充、内部备注与跑腿可见字段分流、后台自动创建订单，用户只需最后点一次「发单」。中文召唤词：自动建单、快单、建单、下单、进单。
description_en: Auto-create delivery orders in the Maiyatian SaaS console. This skill should trigger automatically when a customer order message is forwarded or pasted — especially WeChat chat messages carrying a delivery address and time, even without an explicit "create order" instruction — then parse receiver, phone, address, door number, products, prices and delivery time, verify against the original message, force Nanchong geocoding, route remarks to internal-only fields, and create the order end-to-end. Manual triggers: /quickorder, quickorder, quick order, create order, place order.
examples_zh:
  - "微信聊天记录里转发一条「地址：财富天街麻爪爪，明天早上8点送过去」——无需说建单，自动识别并进入建单流程"
  - "「周容，号码19848755162，蓝光香江国际二期四区1栋601，明天上午送过来，红玫瑰x11束」→ 自动建单"
  - "发一张订单截图：自动建单"
  - "「自动建单，把这条消息导入麦芽田后台，不要写进跑腿可见的备注」"
examples_en:
  - "Forward a WeChat message containing a delivery address and time — auto-trigger order creation without saying 'create order'"
  - "/quickorder 周容，19848755162，蓝光香江国际二期四区1栋601，明天上午送，红玫瑰x11束"
  - "Send an order screenshot and ask to auto-create the order"
version: 2.10.0
author: 老板
agent_created: true
---

# 自动建单（QuickOrder · 麦芽田全自动建单）

## Overview

将客户订单消息（微信转发的文字、截图、聊天记录附件，或表格文本）全自动转化为麦芽田单店版后台的同城配送订单：解析 → 逐项核对 → 确保登录 → 南充定位解析 → 自动创建订单 → 输出订单号。发单按钮留人工。

## 触发机制（自动优先）

本技能以**语义自动触发**为主，手动召唤为辅：

1. **自动触发（无需召唤）**：当对话中出现微信转发的客户订单消息，且同时包含**收货地址**与**送达时间**（典型如「地址：财富天街麻爪爪，明天早上8点送过去」），即使消息里没有"建单/下单"字样，也应自动加载本技能并直接进入单据创建流程。判断依据是消息内容形态（地址+时间+可选姓名/电话/商品），不是用户是否说了触发词。
2. **图片自动触发**：用户发来订单截图，且上下文表明是客户订单（含地址/时间/电话等要素）时，同样自动进入建单流程，先 OCR 再建单。
3. **手动召唤**：用户输入 `/quickorder`、`quickorder`、`自动建单`、`快单`、`建单`、`下单`、`进单`、`导入麦芽田`。

> 防误触发：纯讨论订单规则、询问"怎么建单"、或只有零散文字而无地址+时间组合的消息，不自动建单，仅按需说明。

## 执行流程

1. **接收消息**：文字消息直接使用；图片消息先保存临时路径（建单时通过 `--image` / daemon `image_paths` 一并附加到订单）。
   - `wechat-chat-history` 附件必须**文本和图片都处理**（v2.7.0 强制流程）：
     1. 读 `extracted_dir_path` 下的 `聊天记录.txt` 作为消息原文；
     2. 若系统提供 `<media_files>` 的 `path`，直接用这些本地路径；否则运行 `python scripts/chat_history_images.py <聊天记录zip路径或extracted_dir_path>`，把 stdout 的 JSON `images` 数组作为 `--image` 参数；
     3. **聊天正文出现 `[图片]` 但提取到 0 张图时**：照常按规则 0 建单，不得因缺图等待；建单汇报后**立即明确告知用户「聊天记录里的图片未随附件导出，请补发图片」**。用户补图后用 `append <订单号> "商品：…" --image <图片路径>` 写入，绝不能静默漏图。
2. **运行脚本**（脚本路径相对于本技能目录）：
   - **serve 模式 + 自动建单（推荐，v2.3.0）**：
     1. 启动常驻服务：`python scripts/order_api.py serve`（读 `~/.workbuddy/.myt_daemon_config.json`，端口/城市/自动建单开关/会话窗口/空闲还原时长均可配）；
     2. 每条微信消息统一入口：`python scripts/order_api.py auto "消息原文"`（或 daemon `POST /message`）。触发规则：**电话+地址齐全 → 立即建单**；30 分钟窗口期内缺电话/地址的后续消息 → **自动补充到最近订单**；无可写内容 → no_op；缺字段且无会话 → 返回核对清单提示。详细规则与配置见 `references/auto_serve.md`。
   - 显式指定动作：`python scripts/order_api.py create "消息" --fast` / `append <订单号> "消息"` / `preview "消息"`
   - **订单图片（v2.3.1，v2.7.0 强化）**：`create` / `append` / `auto` 均支持 `--image <图片路径>`（可多次），图片自动上传并写入订单图片区**且同步写入首个商品的缩略图**（v2.7.0 起无条件写 goods[0].thumb，不再依赖 media_images 是否持久化）；`image` OCR 命令自动把原图附加到订单；daemon 各接口 payload 传 `image_paths: ["路径", ...]`
   - daemon 未启动时上述命令自动回退一次性连接模式（功能相同，每单多 ~3s 连接成本）；`daemon-status`/`daemon-stop` 管理常驻进程；`--no-daemon` 强制本地模式。
   - 图片订单：`python scripts/myt_auto.py --image <图片路径>`
   - 从工作目录运行时，脚本绝对路径：`C:\Users\超哥\.workbuddy\skills\quickorder\scripts\myt_auto.py`
3. **核对结果**：脚本输出逐项核对清单（✅/⚠️）。存在 ⚠️ 项时向用户原样转达核对清单；未识别到商品等字段按规则 0 用占位值补齐后照常建单，不追问、不用缺失字段阻断建单。
4. **汇报订单号**：创建成功后告知订单号，并提醒到麦芽田后台（saas.maiyatian.com）→ 订单 → 新订单，核对后手动点「发单」。

## 业务规则（强制）

执行任何建单操作前，先阅读 `references/business_rules.md`。核心五条：

0. **信息齐全直进单（最高优先级）**：地址完整 + 11 位有效电话即视为满足进单条件，直接建单，**不得追问**；收货人缺→「客户」，商品缺→「代配商品」x1，送达时间缺→立即送达，门牌缺→留空。仅在地址/电话本身缺失、地址解析失败、POI 不在南充、登录失效或接口报错时才与用户交互。
1. 定位统一南充（region=511300，POI 城市校验不过则终止）
2. **备注分流（v2.8.0 更新）**：客户留言/贺卡祝福写 `user_remark`（跑腿可见、打印在留言框）；内部备注、客服备注、原话留档写 `system_remark`。无客户留言时 `user_remark` 留空
3. 进单前逐项核对，未识别项按规则 0 用占位值补齐，不中断建单、不反问用户
4. 只建单不自动发单
5. **图片与详情（v2.8.0）**：一张图片代表一束花，通过图片检索商品库/详情中的同款花束并输出简要花材说明；客户提供详细花材组合时直接填入订单商品栏，不被商品库通用名覆盖；**价格不写（v2.9.2）**：只有客户消息里明确写了单价才照填，其余一律写 0（商品库价不再回填、无兜底价），由人工在后台补价
6. **到店自取（v2.9.0）**：消息含「到店自取 / 到店提 / 自提 / 自取」即判为自提订单（`fulfillment=pickup`）：不需要配送地址与电话，`delivery_type=1`，自提门店取账号门店列表（默认第一间「尚品花业」南充西河南路277号，可用 `MYT_PICKUP_SHOP_ID` 指定）；缺电话用门店电话占位、缺收货人用「客户」；自提时间取消息里的时刻（如「晚上6点」→ 今天 18:00）。定时建单用 WorkBuddy 一次性自动化到点执行同一 `create` 命令

## 环境依赖

- browser-automation-cdp 技能 + 本机浏览器（登录态持久化；过期时脚本自动用凭据重登，需图形验证码时提示用户手动登录一次）
- Python 包 `rapidocr_onnxruntime`（图片订单 OCR）
- 凭据（v2.1.0 起不再硬编码在代码里）：环境变量 `MYT_ACCOUNT`/`MYT_PASSWORD`，或本地文件 `C:\Users\超哥\.workbuddy\.myt_credentials.json`（JSON：`account`/`password` 字段）。凭据缺失且登录态失效时脚本会明确报错指引配置
- 环境变量可选覆盖：`MYT_CITY`、`CDP_SKILL_DIR`

## 更新记录（v2.10.0，2026-12-29 —— 微信位置分享地址 / 空地址标签吞行 / 错配 POI 拦截 / 花篮按对换算）

**缺陷（客户「两对花篮」单一直进不去）**：① 微信「[位置] 四川润庭雅筑建设发展有限公司」不被识别，正文「收或人地址：」为空时 `地址[：:]\s*` 的 `\s*` 吞掉换行，把下一行「配送时间：10点前必须送到」当成地址；② 纯相似度选点把该串选成「10点酒吧（惠泉路192号）」，核对清单仍全绿；公司名选中同音的「翠庭雅筑/金龙雅筑」等外县 POI；③「两对花篮」建成「两对花篮 x1」，未换算 1 对=2 个。

**修复**：① 识别 `[位置]/[定位]/[location]` 行作为地址来源，空地址标签回退位置名；地址取值改同一行 `[ \t]*` 且带标签行（配送时间/电话/备注等）禁入地址启发式；② `resolve_address` 加文字锚点门槛（≥3 字公共子串或 POI 全名在目标内；单位名须包含字号；行政区划级 POI 不算命中），不匹配即中止不建单；精确 POI 缺失时按道路名退化定位（`府荆中路二段33号`→`府荆中路`，按段/门牌就近取点），订单地址栏保留完整真实地址，核对信息注明「无精确POI…发单前核对」；③ 新增地址别名表 `~/.workbuddy/.myt_addr_alias.json`（`{位置分享名/登记名: 正式地址}`），位置分享名地图库无 POI 时按别名解析；④「两对/一对+花篮等」换算为个数；`verify` 同步认可按对计数。
**验证**：`selftest` 53 项 PASS（新增 8 项 v2.10.0 回归），`run_checks.py` PASS；实测该单自动入口（含图片）成功建单 13650602538（何雯，4 个花篮，10:00，图片已写商品图，单价 0）。

## 更新记录（v2.9.2，2026-12-26 —— 自动进单不写价格，默认 0）

**需求**：自动建单不得替客户写价。此前无报价时按兜底价 ¥20 写入，并会用商品库 SKU 价回填。

**改动**：
1. `DEFAULT_SELF_ORDER_PRICE` 默认 `0`（`MYT_DEFAULT_PRICE` 可覆盖）。
2. `_resolve_goods_price_cents()` 只认消息里明确写的单价；`catalog_price` 入参废弃不用。`lookup_goods()` 不再用 SKU 价回填 `p['price']`。
3. `update_order()` 的 `total_price` 一律按 goods 重算，不再沿用详情里的旧总价（否则商品价改 0 后总价仍留在旧金额）。
4. 实测：麦芽田后台接受单价 0 / 总价 0（已把订单 13636382113 改到 0 并回读确认 `total_price=0`）。

**验证**：`selftest` 45 项 PASS（新增 `test_self_order_price_defaults_to_zero`：无报价单价/总价 0、明确报价照填 82 元、基础单占位商品 0、改单总价按 goods 重算）。

## 更新记录（v2.9.1，2026-12-26 —— 自取单消息已写商品时图片不再追加第二件商品）

**缺陷**：v2.8.0 的 `merge_image_bouquet` 无条件把图片检索出的花束商品拼到商品栏前面；消息已写明商品（如「手提水果花篮」）并附实拍图时，会建成两条商品。

**修复**：`order_api.merge_image_bouquet` 在消息已有商品时直接返回（图片仍由 `--image` 链路写入 `media_images` 与 `goods[0].thumb`），仅当商品为空时才用图片检索结果补一束花。新增回归 1 项，`selftest` 45 项 PASS。

## 更新记录（v2.9.0，2026-12-26 —— 到店自取订单 + 定时建单）

**需求**：客户到店自取（无配送地址/电话）的订单此前建不了（解析无地址 → 地址解析失败中断）；「晚上6点自动建单」这类定时需求无落地方式。

**改动**：
1. **到店自取（delivery_type=1）**：`parse_message` 识别「到店自取/自提」写 `fulfillment='pickup'`；`verify()` 改为核对取货方式 + 自提时间，不再要求配送地址；新增 `resolve_pickup_shop()` 读 `/order/getShopsWithRec/` 选门店（消息点名 > `MYT_PICKUP_SHOP_ID` > 推荐 > 第一间）；`_order_fd()` 对自取单填 `delivery_type=1` + `shop_id/shop_name` + 门店地址与 gcj02 坐标，缺电话用门店电话占位、缺收货人用「客户」。
2. **自动入口**：`auto_handle_message` 识别到「自取 + 商品/备注」即走 `create_fast`；`order_api` 的 `create / create_fast / create_from_order` 自提订单跳过地址解析改用门店（`_resolve_dest`）。
3. **刚到点不推后**：`delivery_time_unix` 对 15 分钟内刚到的时刻按「立即」处理（否则 18:00:05 建「晚上6点」自提会被推到 20:00）。
4. **核对**：未写数量的商品默认 x1，不再判成未核对项。

**定时建单**：WorkBuddy 一次性自动化（`scheduledAt` 到点）执行 `python scripts/order_api.py create "<原文>" --json`；发单仍留人工。

**验证**：`selftest` 44 项全过（新增 6 项自取回归：解析 / 核对 / 表单字段 / 跳过地址解析 / 自动入口 / 刚过时刻）。`run_checks.py` PASS（preview 配送单不受影响）。

## 更新记录（v2.8.0，2026-12-26 —— 图片↔详情检索、花材直填、自建订单价格、打印留言框）

依据资料库项目说明与 GitHub `shangpin-flower/quickorder` 排查，修复 4 项：

1. **图片与详情逻辑**：旧版 `--image` / `image` 命令把花束实拍图的 OCR 文字当整条订单消息解析，一张图常被误拆成多商品或建单失败。现改为「一张图片代表一束花」：`describe_flower_materials()` + `match_bouquet_by_image()` 以 8×8 感知哈希在商品库缩略图中检索同款，结合商品详情/规格与 OCR 花材词输出 **≤60 字简要花材说明**；`order_api.py image` / daemon `/image` 仅在 OCR 含电话+地址（订单截图）时才按整条消息建单，纯花束图只返回花材供建单或 `append` 补充。
2. **详细花材组合直填商品栏**：`parse_message()` 识别带标签（`花材：…`/`商品材料：…`）及无标签（`红玫瑰19枝+白色满天星1扎+尤加利叶2枝`）的详细组合，直接写入 `goods[].name`/`spec` 并标记 `direct_material`，`lookup_goods()` 跳过替换，避免客户指定花材被商品库通用名覆盖。
3. **自建订单价格**：`_resolve_goods_price_cents()` 按「消息价 > 商品库 SKU > 图片命中价 > 兜底价（默认 ¥20，`MYT_DEFAULT_PRICE` 可覆盖）」解析；基础单占位商品、`_order_fd.total_price`、`update_order` 总价为 0 时均按 goods 补齐，界面不再隐藏价格。
4. **客户留言写入打印留言框**：`parse_message()` 新增 `customer_message`，与客服/内部备注分流；`_order_fd` / `update_order` 把客户留言写入 `user_remark`（打印框），原话留档与内部备注仍写 `system_remark`。

**验证**：`order_api.py selftest` 38 项全过（新增 6 项 v2.8.0 回归），`run_checks.py` PASS（含真实预览与页面还原）。

## 更新记录（v2.7.1，2026-12-19 —— 建单后页面回不到 WorkBuddy 新建任务页的残留缺口修复 + 酒店类地址识别）

**缺陷**：v2.6.2 只修掉了「`_client` 为 None 时不重连」这一条。实测仍有两条路径让页面**永久停在麦芽田**：
① CDP websocket 失效但 client 对象还在（浏览器重启/标签页崩溃/网络抖动）——`page_url()` 抛异常后整个还原流程直接退出，所谓「下次运行补偿」在没有下一单时永远不会发生；
② 来源页目标丢失（内存 `_origin_url` + `.myt_origin.json` 都没了）——`return False` 直接放弃，页面留在麦芽田。
另附：地址关键词表缺「酒店/饭店/宾馆/酒楼」，「XX大酒店」类地址完全识别不出来。

**修复**：
1. `restore_origin_page()` 改为**带重试的还原流程**：连接层异常 → 丢弃旧连接并重建后重试（默认 3 轮）；导航未生效 → 同样重建重试；还原成功后重新落盘来源页，失败仍保留记录等待补偿。
2. 目标缺失兜底：`_origin_url` 与 `.myt_origin.json` 都拿不到时，用 `_wb_fallback_home_url('')` / 新增的 `_current_wb_home_url()` 取**当前安装版本**的 WorkBuddy 外壳页作为还原目标，不再放弃。
3. 新增 `_pick_page()` 选页规则：优先沿用上次驱动的 target → 其次非麦芽田标签页 → WorkBuddy 外壳页 → 第一个。旧实现固定取 `pages[0]`，多标签时会驱动到遗留的麦芽田页，还原把别的标签页带回 WorkBuddy，用户眼前的页面仍停在麦芽田。
4. daemon `_idle_restore()` 改为**三轮重试**（间隔递增），还原失败不再无人兜底。
5. 地址关键词补「酒店|饭店|宾馆|酒楼」。

**验证**：① 复现脚本实测两条缺口「修复前 ❌ 停在麦芽田 → 修复后 ✅ 回到 WorkBuddy」；② 新增 3 条回归用例（连接失效重试、目标缺失兜底、选页规则），`selftest` 32 项全过，`run_checks.py` PASS；③ 一次性连接模式与 daemon 常驻模式各跑一轮真实 preview，页面均自动回到 WorkBuddy 新建任务页。

## 更新记录（v2.7.0，2026-12-19 —— 聊天记录图片遗漏 + 解析误判修复）

**缺陷**：客户微信聊天记录里的花束实拍图没进订单，用户补发图片后还要手工补商品图；同时「收货人姓名刘女士」被解析成「士收货人」，带括号逗号的完整花束名被截成「银色圆桶包装）」。

**根因**：① 聊天记录 zip 只导出 `聊天记录.txt`，`[图片]` 没有落盘，SKILL.md 只写了「提取文本与图片」却没有可执行提取入口，执行方拿不到本地图片路径，`--image` 链路根本没有图片可传；② `attach_images_to_order` 只在 `media_images` 回读为空时才降级写商品图，后台若持久化了订单图片区，goods[].thumb 仍是默认占位图；③ 收货人启发式剥标签只剥掉「电话」留下「收货人」，再截 4 字即得「士收货人」；④ `split_segments` 把括号内的逗号当字段分隔符，商品名只剩最后一段。

**修复**：① 新增 `scripts/chat_history_images.py`，从聊天记录 zip / 解压目录提取订单图片（跳过 txt/表情 gif/过小图），SKILL.md 写入强制流程：正文有 `[图片]` 但提取 0 张时建单后立刻告知用户补图，补图走 `append --image`；② `attach_images_to_order` 无条件把首图写入 `goods[0].thumb`，并用 `_to_submit_goods` 保持单价不被清零；③ 支持无冒号「收货人姓名刘女士」，循环剥离「收货人电话」等完整标签；④ 括号内的逗号不参与分段，商品名允许 `，、` 和 60 字长规格。回归 4 项，selftest 29 项全过，`run_checks.py` PASS。

## 更新记录（v2.6.2，2026-12-18 —— 建单后页面卡在麦芽田无法弹回修复）

**缺陷**：建单完成后 WorkBuddy 标签页有时停在麦芽田建单页，回不到新任务首页。

**根因**：daemon 的 `_precheck()` 在 CDP 探活失败时把 `core._client` 重置为 `None`；随后空闲还原定时器调用 `restore_origin_page(keep_connection=True)`，旧实现开头 `if _client is None: return False` 直接放弃，且无补偿——页面永久卡在麦芽田。CLI 回退模式若 close 前连接被重置同理。

**修复**：`restore_origin_page()` 在 `_client is None` 且存在持久化来源页时，主动调用 `_client_conn()` 重建连接（`_client_conn` 自带"当前页在麦芽田则取持久化 origin"的自愈），再执行还原，形成闭环。现场复现（页面停在麦芽田 + 重置 client）验证：修复前返回 False 卡住，修复后成功弹回 WorkBuddy。新增回归 `test_restore_reconnects_when_client_none`，selftest 25 项 PASS。

## 更新记录（v2.6.1，2026-12-18 —— 送达时间区间误判修复）

**缺陷**：客户写「今天晚上6点半到7点之间都可以」，解析结果变成「今天晚上 6:30前」——`前` 字把它误标成截止时刻，核对清单会让人以为必须 18:30 前送到，与「6点半之后」的原意相反。

**修复**：`parse_message` 检测到 `X点Y分到X点Y分之间/至/-/~` 区间表达时，只取起点作为期望送达时刻且不加「前」；区间原话仍在 `original` / 备注完整留档。时间戳换算不变（晚上 6:30 → 18:30）。新增回归 `test_delivery_interval_not_marked_as_before`，selftest 24 项 PASS。

## 更新记录（v2.6.0，2026-12-18 —— 识别与建单提速 + 解析/落库修复）

**性能根因**：图片订单的 OCR 原来在 CLI 进程冷启动（每张图多付 ~5s），daemon 预热的 OCR 引擎完全用不上；改单时服务端字段 `goods_price` 被原样回传，`price` 缺失导致单价清零；图片写 `media_images` 服务端不落库。

1. **OCR 常驻化**：daemon 新增 `POST /image {path, city, dry_run}`，CLI 只传路径，OCR 在常驻进程内跑；`serve` 预热增加一次微型推理（消除 ONNX 首次推理冷启动）；`ocr_image` 对同一文件加缓存（≤32 条）。图片长边 >1600 等比缩小，关闭方向分类。实测 1.2MB / 2388px 商品图：首图 CLI wall **5.74s → 4.18s**，同图重复 **5.52s → 0.60s**；文本预演 1.48s → 1.31s。
2. **渐进式建单提速**：`create_fast` 改为先建基础单、后上传图片并增量补图，缩短拿到订单号的时间；上传失败不阻断建单。
3. **解析修复**：电话前「有电梯/顶楼」不再并入收货人；无标签整行祝福语完整留档（不再被中文逗号截断）；中文时刻「晚上八点」归一为 20:00；价格被空格切成单独一段时补扫紧邻段；「33支红玫瑰花束」按 1 束 + 规格处理，不再算成 33 件导致金额放大 33 倍。
4. **落库修复**：图片写入 `goods[].thumb`（`media_images` 服务端不保存）；`_to_submit_goods` 把服务端 `goods_price` 转成提交字段 `price`，改单不再把单价清零；`create_order` 的合计按最终 goods 计算。
5. 回归：`selftest` 23 项 PASS（新增 7 项 v2.6.0 回归），`run_checks.py` PASS；真实订单不做写入测试。

## 更新记录（v2.5.0，2026-12-18 —— 常驻服务定时重启 / 联网同步启动 / 健康检查归档）

1. **服务生命周期管理 `scripts/myt_service.py`**：
   - `service-health`：5 项健康检查（状态文件 / 进程存活 / `/ping` / `/status` / 端口一致），全过才 ok。
   - `service-sync`：与 WorkBuddy 联网状态同步——WorkBuddy 进程在运行且外网可达才拉起/维持常驻服务；离线则自动待机（停止空闲常驻进程）；在线时若常驻进程不健康立即拉起，运行时长达到 `restart_interval_hours`（默认 6h）或 `--force-restart` 时按计划优雅重启。重启前检查 `/status.busy`，建单中会等待、仍忙则跳过本轮不打断订单。
   - `service-wait` + `service-install-startup`：登录启动目录写入隐藏自启脚本，登录后等 WorkBuddy 启动并联网再同步拉起（与在线状态同步启动）。
   - `service-archive`：健康检查通过才生成归档（健康报告 md + 机器可读快照 json + 清单）。
2. **配置新增**：`restart_interval_hours` / `online_check_url` / `online_timeout_seconds` / `workbuddy_process_names` / `busy_wait_seconds` / `start_timeout_seconds`。
3. **修复页面还原回退**：`cdp.navigate` 不再把旧文档 `readyState=complete` 当成功（检查 URL + 新文档标记）；`serve` 预热后立即还原页面回 WorkBuddy（保留连接）；来源页统一存去 query 的外壳地址并自动兜底当前安装版本。
4. **运行态目录**：`~/.workbuddy/myt_service/`（`serve.log`、`health_latest.json`、`health_history.jsonl`、`service_state.json`）。
5. 详细命令与定时任务说明见 `references/auto_serve.md` 第七节。

## 修复记录（v2.3.1，2026-12-16 —— 建单图片附加修复）

**缺陷**：创建的订单不带图片（用户提供的订单截图/实拍图丢失），不可接受。

**根因（三处叠加）**：
1. 建单表单 `_order_fd()` 提交 `/order/edit/` 时**没有 `media_images` 字段**（只有改单 `update_order()` 会带），创建时图片无处可写。
2. 全链路无图片通道：`auto_handle_message` / daemon `POST /message` / `create` / `create_fast` / `append` 均不接受图片参数，daemon payload 里的图片字段被直接丢弃。
3. `image` 命令与 `myt_auto.py --image` 只把图片 OCR 成文字，**图片本身从未上传附加**；`upload_image()`（v1.2.0）能力存在但建单主流程从未调用。

**修复**：
1. **建单表单补 `media_images`**：`_order_fd()` 增加该字段（与改单一致，create/update 同一端点），创建时即写入订单图片。
2. **新增 `upload_images()` / `attach_images_to_order()`**：批量校验+上传本地图片（缺失/失败只记警告，不阻断建单）；对已建订单增量合并 `media_images`。
3. **全链路打通 `image_paths`**：`MaiyatianClient.create/create_fast/append_message`、`auto_handle_message`、daemon `/message /create_fast /create /append`、CLI `create/append/auto --image 路径`（可多次）全部支持；`Result` 新增 `image_urls` 字段。
4. **`image` OCR 命令附带原图**：OCR 建单的同时把原图本身附加到订单（不只转文字）。
5. 回归单测 4 项（media_images 字段、路径校验、序列化、API 签名），`selftest` 16 项全过。

## 修复记录（v2.3.0，2026-12-12 —— serve 模式自动建单）

1. **自动建单统一入口**：`order_api.py auto "消息"` 与 daemon `POST /message` 共用 `auto_handle_message`，语义触发四规则：电话+地址齐全 → 立即 create_fast；窗口期内后续消息 → 自动 append 到最近订单；无可写内容 → no_op 不动订单；缺字段且无会话 → 返回核对清单与缺失项提示。
2. **建单会话**：最近订单号+时间戳持久化于 `~/.workbuddy/.myt_session.json`（daemon 重启后窗口期内仍可自动补充）。
3. **配置文件**：`~/.workbuddy/.myt_daemon_config.json`（port / city / auto_create / session_window_minutes / restore_idle_seconds），serve 启动时加载，启动参数优先；首次运行自动生成默认配置。
4. **说明文档**：`references/auto_serve.md`（触发规则、配置项、HTTP API 与 curl 示例、安全设计、常见问题）。

## 修复记录（v2.2.1，2026-12-12 —— 建单后自动返回 WorkBuddy 页面）

根因（三个叠加缺陷）：① `_client_conn` 无条件把连接时的当前页记为「原页面」，标签页一旦被之前的建单留在麦芽田（daemon 常驻/脚本崩溃/还原失败），麦芽田就被误记为原页面，还原逻辑判定「无需跳转」永不回家，且该值仅存内存、进程结束即丢，无自愈；② 还原只在进程退出时执行，daemon 常驻期间页面一直停在麦芽田；③ 还原导航失败被静默吞掉且不持久化。

修复：
1. **来源页持久化自愈**：真实来源页（WorkBuddy 任务页）写入 `~/.workbuddy/.myt_origin.json`；连接时若当前页已在麦芽田域名，改用持久化记录的来源页（污染自愈）；已在来源页时清除陈旧记录。
2. **`restore_origin_page(keep_connection)`**：支持只导航不关连接；导航失败保留持久化记录，下次运行补偿还原。
3. **daemon 空闲还原**：每单完成 10 秒无新请求，自动把页面还原回 WorkBuddy（连接保持）；新请求到来取消定时器直接建单，连续订单不吃导航开销。

## 修复记录（v2.2.0，2026-12-12 —— 常驻进程连接复用）

1. **改进5：daemon 连接复用**。新增 `myt_daemon.py`：进程内持有 `MaiyatianClient` 实例与 CDP 连接，跨消息复用，每单跳过「连接浏览器 ~3s」固定成本。接口：`POST /create_fast /create /preview /append /shutdown`、`GET /ping /status`（默认端口 8765，仅监听 127.0.0.1，启动时生成随机 token 写入 `~/.workbuddy/.myt_daemon.json`，请求须携带）。
2. **CLI 自动路由**：`order_api.py serve` 启动（可 `--port`、`--no-warm`）；preview/create/append/image 自动优先走 daemon，daemon 不在线自动回退一次性连接模式；`daemon-status`/`daemon-stop` 管理；`--no-daemon` 强制本地模式。
3. **自愈**：每次请求前廉价探活（一次 `page_url` 往返），websocket 失效自动重置重连；登录态失效由 core 层自动重登；请求串行化（CDP 单 websocket）；启动时默认预热连接（`--no-warm` 关闭）。

## 修复记录（v2.1.0，2026-12-12 —— 性能与安全改写）

1. **安全：凭据移出代码**。账号密码不再硬编码于 myt_auto.py；来源改为 环境变量 → 本地凭据文件 → 缺失时明确报错。旧密码已随 v2.0 zip 外泄，**必须改密**。
2. **性能：awaitPromise 单往返**。`fetch_via_page` 由"注入 + 0.25s 轮询"改为单次 `Runtime.evaluate(awaitPromise)`，每次 API 调用省 0.3-1s；删除 `ensure_login` 的登录探针（登录态由首个真实请求校验）；`upload_image` 整串注入 base64（原 1500 字符分片需数百次 eval，大图数十秒 → 一次往返）；`lookup_goods` 页面内 `Promise.all` 一次并发查询全部商品。
3. **时序：并发与幂等**。页面请求不再共享 `window.__r*` 全局变量（并发不串数据）；建单本地指纹去重（10 分钟内同内容订单返回原订单号/拦截未知结果重试）；建单响应丢失时**绝不盲目重发**，提示人工核对后台，防重复下单。
4. **流程：渐进式建单**。`create_base_order`（电话+地址到位即建基础单，商品占位）+ `enrich_order`（商品按名称/goods_id 合并去重、同项累加数量，占位替换为真实商品）+ `update_order` 支持 `locked_fields`（`disallow_modify_fields[]` 锁定地址/电话，防覆盖）。入口：`python myt_auto.py "..." --fast`、`order_api.py create "..." --fast`、`order_api.py append <订单号> "补充消息"`；API：`MaiyatianClient.create_fast(msg)`、`.append_message(oid, msg)`。
5. 实测（南充财富天街测试单）：解析+核对 0.02s；连接+站点检查 ~3s（首次连接）；地址解析 ~0.1s；**电话+地址写入订单（基础单创建）合计 ~3.7s**；商品/备注增量补充 ~0.6s。

## 修复记录（v1.2.0，2026-12-11）

1. **实拍图填入订单**：新增 `upload_image()`（上传本地图片到 `POST /upload/image/?f=json`，表单字段 `file`，返回云端 URL）和 `update_order()`（改已建订单）。微信订单截图可直接填进对应订单的 `goods[].thumb`。实测读回 thumb 为云端 URL（后台自动加 `@!100-75` 缩略后缀）。
2. **花材说明不再拆成两个商品**：解析时识别 `商品材料/花材/材料/配置/规格` 标签，把该段并入主商品的 `spec`，不新建商品条目。回归单测已覆盖。
3. **新 API**：`MaiyatianClient.upload_image(path)`、`MaiyatianClient.update_order(id, image_path=, spec=, goods_name=, qty=)`，统一返回 `Result`，`with` 自动还原页面。

## 修复记录（v1.1.0，2026-12-10）

基于 GitHub 上游 `SeaWork-Labs/browser-automation-cdp` 核对（本地 CDP 依赖与上游逐字节一致、零 issue，缺陷均在本技能自身），修复三处：

1. **填充商品图片**：建单前 `lookup_goods()` 按商品名搜商品库，把真实 `thumb`/`goods_id`/价格写进 `goods`，订单不再显示默认占位图 `/img/default.jpg`。
2. **建单提速**：CDP 从"每条命令冷启动一个 Python 进程"改为进程内单条长连接复用；去掉建单成功后多余的整页导航。实测全流程约 3 秒（原需数十秒）。
3. **返回原任务页**：进入时记录当前标签页 URL，用 `try/finally` 保证任何退出路径都导航回进入前的页面。工作区加固浏览器无法新建标签页，故采用"用完即还"策略。

> 注意：向脚本传消息时不要整段塞入含"街/路/号/栋"等地址关键词的备注（如祝福语），否则地址启发式会误抓。祝福语等留档信息走 `system_remark`。

## 可复用 API 模块（v1.0.0，2026-12-10）

`scripts/order_api.py`：底层复用 `myt_auto.py`，对外只暴露结构化返回值（dataclass `Order`/`CheckItem`/`Result`，`.to_dict()` 可 JSON 序列化，`bool(Result)==success`），API 层不 print、不 sys.exit。

| 接口 | 输入 | 返回 | 是否碰浏览器 |
|---|---|---|---|
| `parse_message(message: str)` | 订单原文 | `dict` | 否 |
| `parse_image(path: str)` | 图片路径 | `str`（OCR 文本） | 否 |
| `analyze_image(path: str)` / `merge_image_bouquet(order_d, image_paths)` | 花束图片路径 | `dict`（简要花材说明、是否订单截图）/ 合并后的订单 | 否（检索商品库需登录态） |
| `MaiyatianClient.parse(msg)` / `.verify(order)` | 原文 / `Order` | `Order` / `list[CheckItem]` | 否 |
| `MaiyatianClient.preview(msg, city=None)` | 原文 | `Result`（不建单） | 是 |
| `MaiyatianClient.create(msg, city=None, dry_run=False)` | 原文 | `Result` | 是 |
| `MaiyatianClient.create_from_order(order, city=None)` | 结构化订单 | `Result` | 是 |
| `create_order(msg, city=None, dry_run=False)` | 原文 | `dict`（自带页面还原） | 是 |
| `MaiyatianClient.upload_image(path)` | 本地图片路径 | `Result`（`order_id`=云端URL） | 是 |
| `MaiyatianClient.update_order(id, image_path=, spec=, goods_name=, qty=)` | 订单号+可选字段 | `Result`（单一商品已修正） | 是 |

```python
from order_api import MaiyatianClient
with MaiyatianClient(city='南充') as c:   # with 保证退出还原页面
    r = c.create('庞女士，13649056133，财富天街麻爪爪，明天早上8点送过去，开业花篮1个')
    print(r.success, r.order_id, r.error)
```

**测试**：`python scripts/order_api.py selftest`（11 项纯逻辑单测）。
**一键自检**：`python scripts/run_checks.py`（自测 + preview，约 2.3 秒，`--json` 结构化输出，退出码 0 全通过）。

## 常见问题处理

- **地址解析失败/候选为空**：向用户确认地址写法（小区名+栋/单元/室），建议补充地标关键字后重跑。
- **创建接口报错**：先检查登录态（`--dry-run` 可走通前四步验证），再看报错 message 字段定位。
- **用户要修改已建订单**：告知用户在后台订单列表中编辑，脚本不做修改操作。
