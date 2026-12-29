#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
麦芽田自动建单 —— 可复用 API 模块 (v1.0.0)

底层复用本目录 myt_auto.py（已修复图片填充 / 性能 / 页面还原三个缺陷），
本模块只做一层干净的封装：输入 -> 结构化返回值，不在 API 层 print 或 sys.exit。

=====================================================================
对外接口
=====================================================================
1) 纯函数（不碰浏览器，可离线单测）
   parse_message(message: str) -> dict
   parse_image(image_path: str) -> str            # OCR，需 rapidocr_onnxruntime

2) 类 MaiyatianClient（需浏览器 + 麦芽田登录态）
   __init__(city='南充', account=None, password=None, quiet=True)
   parse(message)        -> Order                 # 纯解析
   parse_image(path)     -> str                   # 纯 OCR
   verify(order)         -> list[CheckItem]       # 纯核对
   preview(message, city=None) -> Result          # 解析+核对+地址解析，不建单
   create(message, city=None, dry_run=False) -> Result
   create_from_order(order: dict|Order, city=None) -> Result
   close()                                        # 还原进入前的页面（必须调用）
   with MaiyatianClient() as c: ...               # 推荐：自动 close

3) 便捷函数（一次性调用，内部自带 with，自动还原页面）
   create_order(message, city=None, dry_run=False) -> dict

4) Result / Order / CheckItem 均为 dataclass，.to_dict() 转 JSON 友好 dict。
   Result 关键字段：success, order_id, order, checks, all_ok, poi,
   address_info, goods, dry_run, error, logs。bool(result) == success。

=====================================================================
调用示例
=====================================================================
python 代码:
    from order_api import MaiyatianClient
    with MaiyatianClient(city='南充') as c:
        r = c.create('庞女士，13649056133，财富天街麻爪爪，明天早上8点送过去，开业花篮1个')
        if r.success:
            print(r.order_id)
        else:
            print(r.error)

命令行:
    python order_api.py parse "庞女士，13649056133，财富天街麻爪爪，明天早上8点送过去，开业花篮1个"
    python order_api.py preview "同上"
    python order_api.py create "同上" --dry-run
    python order_api.py create "同上" --json
    python order_api.py create --file msg.txt
    python order_api.py image order.png --dry-run
    python order_api.py selftest
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Union

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import myt_auto as core  # noqa: E402

__version__ = '1.2.1'   # v2.9.2：自动进单不写价格（默认 0，仅消息明确报价才填）


# ============================ 数据结构 ============================
@dataclass
class CheckItem:
    """逐项核对结果。"""
    item: str
    ok: bool
    detail: str = ''


@dataclass
class Order:
    """解析后的订单结构。字段与 myt_auto.parse_message 输出一致。"""
    receiver: str = ''
    phone: str = ''
    booker: str = ''
    address: str = ''
    door: str = ''
    delivery: str = ''
    store: str = '其他'
    products: List[Dict[str, Any]] = field(default_factory=list)
    remark: str = ''
    customer_message: str = ''
    fulfillment: str = ''   # v2.9.0：'pickup' = 客户到店自取（免配送地址）
    original: str = ''

    @classmethod
    def from_core(cls, d: Dict[str, Any]) -> 'Order':
        keys = cls.__dataclass_fields__
        return cls(**{k: d.get(k) for k in keys if k in d})

    def to_core(self) -> Dict[str, Any]:
        return asdict(self)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Result:
    """所有建单/预检操作的统一返回值。"""
    success: bool
    action: str = ''
    order_id: Optional[str] = None
    city: str = ''
    order: Optional[Dict[str, Any]] = None
    checks: List[Dict[str, Any]] = field(default_factory=list)
    all_ok: bool = True
    poi: Optional[Dict[str, Any]] = None
    address_info: str = ''
    dry_run: bool = False
    goods: List[Dict[str, Any]] = field(default_factory=list)
    image_urls: List[str] = field(default_factory=list)   # v2.3.1：已附加到订单的云端图片 URL
    image_analysis: Optional[Dict[str, Any]] = None       # v2.8.0：图片检索花材简要说明
    error: Optional[str] = None
    logs: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def __bool__(self) -> bool:
        return self.success


# ============================ 纯函数 ============================
def parse_message(message: str) -> dict:
    """解析订单文本，纯函数，不碰浏览器。

    参数: message - 订单原文
    返回: dict(receiver, phone, booker, address, door, delivery,
               store, products, remark, original)
    """
    if not message or not str(message).strip():
        raise ValueError('订单消息不能为空')
    return core.parse_message(str(message))


def parse_image(image_path: str) -> str:
    """OCR 识别图片中的订单文字，纯函数（需 rapidocr_onnxruntime）。

    参数: image_path - 本地图片路径
    返回: 识别出的文本
    """
    return core.ocr_image(image_path)


def analyze_image(image_path: str, catalog=None, thumb_loader=None) -> dict:
    """v2.8.0：一张图片代表一束花，通过图片检索花材并给出简要说明。

    返回 dict(ocr_text, bouquet, materials, match_name, match_score,
              is_order_screenshot)。is_order_screenshot 表示 OCR 里含电话+地址，
            可当整条订单消息建单；纯花束实拍图只能作为商品补充。
    """
    text = core.ocr_image(image_path)
    bouquet = core.match_bouquet_by_image(image_path, catalog=catalog, thumb_loader=thumb_loader)
    try:
        parsed = core.parse_message(text) if text.strip() else {}
        is_order = bool(parsed.get('phone') and parsed.get('address'))
    except Exception:
        is_order = False
    return {
        'ocr_text': text, 'bouquet': bouquet,
        'materials': bouquet.get('materials', ''),
        'match_name': bouquet.get('match_name', ''),
        'match_score': bouquet.get('match_score', 0.0),
        'is_order_screenshot': is_order,
    }


