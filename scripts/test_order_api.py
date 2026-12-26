#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
order_api 单元测试 —— 纯逻辑，不碰浏览器、不建单。
运行：
  python -m unittest test_order_api -v
  python order_api.py selftest
"""
import datetime
import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import order_api as api  # noqa: E402


MSG_STD = '庞女士，13649056133，财富天街麻爪爪，明天早上8点送过去，开业花篮1个'
MSG_LABELED = '收货人：庞女士，电话13649056133，地址：财富天街麻爪爪，明天早上8点送过去，开业花篮1个'


class TestParseMessage(unittest.TestCase):
    def test_standard_message(self):
        o = api.parse_message(MSG_STD)
        self.assertEqual(o['phone'], '13649056133')
        self.assertEqual(o['receiver'], '庞女士')
        self.assertIn('麻爪爪', o['address'])
        self.assertTrue(o['products'])
        self.assertEqual(o['products'][0]['name'], '开业花篮')
        self.assertEqual(o['products'][0]['qty'], '1个')

    def test_labeled_message_no_garbled_receiver(self):
        # 回归：旧版"收货人姓名："被误解析成"士收货人"
        o = api.parse_message(MSG_LABELED)
        self.assertEqual(o['receiver'], '庞女士')

    def test_empty_raises(self):
        with self.assertRaises(ValueError):
            api.parse_message('   ')

    def test_original_preserved(self):
        o = api.parse_message(MSG_STD)
        self.assertEqual(o['original'], MSG_STD)

    def test_material_not_split_into_two_products(self):
        # 回归：花材说明"商品材料：...满天星和尤加利"曾被拆成第二个商品
        msg = ('客户，17383939996，四川省南充市顺庆区五星花园茂业百货西文化路75号，'
               '今天下午15:45送到，卡罗拉红玫瑰花束1个，'
               '客服备注：拍照，商品材料：卡罗拉红玫瑰11朵白色满天星和尤加利')
        o = api.parse_message(msg)
        self.assertEqual(len(o['products']), 1, '花材说明不应拆成第二个商品')
        self.assertEqual(o['products'][0]['name'], '卡罗拉红玫瑰花束')
        self.assertEqual(o['products'][0]['qty'], '1个')
        self.assertIn('满天星', o['products'][0].get('spec', ''))


class TestVerify(unittest.TestCase):
    def test_verify_returns_checkitems(self):
        o = api.parse_message(MSG_STD)
        checks = api.MaiyatianClient().verify(o)
        self.assertTrue(checks)
        self.assertTrue(all(isinstance(c, api.CheckItem) for c in checks))
        names = [c.item for c in checks]
        self.assertTrue(any('手机号' in n for n in names))
        self.assertTrue(any('收货人' in n for n in names))

    def test_verify_standard_all_ok(self):
        o = api.parse_message(MSG_STD)
        checks = api.MaiyatianClient().verify(o)
        self.assertTrue(all(c.ok for c in checks),
                        '规范消息应全部核对通过：%s' % [(c.item, c.ok, c.detail) for c in checks])


class TestDataStructures(unittest.TestCase):
    def test_order_roundtrip(self):
        o = api.parse_message(MSG_STD)
        order_obj = api.Order.from_core(o)
        self.assertEqual(order_obj.phone, '13649056133')
        self.assertEqual(order_obj.to_core()['phone'], '13649056133')

    def test_result_bool_and_dict(self):
        r_ok = api.Result(success=True, order_id='123')
        r_fail = api.Result(success=False, error='x')
        self.assertTrue(bool(r_ok))
        self.assertFalse(bool(r_fail))
        d = r_ok.to_dict()
        self.assertIsInstance(d, dict)
        json.dumps(d, ensure_ascii=False)  # 必须可 JSON 序列化
        self.assertEqual(d['order_id'], '123')


class TestClientPureMethods(unittest.TestCase):
    def test_client_parse_without_browser(self):
        # 纯方法不应触发浏览器连接
        with api.MaiyatianClient() as c:
            order = c.parse(MSG_STD)
            self.assertIsInstance(order, api.Order)
            self.assertEqual(order.receiver, '庞女士')
            self.assertEqual(len(order.products), 1)

    def test_context_manager_close_idempotent(self):
        c = api.MaiyatianClient()
        c.close()
        c.close()  # 幂等，不报错
        self.assertTrue(c._closed)


class TestImageAttachment(unittest.TestCase):
    """v2.3.1 回归：创建订单必须能带图（media_images 全链路）。"""

    def test_order_fd_includes_media_images(self):
        import myt_auto as core
        o = api.parse_message(MSG_STD)
        poi = {'name': '财富天街', 'address': '文化路', 'longitude': '106.0', 'latitude': '30.8'}
        fd = dict(core._order_fd(o, poi, core._build_goods_list(o),
                                 image_urls=['https://img.example/1.jpg']))
        self.assertIn('media_images', fd, '创建表单必须包含 media_images 字段')
        self.assertEqual(json.loads(fd['media_images']), ['https://img.example/1.jpg'])
        fd0 = dict(core._order_fd(o, poi, core._build_goods_list(o)))
        self.assertEqual(json.loads(fd0['media_images']), [], '无图时提交空数组')

    def test_normalize_image_paths(self):
        import myt_auto as core
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'a.jpg')
            with open(p, 'wb') as f:
                f.write(b'x')
            valid, warns = core.normalize_image_paths(
                [p, os.path.join(d, 'missing.jpg'), '', None, '  '])
            self.assertEqual(valid, [p], '只有真实存在的文件被保留')
            self.assertEqual(len(warns), 1, '不存在的路径应产生警告')

    def test_result_image_urls_serializable(self):
        r = api.Result(success=True, order_id='1', image_urls=['https://a/b.jpg'])
        d = r.to_dict()
        json.dumps(d, ensure_ascii=False)
        self.assertEqual(d['image_urls'], ['https://a/b.jpg'])

    def test_client_signature_accepts_image_paths(self):
        # API 层签名检查：create/create_fast/append_message 均接受 image_paths
        import inspect
        for m in ('create', 'create_fast'):
            self.assertIn('image_paths', inspect.signature(getattr(api.MaiyatianClient, m)).parameters)
        self.assertIn('image_paths', inspect.signature(api.MaiyatianClient.append_message).parameters)
        self.assertIn('image_paths', inspect.signature(api.auto_handle_message).parameters)


class TestV260Fixes(unittest.TestCase):
    """v2.6.0 回归：识别准确性、金额、图片落库、daemon OCR 接口。"""

    MSG_CHAT = ("金泉路，金泉玉都五栋三单元顶楼，有电梯，杨 清18783900556\n"
                "老婆，祝你生日快乐！愿你的笑容如阳光般灿烂，生活如诗般美好。每一天都充满爱与幸福，岁岁平安如意。\n"
                "晚上八点左右送方便不，\n"
                "商品：33支红玫瑰花束 82元")

    def test_receiver_no_facility_prefix(self):
        o = api.parse_message(self.MSG_CHAT)
        self.assertEqual(o['receiver'], '杨清', '「有电梯」不得并入姓名')

    def test_full_wish_remark(self):
        o = api.parse_message(self.MSG_CHAT)
        self.assertIn('岁岁平安如意', o['remark'], '祝福语整行留档，不能被逗号截断')

    def test_chinese_hour_normalized(self):
        o = api.parse_message(self.MSG_CHAT)
        self.assertIn('8:00', o['delivery'], '「晚上八点」应归一为 20:00 前')

    def test_delivery_interval_not_marked_as_before(self):
        o = api.parse_message('收货人:赵女士\n电话:13688224492\n地址:白土坝77鲜货火锅\n送货时间:今天晚上6点半到7点之间都可以\n商品:水果鲜花礼盒1份')
        self.assertIn('6:30', o['delivery'], '区间起点应作为期望送达时刻')
        self.assertNotIn('前', o['delivery'], '区间时刻不得标成「…前」误导为截止时刻')
        import myt_auto as core
        ts = core.delivery_time_unix(o['delivery'])
        self.assertEqual(datetime.datetime.fromtimestamp(int(ts)).hour, 18, '晚上 6:30 应落在 18:30')

    def test_price_in_adjacent_segment(self):
        o = api.parse_message(self.MSG_CHAT)
        self.assertEqual(o['products'][0]['price'], 82.0, '空格分段后价格不得丢失')

    def test_bouquet_spec_not_quantity(self):
        import myt_auto as core
        o = api.parse_message(self.MSG_CHAT)
        goods = core._build_goods_list(o)
        self.assertEqual(goods[0]['number'], 1, '33支是花束规格，不是 33 件')
        self.assertEqual(goods[0]['price'], 8200)
        self.assertIn('33支', goods[0]['name'])

    def test_submit_goods_keeps_price(self):
        import myt_auto as core
        g = {'goods_name': '花束', 'goods_price': '8200', 'number': '1',
             'thumb': '/img/default.jpg'}
        s = core._to_submit_goods(g)
        self.assertEqual(s['name'], '花束')
        self.assertEqual(s['price'], 8200, 'goods_price 必须转成 price，否则改单把金额清零')

    def test_daemon_accepts_image_action(self):
        import myt_daemon
        self.assertIn('image', myt_daemon.ACTIONS, 'OCR 必须能在常驻进程内执行')

    def test_restore_reconnects_when_client_none(self):
        """v2.6.2：CDP 探活失败把 _client 置 None 后，还原必须主动重连，
        不能像旧实现那样直接 return False 导致页面永久卡在麦芽田。"""
        import myt_auto as core
        from unittest import mock
        wb = 'file:///D:/wb/WorkBuddy/versions/5.13.2/resources/app.asar/renderer/index.html'
        fake = mock.Mock()
        fake.page_url.return_value = wb

        def reconnect():
            core._client = fake

        with mock.patch.object(core, '_client', None), \
             mock.patch.object(core, '_origin_url', wb), \
             mock.patch.object(core, '_save_origin'), \
             mock.patch.object(core, '_client_conn', side_effect=reconnect) as conn:
            ok = core.restore_origin_page(keep_connection=True)
            conn.assert_called_once(), 'client 为 None 时必须重建连接'
            self.assertTrue(ok, '重连后应还原成功')


class TestV27Regressions(unittest.TestCase):
    """v2.7.0：聊天记录图片遗漏 + 两处解析误判回归。"""

    def test_receiver_name_without_colon(self):
        msg = ('收货人姓名刘女士\n收货人电话：13990832677\n'
               '地址：南充市顺庆区清源北路49号\n配送时间：12月20日中午11:50送到\n'
               '订货人电话：13350251080')
        o = api.parse_message(msg)
        self.assertEqual(o['receiver'], '刘女士', '无冒号的「收货人姓名刘女士」必须识别完整')

    def test_product_name_with_parenthesized_comma(self):
        msg = ('收货人：刘女士，电话：13990832677，地址：南充市顺庆区清源北路49号，'
               '商品：向日葵红玫瑰抱抱桶花束（向日葵+红玫瑰+橙玫，银色圆桶包装）x1')
        o = api.parse_message(msg)
        self.assertEqual(len(o['products']), 1, '花束规格不应拆成第二个商品')
        self.assertIn('向日葵红玫瑰抱抱桶花束', o['products'][0]['name'])
        self.assertIn('银色圆桶包装', o['products'][0]['name'])
        self.assertEqual(o['products'][0]['qty'], '1')

    def test_chat_history_image_extraction(self):
        import shutil
        import tempfile
        import zipfile
        import chat_history_images as chi

        with tempfile.TemporaryDirectory() as d:
            zpath = os.path.join(d, 'chat.zip')
            with zipfile.ZipFile(zpath, 'w') as zf:
                zf.writestr('聊天记录.txt', '[图片] 微信图片_202612191250_1.jpg')
                zf.writestr('微信图片_202612191250_1.jpg', b'\xff\xd8' + b'x' * 9000 + b'\xff\xd9')
                zf.writestr('sticker.gif', b'GIF89a' + b'x' * 200)
            paths, warns = chi.extract_images(zpath, os.path.join(d, 'out'))
            self.assertEqual(len(paths), 1, '只提取真实图片，跳过 txt 和表情 gif')
            self.assertTrue(os.path.basename(paths[0]).endswith('微信图片_202612191250_1.jpg'))
            self.assertTrue(os.path.getsize(paths[0]) > 8192)

    def test_attach_images_always_sets_goods_thumb(self):
        import myt_auto as core
        from unittest import mock

        detail = {'goods': [{'goods_name': '花束', 'goods_price': '8800', 'number': '1',
                             'thumb': '/img/default.jpg'}], 'media_images': ['https://cdn/1.jpg']}
        with mock.patch.object(core, 'upload_images', return_value=(['https://cdn/1.jpg'], [])), \
             mock.patch.object(core, 'update_order', return_value=(True, 'ok')) as upd, \
             mock.patch.object(core, 'fetch_order_detail', return_value=(detail, None)):
            ok, msg, urls = core.attach_images_to_order('123', ['/tmp/1.jpg'])
            self.assertTrue(ok)
            self.assertIn('商品图', msg)
            goods = upd.call_args_list[-1].kwargs['goods']
            self.assertEqual(goods[0]['thumb'], 'https://cdn/1.jpg', '图片必须落到商品缩略图')
            self.assertEqual(goods[0]['price'], 8800, '同步商品图不能把单价清零')


class TestV271RestoreRegressions(unittest.TestCase):
    """v2.7.1：建单后页面卡在麦芽田回不来的两条残留缺口。"""

    WB = 'file:///D:/wb/WorkBuddy/versions/5.13.2/resources/app.asar/renderer/index.html'

    def test_restore_retries_when_connection_dead(self):
        """websocket 已失效（client 对象还在）→ 必须丢弃旧连接重建后重试，
        不能像旧实现那样抛异常后退出，把页面永久留在麦芽田。"""
        import myt_auto as core
        from unittest import mock

        dead = mock.Mock()
        dead.page_url.side_effect = RuntimeError('尚未建立 WebSocket 连接')
        alive = mock.Mock()
        alive.page_url.return_value = self.WB

        calls = {'n': 0}

        def fake_conn():
            calls['n'] += 1
            core._client = alive
            return alive

        with mock.patch.object(core, '_client', dead), \
             mock.patch.object(core, '_origin_url', self.WB), \
             mock.patch.object(core, '_save_origin'), \
             mock.patch.object(core, '_client_conn', side_effect=fake_conn) as conn:
            ok = core.restore_origin_page(keep_connection=True)
            self.assertTrue(ok, '连接失效后重建重连，页面必须能还原')
            self.assertGreaterEqual(conn.call_count, 1, '连接失效必须触发一次重建')

    def test_restore_falls_back_when_origin_missing(self):
        """来源页记录（内存 + 文件）都丢失 → 必须兜底到当前安装版本的 WorkBuddy 首页，
        不能直接 return False 把页面丢在麦芽田。"""
        import myt_auto as core
        from unittest import mock

        alive = mock.Mock()
        alive.page_url.return_value = self.WB

        with mock.patch.object(core, '_client', alive), \
             mock.patch.object(core, '_origin_url', ''), \
             mock.patch.object(core, '_load_origin', return_value=''), \
             mock.patch.object(core, '_wb_fallback_home_url', return_value=self.WB), \
             mock.patch.object(core, '_save_origin'):
            ok = core.restore_origin_page(keep_connection=True)
            self.assertTrue(ok, '来源页丢失时必须用兜底目标完成还原')

    def test_pick_page_prefers_non_maiyatian(self):
        """选页规则：优先沿用上次驱动的 target，其次非麦芽田页 —— 
        否则会驱动到遗留的麦芽田标签页，用户眼前的页面仍停在麦芽田。"""
        import myt_auto as core
        from unittest import mock

        fake = mock.Mock()
        fake.list_pages.return_value = [
            {'id': 'A', 'url': 'https://saas.maiyatian.com/order/'},
            {'id': 'B', 'url': 'file:///D:/wb/WorkBuddy/versions/5.13.2/resources/app.asar/renderer/index.html'},
        ]
        with mock.patch.object(core, '_page_target_id', None):
            self.assertEqual(core._pick_page(fake)['id'], 'B', '应选非麦芽田标签页')
        with mock.patch.object(core, '_page_target_id', 'A'):
            self.assertEqual(core._pick_page(fake)['id'], 'A', '应沿用上次驱动的标签页')


class TestV280BouquetImageAndSelfOrder(unittest.TestCase):
    """v2.8.0：图片↔详情花材检索、详细花材组合直填、自建订单价格、客户留言打印。"""

    def _img_bytes(self, color, pattern=False):
        import io
        from PIL import Image, ImageDraw
        im = Image.new('RGB', (64, 64), color)
        if pattern:
            d = ImageDraw.Draw(im)
            for x in range(0, 64, 8):
                d.rectangle((x, x % 16, x + 4, 60 - x % 16), fill=(255, 255, 255))
        buf = io.BytesIO()
        im.save(buf, format='PNG')
        return buf.getvalue()

    def test_one_image_one_bouquet_with_brief_materials(self):
        import myt_auto as core
        import tempfile
        target = self._img_bytes((180, 20, 30), pattern=True)
        other = self._img_bytes((20, 90, 180))
        catalog = [
            {'id': 101, 'name': '红玫瑰11朵花束', 'spec': '红玫瑰11朵、白色满天星、尤加利叶',
             'thumb': 'https://cdn/1.jpg', 'skus': [{'price': '12800'}]},
            {'id': 102, 'name': '蓝色绣球礼盒', 'spec': '蓝绣球、洋桔梗',
             'thumb': 'https://cdn/2.jpg', 'skus': [{'price': '19800'}]},
        ]
        thumbs = {'https://cdn/1.jpg': target, 'https://cdn/2.jpg': other}
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'bouquet.png')
            with open(p, 'wb') as f:
                f.write(target)
            with mock.patch.object(core, 'ocr_image', return_value=''):
                b = core.match_bouquet_by_image(p, catalog=catalog,
                                                thumb_loader=lambda u: thumbs.get(u))
        self.assertEqual(b['qty'], '1', '一张图片代表一束花')
        self.assertEqual(b['goods_id'], 101, '应按图片检索命中同款商品详情')
        self.assertIn('红玫瑰', b['materials'])
        self.assertIn('满天星', b['materials'])
        self.assertLessEqual(len(b['materials']), 60, '花材说明应简要')
        self.assertEqual(b['price'], 128.0)

    def test_analyze_image_returns_bouquet_not_order(self):
        import myt_auto as core
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'b.png')
            with open(p, 'wb') as f:
                f.write(self._img_bytes((200, 40, 40)))
            with mock.patch.object(core, 'ocr_image', return_value='红玫瑰11朵 满天星'), \
                 mock.patch.object(core, 'match_bouquet_by_image', return_value={
                     'name': '红玫瑰11朵、满天星', 'spec': '红玫瑰11朵、满天星',
                     'materials': '红玫瑰11朵、满天星', 'qty': '1', 'price': None,
                     'goods_id': 0, 'match_name': '', 'match_score': 0.0,
                     'direct_material': True, 'from_image': True}), \
                 mock.patch.object(core, 'load_goods_catalog', return_value=[]):
                ia = api.analyze_image(p, catalog=[], thumb_loader=lambda u: None)
        self.assertFalse(ia['is_order_screenshot'], '花束实拍图不是订单截图')
        self.assertIn('红玫瑰', ia['materials'])
        order = api.parse_message('庞女士，13649056133，财富天街麻爪爪，明天早上8点送过去')
        api.merge_image_bouquet(order, [p], catalog=[], thumb_loader=lambda u: None)
        self.assertEqual(len(order['products']), 1, '一张图只生成一束花商品')

    def test_detailed_flower_combo_directly_in_goods(self):
        import myt_auto as core
        msg = ('庞女士，17383939996，四川省南充市顺庆区五星花园茂业百货西文化路75号，'
               '今天下午15:45送到，花材：红玫瑰19枝+白色满天星1扎+尤加利叶2枝')
        o = api.parse_message(msg)
        self.assertTrue(o['products'])
        p = o['products'][0]
        self.assertTrue(p.get('direct_material'), '详细花材组合不得被商品库替换')
        self.assertIn('尤加利叶', p['name'])
        goods = core._build_goods_list(o)
        self.assertIn('满天星', goods[0]['spec'])
        self.assertIn('红玫瑰', goods[0]['name'])
        self.assertEqual(goods[0]['number'], 1)
        # lookup_goods 不应覆盖该商品名
        with mock.patch.object(core, 'js_fetch_get') as fetch:
            core.lookup_goods(o)
            fetch.assert_not_called()
        self.assertIn('尤加利叶', o['products'][0]['name'])
        checks = dict((c[0], c[1]) for c in core.verify(o))
        self.assertTrue(all(checks.values()), '详细花材组合核对应通过：%s' % checks)

    def test_unlabeled_detailed_combo_in_goods(self):
        import myt_auto as core
        msg = ('客户，17383939996，财富天街麻爪爪，今天下午15:45送到，'
               '商品：红玫瑰19枝+白色满天星1扎+尤加利叶2枝')
        o = api.parse_message(msg)
        goods = core._build_goods_list(o)
        self.assertEqual(len(goods), 1)
        self.assertIn('满天星', goods[0]['name'])
        self.assertTrue(o['products'][0].get('direct_material'))

    def test_self_order_price_always_visible(self):
        import myt_auto as core
        o = api.parse_message(MSG_STD)
        poi = {'name': '财富天街', 'address': '文化路', 'longitude': '106.0', 'latitude': '30.8'}
        goods = core._build_goods_list(o)
        self.assertGreater(goods[0]['price'], 0, '自建订单单价不得为 0')
        fd = dict(core._order_fd(o, poi, goods))
        self.assertGreater(int(fd['total_price']), 0, '自建订单总价不得为 0，否则界面不展示价格')
        with mock.patch.object(core, 'dedupe_check', return_value=None), \
             mock.patch.object(core, '_post_order_edit',
                               return_value=('{"errno":1,"data":{"id":"123"}}', False)) as post:
            oid, msg = core.create_base_order(o, poi)
        self.assertEqual(oid, '123')
        base_fd = dict(post.call_args[0][0])
        self.assertGreater(int(base_fd['total_price']), 0, '基础单占位商品也必须有价格')
        # 改单时详情总价为 0 也要按 goods 重算
        detail = {'goods': [{'goods_name': '花束', 'goods_price': '8800', 'number': '1'}],
                  'total_price': '0'}
        with mock.patch.object(core, 'fetch_order_detail', return_value=(detail, None)), \
             mock.patch.object(core, '_post_order_edit', return_value=('{"errno":1,"data":{"id":"123"}}', False)):
            ok, msg = core.update_order('123')
        self.assertTrue(ok, msg)

    def test_customer_message_goes_to_user_remark(self):
        import myt_auto as core
        msg = ('庞女士，13649056133，财富天街麻爪爪，明天早上8点送过去，开业花篮1个，'
               '客户留言：祝开业大吉，生意兴隆；客服备注：拍照回传')
        o = api.parse_message(msg)
        self.assertEqual(o['customer_message'], '祝开业大吉，生意兴隆')
        poi = {'name': '财富天街', 'address': '文化路', 'longitude': '106.0', 'latitude': '30.8'}
        fd = dict(core._order_fd(o, poi, core._build_goods_list(o)))
        self.assertEqual(fd['user_remark'], '祝开业大吉，生意兴隆', '客户留言必须写入打印留言框')
        self.assertIn('拍照回传', fd['system_remark'])
        self.assertIn('客户留言：祝开业大吉', fd['system_remark'])
        # 改单路径同样支持 user_remark
        detail = {'goods': [{'goods_name': '花篮', 'goods_price': '8800', 'number': '1'}],
                  'total_price': '8800', 'user_remark': ''}
        with mock.patch.object(core, 'fetch_order_detail', return_value=(detail, None)), \
             mock.patch.object(core, '_post_order_edit', return_value=('{"errno":1,"data":{"id":"123"}}', False)) as post:
            ok, _ = core.update_order('123', user_remark='祝开业大吉')
        self.assertTrue(ok)
        fd2 = dict(post.call_args[0][0])
        self.assertEqual(fd2['user_remark'], '祝开业大吉')


class TestCLI(unittest.TestCase):
    def test_cli_parse(self):
        buf = _capture_stdout(lambda: api._cli(['parse', MSG_STD]))
        data = json.loads(buf)
        self.assertEqual(data['phone'], '13649056133')


def _capture_stdout(fn):
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn()
    return buf.getvalue()


if __name__ == '__main__':
    unittest.main(verbosity=2)
