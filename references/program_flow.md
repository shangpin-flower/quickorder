# quickorder 程序流程（v2.9.2 · 2026-12-26）

麦芽田同城配送自动建单。核心原则：解析 → 核对 → 定位/门店校验 → 建单，**发单留给人工**，**价格默认写 0**。

## 0. 触发与入口

| 场景 | 入口 | 说明 |
| --- | --- | --- |
| 客户文字消息（含地址+时间） | `order_api.py auto "原文"` 或 `create "原文"` | 自动触发，无需说“建单” |
| 微信聊天记录 zip（wechat-chat-history） | `scripts/chat_history_images.py <目录>` 提图 + 从正文取电话/商品 | 聊天记录里常只有图，没有文字 |
| 订单截图 | `order_api.py image <图片>` | RapidOCR 离线识别后走同一链路 |
| 到点执行 | WorkBuddy 一次性自动化 `scheduledAt` → `create` | 仅当用户说“到点建单”才建；若“晚上6点”指客户自取时间，就立即建单、删自动化 |
| 常驻 | `order_api.py serve` → HTTP 8765 / `daemon-status` / `service-health` / `service-sync` | 跨消息复用浏览器连接 |

## 1. 五步主流程（`myt_auto.py` 的 `create`）

```
【0/5】图片检索花材（--image 时）: 一张图 = 一束花
【1/5】解析订单消息                parse_message()
【2/5】与原消息逐项核对            verify()
【3/5】连接浏览器并确认站点        ensure_browser() + ensure_login()
【4/5】取目的地                    自取 → resolve_pickup_shop()
                                  配送 → resolve_address() + 城市强制南充
【4.5/5】上传订单图片              upload_image() → goods[0].thumb
【5/5】建单                        _order_fd() → POST /order/edit/?f=json
                                  （或 --fast 渐进式：先基础单再 enrich）
```

### 1.1 解析（parse_message）
- 输入归一化后按分隔符切段（括号内逗号不切，保护「（向日葵+玫瑰，银色圆桶包装）」规格）。
- 字段：收货人 / 电话（`1[3-9]\d{9}` 带边界断言） / 地址 / 门牌号 / 送达时间 / 商品 `{name, qty, price}` / 备注 / 客户留言。
- 商品规则：`名称xN`、`名称 数量 单位`、详细花材组合（≥2 个花材词 + 数量 + 连接词）→ `direct_material=True`，原文整段落商品栏并附简要花材说明；`33支红玫瑰花束` 是规格不是数量（否则 qty=33 金额放大）。
- 价格：仅消息里明确写了单价才填 `price`，其余 `None`。
- 到店自取（v2.9.0）：命中 `PICKUP_RE`（到店自取/到店提/自提/自取/来店取…）→ `fulfillment='pickup'`，无配送地址，`delivery` 解释为自提时间。
- 送达时间：`delivery_time_unix()` 换算成精确到分钟的 Unix 时间戳；「区间」取起点不加“前”；刚到点 15 分钟内视作立即（否则 18:00:05 建「晚上6点」会被推到 20:00）。

### 1.2 核对（verify）
- 逐项和原文对账：手机号、收货人、地址、门牌号、送达时间、商品名/数量、备注。
- 未写数量默认 x1，不判为未核对项。
- 自取单改为核对：取货方式 + 自提时间；电话/收货人缺省按占位处理（`客户`、门店电话）。

### 1.3 目的地
- 配送：`resolve_address()` → `/order/map/?query=…&use_gcj02=1` 取 POI，城市必须在 `--city`（默认南充 511300）否则 `定位校验失败` 直接退出。
- 自取：`resolve_pickup_shop()` → `/order/getShopsWithRec/?f=json`：
  选择优先级 `MYT_PICKUP_SHOP_ID/参数` > 消息里点名的门店 > `is_recommend` > 第一家（当前账号：门店 34998 尚品花业·西河南路277号，电话 0817-2798050，gcj02 106.073585,30.788065）。