def merge_image_bouquet(order_d: Dict[str, Any], image_paths: Optional[List[str]],
                        catalog=None, thumb_loader=None) -> Dict[str, Any]:
    """v2.8.0：把图片检索到的花材简要说明写入订单商品栏（1 张图 = 1 束花）。
    客户已提供详细花材组合时不覆盖。
    v2.9.1：消息已写明商品（如「手提水果花篮」）时，图片只作为订单实拍图附加
    （写入 media_images / goods[0].thumb），不再额外追加一条图片商品。"""
    if not image_paths:
        return order_d
    existing = order_d.get('products') or []
    if any(p.get('direct_material') for p in existing):
        return order_d
    if existing:
        return order_d
    bouquets = [core.match_bouquet_by_image(p, catalog=catalog, thumb_loader=thumb_loader)
                for p in image_paths[:1]]  # 一张主图代表一束花，避免多图被拆成多商品
    if bouquets:
        order_d['products'] = bouquets
    return order_d


def _checks_to_dataclass(order_d: Dict[str, Any]) -> List[CheckItem]:
    return [CheckItem(item=i, ok=bool(ok), detail=str(d))
            for i, ok, d in core.verify(order_d)]


# ============================ 客户端类 ============================
class MaiyatianClient:
    """麦芽田建单客户端。

    参数:
        city: 定位城市，默认 '南充'（当前仅支持南充 511300）
        account/password: 可选，覆盖环境变量 MYT_ACCOUNT / MYT_PASSWORD
        quiet: True 时吞掉底层 print（仍存入 result.logs / self.logs）

    注意: 浏览器只有一个标签页且被加固无法新建，建单会临时占用该页，
          结束必须调用 close()；推荐用 with 语句保证页面还原。
    """

    def __init__(self, city: str = '南充', account: Optional[str] = None,
                 password: Optional[str] = None, quiet: bool = True):
        self.city = city or '南充'
        self.quiet = quiet
        self.logs: List[str] = []
        self._closed = False
        if account:
            core.ACCOUNT = account
        if password:
            core.PASSWORD = password

    # ---- 内部：捕获底层 print，转成结构化日志 ----
    def _call(self, fn, *args, **kwargs):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ret = fn(*args, **kwargs)
        lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
        self.logs.extend(lines)
        if not self.quiet:
            for ln in lines:
                print(ln)
        return ret

    # ---- 纯操作 ----
    def parse(self, message: str) -> Order:
        """纯解析 -> Order。"""
        return Order.from_core(parse_message(message))

    def parse_image(self, image_path: str) -> str:
        """纯 OCR -> 文本。"""
        return self._call(core.ocr_image, image_path)

    def analyze_image(self, image_path: str) -> dict:
        """v2.8.0：图片检索花材简要说明（一张图片代表一束花）。"""
        return analyze_image(image_path)

    def verify(self, order: Union[Order, Dict[str, Any]]) -> List[CheckItem]:
        """纯核对 -> list[CheckItem]。"""
        d = order.to_core() if isinstance(order, Order) else dict(order)
        return _checks_to_dataclass(d)

    # ---- 需浏览器的操作 ----
    def preview(self, message: str, city: Optional[str] = None) -> Result:
        """解析 + 核对 + 地址解析，不建单。用于发单前核对。"""
        return self.create(message, city=city, dry_run=True)

    def create(self, message: str, city: Optional[str] = None,
               dry_run: bool = False, image_paths: Optional[List[str]] = None) -> Result:
        """完整建单流程。

        参数:
            message: 订单原文
            city: 覆盖实例 city
            dry_run: True 只核对不建单
            image_paths: 本地图片路径列表，随订单一并附加（v2.3.1）
        返回: Result（见模块文档）
        """
        city = city or self.city
        try:
            order_d = parse_message(message)
            merge_image_bouquet(order_d, image_paths)
            checks = _checks_to_dataclass(order_d)
            all_ok = all(c.ok for c in checks)

            self._call(core.ensure_browser)
            login_ok = self._call(core.ensure_login)
            if not login_ok:
                return Result(success=False, action='create', city=city,
                              order=order_d,
                              checks=[asdict(c) for c in checks], all_ok=all_ok,
                              dry_run=dry_run, error='麦芽田登录失败或需图形验证码',
                              logs=list(self.logs))

            poi, info, dest_err = self._resolve_dest(order_d, city)
            if dest_err:
                return Result(success=False, action='create', city=city,
                              order=order_d, poi=poi,
                              checks=[asdict(c) for c in checks], all_ok=all_ok,
                              address_info=str(info), dry_run=dry_run,
                              error=dest_err,
                              logs=list(self.logs))

            if dry_run:
                return Result(success=True, action='preview', city=city,
                              order=order_d, poi=poi, address_info=str(info),
                              checks=[asdict(c) for c in checks], all_ok=all_ok,
                              dry_run=True, logs=list(self.logs))

            # v2.3.1：先上传图片拿到云端 URL，随创建请求写入 media_images；
            # 上传失败只记警告不阻断建单（可事后 append 补图）
            image_urls: List[str] = []
            if image_paths:
                image_urls, warns = self._call(core.upload_images, image_paths)
                self.logs.extend(warns)

            oid, msg = self._call(core.create_order, order_d, poi, image_urls=image_urls)
            if not oid:
                return Result(success=False, action='create', city=city,
                              order=order_d, poi=poi, address_info=str(info),
                              checks=[asdict(c) for c in checks], all_ok=all_ok,
                              error='建单失败：' + str(msg), logs=list(self.logs))

            goods = [dict(p) for p in order_d.get('products', [])]
            return Result(success=True, action='create', order_id=str(oid),
                          city=city, order=order_d, poi=poi,
                          address_info=str(info),
                          checks=[asdict(c) for c in checks], all_ok=all_ok,
                          goods=goods, image_urls=image_urls, logs=list(self.logs))
        except Exception as e:  # noqa: BLE001 - API 层统一转成结构化错误
            return Result(success=False, action='create', city=city,
                          dry_run=dry_run,
                          error='%s: %s' % (type(e).__name__, e),
                          logs=list(self.logs))

    def _resolve_dest(self, order_d: Dict[str, Any], city: str):
        """v2.9.0：解析目的地 —— 配送单解析收货地址 POI；到店自取单选门店。

        返回 (poi_or_shop, info, error)。error 为空表示成功。"""
        if order_d.get('fulfillment') == 'pickup':
            shop, info = self._call(core.resolve_pickup_shop, order_d)
            if not shop:
                return None, str(info), '自提门店获取失败：' + str(info)
            return shop, str(info), None
        poi, info = self._call(core.resolve_address, order_d, city)
        if not poi:
            return None, str(info), '地址解析失败：' + str(info)
        if city not in (poi.get('city') or ''):
            return poi, str(info), '定位校验失败：%s 不在 %s 区域' % (poi.get('city'), city)
        return poi, str(info), None

    def create_fast(self, message: str, city: Optional[str] = None,
                    image_paths: Optional[List[str]] = None) -> Result:
        """改进4：渐进式建单。电话+地址到位立即建基础单（商品占位「代配商品」），
        随后增量补充真实商品/备注。基础单创建失败立即返回；补充失败不回滚（返回基础单号）。
        v2.3.1：image_paths 随基础单一并写入 media_images。"""
        city = city or self.city
        try:
            order_d = parse_message(message)
            merge_image_bouquet(order_d, image_paths)
            checks = _checks_to_dataclass(order_d)
            all_ok = all(c.ok for c in checks)
            if order_d.get('fulfillment') != 'pickup' and (
                    not order_d.get('phone') or not order_d.get('address')):
                return Result(success=False, action='create_fast', city=city,
                              order=order_d, checks=[asdict(c) for c in checks],
                              all_ok=all_ok, error='电话或地址缺失，不满足渐进式建单条件',
                              logs=list(self.logs))

            self._call(core.ensure_browser)
            login_ok = self._call(core.ensure_login)
            if not login_ok:
                return Result(success=False, action='create_fast', city=city,
                              order=order_d, checks=[asdict(c) for c in checks],
                              all_ok=all_ok, error='麦芽田登录失败或需图形验证码',
                              logs=list(self.logs))

            poi, info, dest_err = self._resolve_dest(order_d, city)
            if dest_err:
                return Result(success=False, action='create_fast', city=city,
                              order=order_d, poi=poi, address_info=str(info),
                              checks=[asdict(c) for c in checks], all_ok=all_ok,
                              error=dest_err, logs=list(self.logs))

            # v2.6.0：基础单先行，图片上传后移到补全阶段，缩短拿到订单号的时间
            image_urls: List[str] = []
            oid, msg = self._call(core.create_base_order, order_d, poi)
            if not oid:
                return Result(success=False, action='create_fast', city=city,
                              order=order_d, poi=poi, address_info=str(info),
                              checks=[asdict(c) for c in checks], all_ok=all_ok,
                              error='基础单创建失败：' + str(msg), logs=list(self.logs))
            phase_logs = ['基础单已创建：订单号 %s（%s）' % (oid, msg)]

            if '重复请求' in str(msg):
                # 幂等命中：原单已是完整单，跳过增量补充，避免同项商品数量被重复累加
                phase_logs.append('重复请求命中原单，跳过增量补充（避免商品数量重复累加）')
                return Result(success=True, action='create_fast', order_id=str(oid),
                              city=city, order=order_d, poi=poi, address_info=str(info),
                              checks=[asdict(c) for c in checks], all_ok=all_ok,
                              goods=[dict(p) for p in order_d.get('products', [])],
                              image_urls=image_urls, logs=list(self.logs) + phase_logs)

            # 图片上传不阻断基础单；失败只记警告，图片可事后补
            if image_paths:
                image_urls, warns = self._call(core.upload_images, image_paths)
                self.logs.extend(warns)
            ok, msg2, goods = self._call(core.enrich_order, oid, order_d,
                                         image_urls=image_urls)
            if not ok:
                phase_logs.append('商品/备注补充失败（基础单 %s 已保留）：%s' % (oid, msg2))
            else:
                phase_logs.append('商品/备注已增量补充：%d 项商品' % len(goods))

            return Result(success=bool(oid), action='create_fast', order_id=str(oid),
                          city=city, order=order_d, poi=poi, address_info=str(info),
                          checks=[asdict(c) for c in checks], all_ok=all_ok,
                          goods=[dict(p) for p in order_d.get('products', [])],
                          image_urls=image_urls,
                          logs=list(self.logs) + phase_logs)
        except Exception as e:  # noqa: BLE001 - API 层统一转成结构化错误
            return Result(success=False, action='create_fast', city=city,
                          error='%s: %s' % (type(e).__name__, e), logs=list(self.logs))

    def append_message(self, order_id, message: str,
                       city: Optional[str] = None,
                       image_paths: Optional[List[str]] = None) -> Result:
        """改进4：向已建订单增量补充后续消息（商品按名称/goods_id 合并去重、
        同项累加数量；地址/电话等基础字段锁定不覆盖）。
        v2.3.1：image_paths 上传后附加到订单 media_images，失败则整次操作判失败。"""
        try:
            self._call(core.ensure_browser)
            self._call(core.ensure_login)
            order_d = parse_message(message)
            merge_image_bouquet(order_d, image_paths)
            ok, msg, goods = self._call(core.enrich_order, str(order_id), order_d,
                                        image_urls=None)
            image_urls: List[str] = []
            if image_paths:
                ok2, msg2, image_urls = self._call(core.attach_images_to_order,
                                                   str(order_id), image_paths)
                if not ok2:
                    return Result(success=False, action='append_message',
                                  order_id=str(order_id), order=order_d, goods=goods,
                                  image_urls=image_urls,
                                  error='增量补充%s，但图片附加失败：%s'
                                        % ('成功' if ok else '失败', msg2),
                                  logs=list(self.logs))
            if not ok:
                return Result(success=False, action='append_message',
                              order_id=str(order_id), order=order_d,
                              error='增量补充失败：' + str(msg), logs=list(self.logs))
            return Result(success=True, action='append_message', order_id=str(order_id),
                          city=city or self.city, order=order_d, goods=goods,
                          image_urls=image_urls, logs=list(self.logs))
        except Exception as e:  # noqa: BLE001
            return Result(success=False, action='append_message',
                          order_id=str(order_id),
                          error='%s: %s' % (type(e).__name__, e), logs=list(self.logs))

    def create_from_order(self, order: Union[Order, Dict[str, Any]],
                          city: Optional[str] = None) -> Result:
        """从已解析的结构化订单 direct 建单（跳过文本解析）。

        用于上游系统已把字段拆好的场景。order 至少要有 address/phone；
        products 元素可为 str 或 dict(name, qty, price)。
        """
        d = order.to_core() if isinstance(order, Order) else dict(order)
        prods = []
        for p in d.get('products') or []:
            if isinstance(p, str):
                prods.append({'name': p, 'qty': '1', 'price': None})
            else:
                prods.append({'name': p.get('name', ''),
                              'qty': str(p.get('qty', '1')),
                              'price': p.get('price')})
        d['products'] = prods
        d.setdefault('original', json.dumps(d, ensure_ascii=False))
        for k in ('receiver', 'phone', 'booker', 'address', 'door',
                  'delivery', 'store', 'remark', 'fulfillment'):
            d.setdefault(k, '' if k != 'store' else '其他')
        d.setdefault('delivery', d.get('delivery') or '立即送达')

        city = city or self.city
        try:
            self._call(core.ensure_browser)
            login_ok = self._call(core.ensure_login)
            if not login_ok:
                return Result(success=False, action='create', city=city, order=d,
                              error='麦芽田登录失败或需图形验证码', logs=list(self.logs))
            poi, info, dest_err = self._resolve_dest(d, city)
            if dest_err:
                return Result(success=False, action='create', city=city, order=d,
                              poi=poi, address_info=str(info),
                              error=dest_err, logs=list(self.logs))
            oid, msg = self._call(core.create_order, d, poi)
            if not oid:
                return Result(success=False, action='create', city=city, order=d,
                              poi=poi, error='建单失败：' + str(msg), logs=list(self.logs))
            return Result(success=True, action='create', order_id=str(oid),
                          city=city, order=d, poi=poi,
                          goods=[dict(p) for p in d.get('products', [])],
                          logs=list(self.logs))
        except Exception as e:  # noqa: BLE001
            return Result(success=False, action='create', city=city, order=d,
                          error='%s: %s' % (type(e).__name__, e), logs=list(self.logs))

    # ---- 订单图片与改单（v1.2.0） ----
    def upload_image(self, image_path: str) -> Result:
        """把本地图片上传到麦芽田，成功时 Result.order_id 为云端图片 URL。"""
        try:
            self._call(core.ensure_browser)
            self._call(core.ensure_login)
            url, err = self._call(core.upload_image, image_path)
            if err:
                return Result(success=False, action='upload_image', error=str(err), logs=list(self.logs))
            return Result(success=True, action='upload_image', order_id=url,
                          goods=[{'url': url}], logs=list(self.logs))
        except Exception as e:  # noqa: BLE001
            return Result(success=False, action='upload_image',
                          error='%s: %s' % (type(e).__name__, e), logs=list(self.logs))

    def update_order(self, order_id, image_path=None, spec=None,
                     goods_name=None, qty=None) -> Result:
        """修改已建订单：图片填入 goods[].thumb，可改商品名/规格/数量。
        单一商品语义：始终只保留第一条商品，不新增条目。"""
        try:
            self._call(core.ensure_browser)
            self._call(core.ensure_login)
            oid = str(order_id)
            detail, err = self._call(core.fetch_order_detail, oid)
            if err:
                return Result(success=False, action='update_order', error=str(err), logs=list(self.logs))
            url = None
            if image_path:
                url, err = self._call(core.upload_image, image_path)
                if err:
                    return Result(success=False, action='update_order', error='图片上传失败:' + str(err), logs=list(self.logs))
            goods = list(detail.get('goods') or [])
            if goods:
                g = goods[0]
            else:
                g = {'id': 0, 'goods_id': 0, 'goods_name': '代配商品', 'number': 1, 'price': 0}
            if goods_name: g['goods_name'] = goods_name
            if spec: g['spec'] = spec
            if qty: g['number'] = str(qty)
            if url: g['thumb'] = url
            goods = [g]   # 单一商品
            ok, msg = self._call(core.update_order, oid, image_urls=[url] if url else None, goods=goods)
            if not ok:
                return Result(success=False, action='update_order', error=str(msg), logs=list(self.logs))
            return Result(success=True, action='update_order', order_id=oid,
                          goods=goods, logs=list(self.logs))
        except Exception as e:  # noqa: BLE001
            return Result(success=False, action='update_order',
                          error='%s: %s' % (type(e).__name__, e), logs=list(self.logs))

    # ---- 生命周期 ----
    def close(self) -> None:
        """还原进入脚本前的页面（WorkBuddy 任务页），释放 CDP 连接。"""
        if self._closed:
            return
        try:
            self._call(core.restore_origin_page)
        except Exception:  # noqa: BLE001
            pass
        self._closed = True

    def __enter__(self) -> 'MaiyatianClient':
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False


# ============================ 便捷函数 ============================
def create_order(message: str, city: Optional[str] = None,
                 dry_run: bool = False) -> dict:
    """一次性建单，内部自带 with，自动还原页面。

    返回: Result.to_dict()
    """
    with MaiyatianClient(city=city or '南充') as c:
        return c.create(message, city=city, dry_run=dry_run).to_dict()


# ============================ 自动建单（serve 模式核心，v2.3.0） ============================
# 触发方式：daemon 启动后，每条微信消息经 POST /message（或 CLI auto 命令）
# 进入 auto_handle_message，按语义自动分流：
#   1. 识别到 电话+地址  -> 立即渐进式建单（auto_create=false 时仅核对不建单）
#   2. 窗口期内缺电话/地址的后续消息 -> 自动增量补充到最近建的单
#   3. 无可写内容 -> 不动订单，返回 no_op
#   4. 缺字段且无会话 -> 返回核对清单与缺失项提示，不建单

DAEMON_CONFIG_FILE = os.path.join(os.path.expanduser('~'), '.workbuddy', '.myt_daemon_config.json')
AUTO_SESSION_FILE = os.path.join(os.path.expanduser('~'), '.workbuddy', '.myt_session.json')

DEFAULT_CONFIG: Dict[str, Any] = {
    'port': 8765,                   # serve 监听端口
    'city': '南充',                 # 定位城市
    'auto_create': True,            # 识别到电话+地址是否自动建单（false=仅核对）
    'session_window_minutes': 30,   # 建单会话窗口：期间后续消息自动补充到最近订单
    'restore_idle_seconds': 10,     # 建单后空闲多少秒把页面还原回 WorkBuddy
    # ---- v2.5.0 常驻服务运维（myt_service.py） ----
    'restart_interval_hours': 6,    # 按计划自动重启间隔（小时）；0=不按间隔重启
    'online_check_url': 'https://www.workbuddy.cn',  # 联网探测地址
    'online_timeout_seconds': 4,    # 联网探测超时（秒）
    'workbuddy_process_names': ['WorkBuddy-app.exe', 'WorkBuddy.exe'],
    'busy_wait_seconds': 25,        # 重启前等待建单完成的最长秒数（忙则跳过本轮）
    'start_timeout_seconds': 30,    # 拉起后等待健康就绪的最长秒数
}