### 1.4 建单（`_order_fd` → `_post_order_edit`）
- 提交 `POST /order/edit/?f=json`，`channel_id=other`。
- 自取单：`delivery_type=1` + `shop_id/shop_name`，地图字段用门店地址与 gcj02 坐标；缺电话用门店 `mobile` 占位，缺收货人用「客户」。配送单 `delivery_type=0` + POI 坐标。
- `goods[i].price`：`_resolve_goods_price_cents()` 只认消息明确单价，否则 **0**；`lookup_goods()` 只回填 `goods_id/thumb`，不回填价格。
- `total_price = sum(price × number)`，无兜底价（v2.9.2 起一律可为 0，后台实测接受 0 元）。
- 备注分流：客户原话/留言写 `system_remark`（跑腿不可见），`user_remark` 才打印。
- 幂等：`dedupe_check()` 10 分钟同指纹拒绝重复建单并返回原订单号；`CREATE_LOCK` 串行化。

### 1.5 图片（v2.8.0 / v2.9.1）
- `--image` 传实拍图：先上传（`http://cloud.maiyatian.com/goods/37301/…jpg`）写进 `goods[0].thumb`（`media_images` 服务端不落库）。
- `merge_image_bouquet()`：消息**已有商品**时图片只作附加图，不再拼第二件商品；商品为空时才用图片检索结果补一束花。

## 2. 渐进式建单（`--fast` / `auto` 入口）

```
auto_handle_message()
  ├─ 配送单：有电话+有地址 → create_fast（先基础单 → enrich_order 补商品/备注/图）
  ├─ 自取单：有商品/备注/留言 → create_fast
  └─ 否则：暂存，窗口期（session_window_minutes，默认 30 分钟）内后续消息自动 append
```

## 3. 已有订单改单（`update_order` / `append`）

- `locked_fields` → `disallow_modify_fields[]`，锁住地址/电话/定位防覆盖。
- 商品按名称/`goods_id` 合并去重，占位商品（代配商品）被真实商品替换。
- v2.9.2：`total_price` 一律按 goods 重算（否则商品改 0 后总价残留旧金额）。

## 4. 到店自取字段对照

| 字段 | 配送单 | 到店自取单 |
| --- | --- | --- |
| delivery_type | 0 | 1 |
| shop_id / shop_name | 0 / 空 | 门店 id / 门店名 |
| address / map_address | POI 名称地址 + 门牌 | 门店 `address_detail` |
| 经纬度 | POI | 门店 gcj02 坐标 |
| phone | 客户电话（必填） | 客户电话，缺失用门店电话 |
| real_name | 客户收货人 | 缺省「客户」 |
| delivery_time | 送达时间 | 自提时间 |

## 5. 踩坑清单（真实事故）

1. 聊天记录只有图没有文字 → 从 zip 正文取电话/商品，图走 `--image`。
2. 同一条消息标签用空格隔开会被整段吞进收货人/地址 → 一行一个「标签：值」。
3. 客户写「做好马上送」「马上送」→ 立即送达。
4. 自动化到点建单若遇到登录/图形验证码 → 原样回报报错，**不重试、不重复建单**。
5. 自测/演练污染 `scripts/order_dedupe.json`（order_id 为 123/777）→ 定期清理。
6. 自取单曾因无地址在地址解析步骤中断 → v2.9.0 改为走门店解析，`verify` 不再要求配送地址。

## 6. 命令速查

```
python order_api.py parse "原文"                 # 只解析 JSON
python order_api.py preview "原文"               # 解析+核对+地址，不建单
python order_api.py create "原文" --city 南充 --json
python order_api.py create "原文" --image "C:\…jpg" --city 南充
python order_api.py auto "原文"                  # 自动入口（含窗口期补单）
python order_api.py append <订单号> "补充消息"
python order_api.py image <图片路径>
python order_api.py selftest                     # 45 项纯逻辑回归
python run_checks.py                             # selftest + preview 全链路
```

## 7. 版本要点

- v2.6.0：价格补扫、33 支按规格、图片 thumb、改单防清零
- v2.7.x：地址解析加速、来源页还原兜底
- v2.8.0：图片花材检索/直填、自建单价格策略（已废弃）
- v2.9.0：到店自取 `delivery_type=1` + 自提门店；刚到点不推后
- v2.9.1：已有商品时图片不再追加第二件
- v2.9.2：自动进单不写价格，默认 0；改单总价按 goods 重算

## 8. 维护纪律

改代码 → `python order_api.py selftest` + `python run_checks.py` 全 PASS → 升 `SKILL.md` 版本号与更新记录 → 打包 `quickorder-vX.Y.Z.zip` → `libsync.py sync <zip> --node-id 97WBXE5GmOiAg7dzR3AJ1k` 回读校验 → 写 `D:\Claw\.workbuddy\memory\YYYY-MM-DD.md`。遇到情况当场修复、当场重传，别攒着。