def load_config() -> Dict[str, Any]:
    """读取 daemon 配置文件（不存在/缺项用默认值）。"""
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(DAEMON_CONFIG_FILE, encoding='utf-8') as f:
            user = json.load(f)
        for k, v in (user or {}).items():
            if k in cfg:
                cfg[k] = v
    except Exception:
        pass
    return cfg


def write_default_config(path: Optional[str] = None, overwrite: bool = False) -> str:
    """生成带注释的默认配置文件（已存在且 overwrite=False 时跳过）。"""
    path = path or DAEMON_CONFIG_FILE
    if os.path.exists(path) and not overwrite:
        return path
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({
            '_comment': 'quickorder serve 自动建单配置；删除本文件即恢复默认值',
            'port': DEFAULT_CONFIG['port'],
            'city': DEFAULT_CONFIG['city'],
            'auto_create': DEFAULT_CONFIG['auto_create'],
            'session_window_minutes': DEFAULT_CONFIG['session_window_minutes'],
            'restore_idle_seconds': DEFAULT_CONFIG['restore_idle_seconds'],
            'restart_interval_hours': DEFAULT_CONFIG['restart_interval_hours'],
            'online_check_url': DEFAULT_CONFIG['online_check_url'],
            'online_timeout_seconds': DEFAULT_CONFIG['online_timeout_seconds'],
            'workbuddy_process_names': DEFAULT_CONFIG['workbuddy_process_names'],
            'busy_wait_seconds': DEFAULT_CONFIG['busy_wait_seconds'],
            'start_timeout_seconds': DEFAULT_CONFIG['start_timeout_seconds'],
        }, f, ensure_ascii=False, indent=2)
    return path


def _session_load() -> Dict[str, Any]:
    try:
        with open(AUTO_SESSION_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {'order_id': None, 'ts': 0}


def _session_save(order_id: str) -> None:
    d = os.path.dirname(AUTO_SESSION_FILE)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(AUTO_SESSION_FILE, 'w', encoding='utf-8') as f:
        json.dump({'order_id': str(order_id), 'ts': time.time()}, f)


def auto_handle_message(message: str, city: Optional[str] = None,
                        client: Optional['MaiyatianClient'] = None,
                        cfg: Optional[Dict[str, Any]] = None,
                        image_paths: Optional[List[str]] = None) -> Dict[str, Any]:
    """自动建单统一入口（daemon /message 与 CLI auto 共用）。返回结构化 dict，
    额外带 action_taken 字段说明实际执行的动作。
    v2.3.1：image_paths 为消息附带图片（截图/实拍），建单或补充时一并附加到订单。"""
    cfg = cfg or load_config()
    city = city or cfg.get('city') or '南充'
    own = client is None
    c = client if client is not None else MaiyatianClient(city=city)
    try:
        order_d = parse_message(message)
        checks = [asdict(x) for x in _checks_to_dataclass(order_d)]
        all_ok = all(ch['ok'] for ch in checks)
        has_phone, has_addr = bool(order_d.get('phone')), bool(order_d.get('address'))
        has_content = bool(order_d.get('products') or order_d.get('remark')
                           or order_d.get('customer_message') or order_d.get('door')
                           or image_paths)  # v2.8.0：纯花束图片也可补充到会话窗口内订单

        # 规则 1：配送单 电话+地址齐全 -> 自动建单；到店自取单识别到商品/备注即建单
        is_pickup = order_d.get('fulfillment') == 'pickup'
        if (has_phone and has_addr) or (is_pickup and (
                order_d.get('products') or order_d.get('remark')
                or order_d.get('customer_message'))):
            if not cfg.get('auto_create', True):
                d = c.preview(message, city=city).to_dict()
                d['action_taken'] = 'preview（auto_create=false：仅核对，不建单）'
                return d
            r = c.create_fast(message, city=city, image_paths=image_paths)
            d = r.to_dict()
            if r.success and r.order_id:
                _session_save(r.order_id)
                d['action_taken'] = 'create_fast（识别到%s，已自动建单%s；窗口期内后续消息将自动补充到该单）' % (
                    '到店自取' if is_pickup else '电话+地址',
                    '，已附加 %d 张图片' % len(r.image_urls) if r.image_urls else '')
            else:
                d['action_taken'] = 'create_fast'
            return d

        # 规则 2：窗口期内自动补充到最近订单
        sess = _session_load()
        oid = sess.get('order_id')
        window = float(cfg.get('session_window_minutes', 30)) * 60
        if oid and (time.time() - float(sess.get('ts') or 0)) <= window:
            if not has_content:
                return {'success': False, 'action': 'message', 'action_taken': 'no_op',
                        'order_id': str(oid), 'order': order_d, 'checks': checks,
                        'all_ok': all_ok,
                        'error': '消息未识别到可写入内容（无商品/备注/门牌），订单 %s 未修改' % oid}
            r = c.append_message(oid, message, city=city, image_paths=image_paths)
            d = r.to_dict()
            d['action_taken'] = 'append（会话窗口期内，自动补充到订单 %s%s）' % (
                oid, '，已附加 %d 张图片' % len(r.image_urls) if r.image_urls else '')
            return d

        # 规则 4：不满足自动建单条件
        missing = '、'.join(t for t, ok in (('电话', has_phone), ('地址', has_addr)) if not ok)
        return {'success': False, 'action': 'message', 'action_taken': 'rejected',
                'order': order_d, 'checks': checks, 'all_ok': all_ok,
                'error': '自动建单条件不满足：消息缺少%s，且没有窗口期内的建单会话可补充。'
                         '请补齐电话+地址后重新发送，或直接调用 create 命令指定订单' % missing}
    finally:
        if own:
            c.close()


# ============================ 常驻进程（daemon）客户端 ============================
# 改进5：daemon 进程内持有 MaiyatianClient 与 CDP 连接，跨消息复用，
# 每单跳过「连接浏览器 ~3s」的固定成本。CLI 的 preview/create/append/image
# 自动优先走 daemon；daemon 不在线则回退一次性连接模式（功能不变）。

DAEMON_STATE_FILE = os.path.join(os.path.expanduser('~'), '.workbuddy', '.myt_daemon.json')


def _daemon_state() -> Optional[Dict[str, Any]]:
    try:
        with open(DAEMON_STATE_FILE, encoding='utf-8') as f:
            st = json.load(f)
        return st if st.get('port') and st.get('token') else None
    except Exception:
        return None


def _daemon_ping(timeout: float = 0.8) -> Optional[Dict[str, Any]]:
    st = _daemon_state()
    if not st:
        return None
    try:
        req = urllib.request.Request(
            'http://127.0.0.1:%d/ping' % st['port'],
            headers={'X-Token': st.get('token', '')})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except Exception:
        return None


def _daemon_post(path: str, payload: Dict[str, Any],
                 timeout: float = 180) -> Dict[str, Any]:
    st = _daemon_state()
    if not st:
        raise RuntimeError('daemon 状态文件不存在')
    body = json.dumps({'token': st.get('token', ''), **payload}).encode('utf-8')
    req = urllib.request.Request(
        'http://127.0.0.1:%d/%s' % (st['port'], path), data=body,
        headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _try_daemon(args, msg: str) -> Optional[int]:
    """daemon 在线则经由它执行当前命令，返回退出码；不在线返回 None（回退本地）。"""
    if getattr(args, 'no_daemon', False) or _daemon_ping() is None:
        return None
    city = getattr(args, 'city', None)
    if args.cmd == 'image':
        # v2.6.0：OCR 挪进常驻进程（引擎预热常驻），CLI 只传路径。
        # 旧实现在 CLI 进程冷启动 RapidOCR，每张图额外付 ~5s。
        payload: Dict[str, Any] = {'path': args.path, 'city': city}
        action = 'image'
    else:
        payload = {'message': msg, 'city': city}
        action = args.cmd
        if args.cmd == 'append':
            payload = {'order_id': args.order_id, 'message': msg, 'city': city}
        if getattr(args, 'image', None):
            payload['image_paths'] = args.image
    # v2.5.1 修复：原判断只对 create 生效，`image --dry-run` 走 daemon 时丢弃 dry_run → 真建单
    if getattr(args, 'dry_run', False):
        payload['dry_run'] = True
    try:
        resp = _daemon_post(action, payload)
    except Exception as e:  # noqa: BLE001 - daemon 异常时回退本地执行
        print('[warn] daemon 调用失败（%s: %s），回退一次性连接模式'
              % (type(e).__name__, e))
        return None
    d = resp.get('result') or {}
    if d.get('ocr_text'):
        d.setdefault('logs', []).append('OCR 识别：' + str(d['ocr_text'])[:160].replace('\n', ' / '))
    r = Result(**{k: d.get(k) for k in Result.__dataclass_fields__})
    _print_result(r, getattr(args, 'json', False))
    print('  ⚡ daemon 连接复用，本请求耗时 %.2fs（省去 ~3s 连接成本）'
          % resp.get('elapsed', -1))
    return 0 if r.success else 1


# ============================ CLI ============================
def _print_result(r: Result, as_json: bool) -> None:
    if as_json:
        print(json.dumps(r.to_dict(), ensure_ascii=False, indent=2))
        return
    print('=' * 52)
    if r.dry_run:
        print('【预检】%s — %s' % ('通过' if r.success else '失败', r.city))
    else:
        print('【建单】%s' % ('成功' if r.success else '失败'))
    if r.image_analysis:
        ia = r.image_analysis
        print('  图片检索花材简要说明：%s' % (ia.get('materials') or '未命中具体花材'))
        if ia.get('match_name'):
            print('  匹配商品：%s（相似度 %.1f%%）' % (ia['match_name'], float(ia.get('match_score') or 0) * 100))
    if r.order:
        o = r.order
        print('  收货人：%s  电话：%s' % (o.get('receiver'), o.get('phone')))
        print('  地址：%s  送达：%s' % (o.get('address'), o.get('delivery')))
        if o.get('customer_message'):
            print('  客户留言(打印)：%s' % o['customer_message'])
    for c in r.checks:
        print('  %s %s — %s' % ('OK ' if c['ok'] else '?? ', c['item'], c['detail']))
    if r.poi:
        if (r.order or {}).get('fulfillment') == 'pickup':
            print('  自提门店：%s（%s）' % (r.poi.get('title'), r.poi.get('address_detail')))
        else:
            print('  定位：%s | %s %s' % (r.poi.get('city'), r.poi.get('name'), r.poi.get('address')))
    if r.goods:
        for g in r.goods:
            print('  商品：%s x%s  图：%s' % (
                g.get('name'), g.get('qty'), (g.get('thumb') or '无')[:60]))
    if r.image_urls:
        print('  订单图片：%d 张已附加' % len(r.image_urls))
    if r.order_id:
        print('  订单号：%s' % r.order_id)
    if r.error:
        print('  错误：%s' % r.error)
    print('=' * 52)


def _print_auto(d: Dict[str, Any], as_json: bool) -> None:
    """打印 auto_handle_message 的结构化结果（含 action_taken）。"""
    if as_json:
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return
    print('=' * 52)
    print('【自动建单】%s' % (d.get('action_taken') or d.get('action') or ''))
    o = d.get('order') or {}
    if o:
        print('  收货人：%s  电话：%s' % (o.get('receiver') or '未识别', o.get('phone') or '未识别'))
        if o.get('fulfillment') == 'pickup':
            print('  取货方式：到店自取  自提时间：%s' % o.get('delivery'))
        else:
            print('  地址：%s  送达：%s' % (o.get('address') or '未识别', o.get('delivery')))
        for p in o.get('products') or []:
            print('  商品：%s x%s' % (p.get('name'), p.get('qty')))
    for c in d.get('checks') or []:
        print('  %s %s — %s' % ('OK ' if c.get('ok') else '?? ', c.get('item'), c.get('detail')))
    if d.get('order_id'):
        print('  订单号：%s' % d['order_id'])
    if d.get('goods'):
        for g in d['goods']:
            print('  已写入商品：%s x%s' % (g.get('name') or g.get('goods_name'), g.get('number')))
    if d.get('error'):
        print('  提示：%s' % d['error'])
    print('=' * 52)


def _cli(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog='order_api.py',
        description='麦芽田自动建单 可复用模块 v%s' % __version__)
    sub = ap.add_subparsers(dest='cmd', required=True)

    def add_common(p):
        p.add_argument('--city', default=None, help='定位城市，默认南充')
        p.add_argument('--account', default=None, help='覆盖麦芽田账号')
        p.add_argument('--password', default=None, help='覆盖麦芽田密码')
        p.add_argument('--no-daemon', action='store_true',
                       help='跳过常驻进程，强制一次性连接模式')

    p = sub.add_parser('parse', help='纯解析文本，输出 JSON（不碰浏览器）')
    p.add_argument('message', nargs='?', help='订单原文，省略则读 stdin')

    p = sub.add_parser('preview', help='解析+核对+地址解析，不建单')
    p.add_argument('message', nargs='?')
    p.add_argument('--file', help='从文件读取原文')
    p.add_argument('--json', action='store_true', help='输出结构化 JSON')
    add_common(p)

    p = sub.add_parser('create', help='完整建单')
    p.add_argument('message', nargs='?')
    p.add_argument('--file', help='从文件读取原文')
    p.add_argument('--dry-run', action='store_true', help='只核对不建单')
    p.add_argument('--fast', action='store_true', help='渐进式：先建基础单（电话+地址），再增量补商品/备注')
    p.add_argument('--image', action='append', default=None, metavar='PATH',
                   help='附加订单图片（本地路径，可多次传入），随订单一并写入')
    p.add_argument('--json', action='store_true', help='输出结构化 JSON')
    add_common(p)

    p = sub.add_parser('append', help='向已建订单增量补充后续消息（商品合并去重）')
    p.add_argument('order_id', help='已建订单号')
    p.add_argument('message', nargs='?')
    p.add_argument('--file', help='从文件读取原文')
    p.add_argument('--image', action='append', default=None, metavar='PATH',
                   help='附加订单图片（本地路径，可多次传入）')
    p.add_argument('--json', action='store_true')
    add_common(p)

    p = sub.add_parser('auto', help='自动建单入口：电话+地址齐全直接建单，窗口期内后续消息自动补充')
    p.add_argument('message', nargs='?')
    p.add_argument('--file', help='从文件读取原文')
    p.add_argument('--image', action='append', default=None, metavar='PATH',
                   help='消息附带图片（本地路径，可多次传入），随订单一并写入')
    p.add_argument('--json', action='store_true')
    add_common(p)

    p = sub.add_parser('image', help='OCR 图片 -> 建单')
    p.add_argument('path', help='图片路径')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--json', action='store_true')
    add_common(p)

    sub.add_parser('selftest', help='运行纯逻辑自测（不碰浏览器）')

    p = sub.add_parser('serve', help='启动常驻进程（持有连接跨消息复用，阻塞）')
    p.add_argument('--port', type=int, default=None, help='监听端口，默认 8765')
    p.add_argument('--no-warm', action='store_true', help='启动时不预热连接')
    add_common(p)

    sub.add_parser('daemon-status', help='查看常驻进程状态')
    sub.add_parser('daemon-stop', help='停止常驻进程')

    # v2.5.0 常驻服务运维（健康检查 / 与 WorkBuddy 联网状态同步启动 / 按计划重启 / 归档）
    sub.add_parser('service-health', help='服务健康检查（退出码 0=全部通过）')
    p = sub.add_parser('service-sync', help='与 WorkBuddy 联网状态同步：在线确保健康并按计划重启，离线待机')
    p.add_argument('--force-restart', action='store_true', help='立即优雅重启（建单中会等待/跳过）')
    p.add_argument('--reason', default='scheduled')
    p = sub.add_parser('service-wait', help='等待 WorkBuddy 启动并联网后执行同步（登录自启用）')
    p.add_argument('--timeout', type=float, default=900)
    p = sub.add_parser('service-archive', help='健康检查通过后生成归档文件（md + json）')
    p.add_argument('--out-dir', default=None)
    sub.add_parser('service-install-startup', help='写入登录自启脚本（与 WorkBuddy 联网状态同步启动）')

    args = ap.parse_args(argv)

    if args.cmd.startswith('service-'):
        import myt_service
        svc_argv = {
            'service-health': ['health'],
            'service-sync': ['sync'] + (['--force-restart'] if getattr(args, 'force_restart', False) else [])
                            + ['--reason', getattr(args, 'reason', 'scheduled')],
            'service-wait': ['wait-sync', '--timeout', str(getattr(args, 'timeout', 900))],
            'service-archive': ['archive'] + (['--out-dir', args.out_dir] if getattr(args, 'out_dir', None) else []),
            'service-install-startup': ['install-startup'],
        }[args.cmd]
        return myt_service.main(svc_argv)

    if args.cmd == 'selftest':
        import unittest
        import test_order_api
        suite = unittest.defaultTestLoader.loadTestsFromModule(test_order_api)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1

    if args.cmd == 'serve':
        import myt_daemon
        return myt_daemon.serve(port=args.port, city=args.city,
                                account=args.account, password=args.password,
                                warm=not args.no_warm)

    if args.cmd == 'daemon-status':
        ping = _daemon_ping()
        if ping:
            print(json.dumps(ping, ensure_ascii=False, indent=2))
            return 0
        print('daemon 未运行（python order_api.py serve 启动；'
              '直接调用建单命令会自动回退一次性连接模式）')
        return 1

    if args.cmd == 'daemon-stop':
        if _daemon_ping() is None:
            print('daemon 未运行')
            return 1
        _daemon_post('shutdown', {})
        print('已发送停止指令')
        return 0

    if args.cmd == 'parse':
        msg = args.message if args.message is not None else sys.stdin.read()
        print(json.dumps(parse_message(msg), ensure_ascii=False, indent=2))
        return 0

    def read_msg(a) -> str:
        if getattr(a, 'file', None):
            with open(a.file, 'r', encoding='utf-8') as f:
                return f.read()
        if getattr(a, 'message', None):
            return a.message
        return sys.stdin.read()

    client_kwargs = dict(city=getattr(args, 'city', None) or '南充',
                         account=getattr(args, 'account', None),
                         password=getattr(args, 'password', None))

    # 自动建单入口：优先走 daemon /message，回退本地执行
    if args.cmd == 'auto':
        msg = read_msg(args)
        img = getattr(args, 'image', None)
        if not getattr(args, 'no_daemon', False) and _daemon_ping() is not None:
            try:
                payload = {'message': msg, 'city': getattr(args, 'city', None)}
                if img:
                    payload['image_paths'] = img
                resp = _daemon_post('message', payload)
                d = resp.get('result') or {}
                _print_auto(d, getattr(args, 'json', False))
                print('  ⚡ daemon 连接复用，本请求耗时 %.2fs' % resp.get('elapsed', -1))
                return 0 if d.get('success') else 1
            except Exception as e:  # noqa: BLE001 - daemon 异常回退本地
                print('[warn] daemon 调用失败（%s: %s），回退一次性连接模式'
                      % (type(e).__name__, e))
        with MaiyatianClient(**client_kwargs) as c:
            d = auto_handle_message(msg, city=getattr(args, 'city', None),
                                    client=c, image_paths=getattr(args, 'image', None))
        _print_auto(d, getattr(args, 'json', False))
        return 0 if d.get('success') else 1

    # 改进5：daemon 在线则走常驻进程（连接复用），否则回退一次性连接
    if args.cmd in ('preview', 'create', 'append', 'image'):
        code = _try_daemon(args, read_msg(args))
        if code is not None:
            return code

    with MaiyatianClient(**client_kwargs) as c:
        if args.cmd == 'preview':
            r = c.preview(read_msg(args), city=args.city)
        elif args.cmd == 'create':
            if getattr(args, 'fast', False):
                r = c.create_fast(read_msg(args), city=args.city,
                                  image_paths=getattr(args, 'image', None))
            else:
                r = c.create(read_msg(args), city=args.city, dry_run=args.dry_run,
                             image_paths=getattr(args, 'image', None))
        elif args.cmd == 'append':
            r = c.append_message(args.order_id, read_msg(args), city=args.city,
                                 image_paths=getattr(args, 'image', None))
        elif args.cmd == 'image':
            # v2.8.0：一张图片代表一束花，先通过图片检索花材简要说明；
            # 只有含电话+地址的订单截图才按整条消息建单，纯花束图只输出花材供建单/补充。
            ia = c.analyze_image(args.path)
            if not ia['is_order_screenshot']:
                r = Result(success=True, action='image', dry_run=bool(args.dry_run),
                           goods=[ia['bouquet']], image_analysis=ia,
                           logs=['一张图片代表一束花，已检索花材简要说明；'
                                 '补齐电话+地址后配合 --image 建单，或用 append 补充到已有订单'])
            else:
                r = c.create(ia['ocr_text'], city=args.city, dry_run=args.dry_run,
                             image_paths=[args.path])
                r.image_analysis = ia
        else:
            return 2
    _print_result(r, getattr(args, 'json', False))
    return 0 if r.success else 1


if __name__ == '__main__':
    sys.exit(_cli())
