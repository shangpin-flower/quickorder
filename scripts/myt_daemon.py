#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
麦芽田建单常驻进程 (daemon) —— v2.2.0 改进5

进程内持有 MaiyatianClient 实例与 CDP 连接，跨消息复用：
每条微信消息通过本地 HTTP 接口进来，直接复用已建立的浏览器连接，
跳过「连接浏览器 + 站点检查」约 3 秒的固定成本。

安全设计：
- 仅监听 127.0.0.1，不对局域网开放；
- 启动时生成随机 token，写入 ~/.workbuddy/.myt_daemon.json（与状态同文件），
  所有请求须携带该 token，防止本机其他进程越权建单；
- 建单幂等/渐进式逻辑全部复用 core 层（dedupe 指纹、结果未知不重发）。

自愈设计：
- 每次请求前做廉价健康检查（一次 page_url CDP 往返）；
  websocket 失效（浏览器重启/标签页关闭）自动重置缓存重连；
- 登录态失效由 core 层自动重登（既有逻辑）。

接口（POST JSON，字段与 order_api 对应参数一致）：
  GET  /ping      存活探测（X-Token 头）
  GET  /status    运行状态（含自动建单会话与配置）
  POST /message      {message, city, image_paths?}   自动建单统一入口（v2.3.0，v2.3.1 支持图片）
  POST /create_fast  {message, city, image_paths?}
  POST /create       {message, city, dry_run, image_paths?}
  POST /preview      {message, city}
  POST /append       {order_id, message, city, image_paths?}
  POST /image        {path, city, dry_run?}  OCR 在常驻进程内执行（v2.6.0）
  POST /shutdown     {}
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import myt_auto as core  # noqa: E402
from order_api import (MaiyatianClient, auto_handle_message,  # noqa: E402
                       load_config, _session_load)

STATE_FILE = os.path.join(os.path.expanduser('~'), '.workbuddy', '.myt_daemon.json')
DEFAULT_PORT = 8765

TOKEN = ''
_SERVER = None
CONFIG: dict = {}   # serve() 启动时从 ~/.workbuddy/.myt_daemon_config.json 加载

ACTIONS = ('create_fast', 'create', 'preview', 'append', 'message', 'image')


class _State:
    def __init__(self):
        self.started = time.time()
        self.requests = 0
        self.last_action = ''
        self.last_elapsed = 0.0
        self.busy = False


STATE = _State()
REQ_LOCK = threading.Lock()   # CDP 单 websocket，请求串行化
_CLIENT = None                # 常驻 client，跨请求复用，绝不中途 close()

# v2.2.1 修复「建单后停在麦芽田回不到首页」：
# 每单完成后若 RESTORE_IDLE_S 秒内没有新请求，自动把标签页还原到
# WorkBuddy 页面（保持 CDP 连接不断）；新请求到来则取消定时器，直接建单。
# v2.3.0：RESTORE_IDLE_S 由配置 restore_idle_seconds 决定（serve() 启动时覆盖）。
RESTORE_IDLE_S = 10.0
_IDLE_TIMER = None


def _cancel_idle_restore():
    global _IDLE_TIMER
    if _IDLE_TIMER is not None:
        _IDLE_TIMER.cancel()
        _IDLE_TIMER = None


def _idle_restore():
    """空闲后把标签页还原回 WorkBuddy。

    v2.7.1：还原失败（浏览器重启/连接被杀）时不能就此放过——
    页面会永久停在麦芽田，用户看到的正是「建单后回不到新建任务页」。
    这里做多轮重试（间隔递增），并保证至少尝试一次成功连接。"""
    global _IDLE_TIMER
    _IDLE_TIMER = None
    for attempt in range(3):
        try:
            with REQ_LOCK:
                ok = core.restore_origin_page(keep_connection=True)
            if ok:
                return
            print('[daemon] 空闲还原未生效（第 %d 次），重试中' % (attempt + 1))
        except Exception as e:
            print('[daemon] 空闲还原失败（第 %d 次）：%s' % (attempt + 1, e))
        time.sleep(2.0 * (attempt + 1))


def _schedule_idle_restore():
    _cancel_idle_restore()
    global _IDLE_TIMER
    _IDLE_TIMER = threading.Timer(RESTORE_IDLE_S, _idle_restore)
    _IDLE_TIMER.daemon = True
    _IDLE_TIMER.start()


def _client() -> MaiyatianClient:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = MaiyatianClient(quiet=True)
    return _CLIENT


def _precheck():
    """连接自愈：CDP websocket 失效则重置缓存，下次调用自动重连。"""
    client = core._client
    if client is None:
        return
    try:
        client.page_url()   # 廉价探活：一次 CDP 往返
    except Exception:
        print('[daemon] CDP 连接已失效（浏览器重启/标签页关闭），重置后自动重连')
        core._client = None
        core._origin_url = None
        core._page_target_id = None


def _dispatch(action, payload):
    c = _client()
    city = payload.get('city')
    image_paths = payload.get('image_paths')   # v2.3.1：消息附带图片（本地路径列表）
    if action == 'image':
        # v2.6.0：OCR 在常驻进程内跑（引擎预热常驻），CLI 只传路径。
        # v2.8.0：一张图片代表一束花，先通过图片检索花材简要说明；
        # 只有含电话+地址的订单截图才按整条消息建单，纯花束图只输出花材说明。
        from order_api import analyze_image as _analyze_image
        path = payload.get('path') or ''
        ia = _analyze_image(path)
        text = ia['ocr_text'].strip()
        if not text and not ia['bouquet'].get('materials'):
            return {'success': False, 'action': 'image', 'city': city,
                    'error': '图片未识别出文字或花材', 'ocr_text': '',
                    'image_analysis': ia, 'dry_run': bool(payload.get('dry_run'))}
        if not ia['is_order_screenshot']:
            d = {'success': True, 'action': 'image', 'city': city,
                 'dry_run': bool(payload.get('dry_run')), 'goods': [ia['bouquet']],
                 'image_analysis': ia, 'ocr_text': text,
                 'logs': ['一张图片代表一束花，已检索花材简要说明；'
                          '补齐电话+地址后配合 --image 建单，或用 append 补充到已有订单']}
            return d
        msg = payload.get('message') or text
        r = c.create(msg, city=city, dry_run=bool(payload.get('dry_run')),
                     image_paths=[path])
        d = r.to_dict()
        d['ocr_text'] = text
        d['image_analysis'] = ia
        return d
    if action == 'message':
        # v2.3.0：自动建单统一入口（语义触发：电话+地址建单 / 窗口期补充 / no_op / rejected）
        # v2.3.1：附带图片随建单/补充一并写入订单
        return auto_handle_message(payload.get('message', ''),
                                   city=city, client=c, cfg=CONFIG,
                                   image_paths=image_paths)
    if action == 'create_fast':
        r = c.create_fast(payload.get('message', ''), city=city, image_paths=image_paths)
    elif action == 'create':
        r = c.create(payload.get('message', ''), city=city,
                     dry_run=bool(payload.get('dry_run')), image_paths=image_paths)
    elif action == 'preview':
        r = c.preview(payload.get('message', ''), city=city)
    elif action == 'append':
        r = c.append_message(payload.get('order_id', ''),
                             payload.get('message', ''), city=city,
                             image_paths=image_paths)
    else:
        raise ValueError('unknown action: %s' % action)
    return r.to_dict()


def _stop_server():
    try:
        _SERVER.shutdown()
    except Exception:
        pass


def _write_state(port):
    d = os.path.dirname(STATE_FILE)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(STATE_FILE, 'w', encoding='utf-8') as f:
        json.dump({'port': port, 'pid': os.getpid(), 'token': TOKEN,
                   'started': time.strftime('%Y-%m-%d %H:%M:%S')}, f)


def _existing_daemon_alive(port):
    """端口被占时，判断是否已有本技能的 daemon 在运行。"""
    st = None
    try:
        with open(STATE_FILE, encoding='utf-8') as f:
            st = json.load(f)
    except Exception:
        return False
    if not st or int(st.get('port', -1)) != port:
        return False
    try:
        import urllib.request
        req = urllib.request.Request(
            'http://127.0.0.1:%d/ping' % port,
            headers={'X-Token': st.get('token', '')})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return json.loads(resp.read().decode('utf-8')).get('ok') is True
    except Exception:
        return False


class _QuietServer(ThreadingHTTPServer):
    """健康检查/重启探测可能提前断开连接，忽略这类无害的写回异常，避免日志刷堆栈。"""
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys as _sys
        exc = _sys.exc_info()[0]
        if exc in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = 'MytDaemon/2.2'

    def log_message(self, fmt, *args):   # 静默默认访问日志
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self):
        return bool(TOKEN) and self.headers.get('X-Token') == TOKEN

    def do_GET(self):
        path = self.path.split('?')[0].strip('/')
        if path in ('ping', 'status'):
            if not self._auth():
                return self._send(403, {'error': 'token mismatch'})
            info = {'ok': True, 'pid': os.getpid(),
                    'uptime': round(time.time() - STATE.started, 1),
                    'requests': STATE.requests, 'busy': STATE.busy,
                    'last_action': STATE.last_action,
                    'last_elapsed': STATE.last_elapsed}
            if path == 'status' and core._client is not None:
                try:
                    info['page'] = (core._client.page_url() or '')[:80]
                    info['connection'] = 'alive'
                except Exception:
                    info['connection'] = 'stale(will reconnect)'
            else:
                info['connection'] = 'connected' if core._client is not None else 'idle'
            if path == 'status':
                # v2.3.0：自动建单会话与配置状态
                info['auto_create'] = CONFIG.get('auto_create', True)
                sess = _session_load()
                if sess.get('order_id'):
                    remain = (float(CONFIG.get('session_window_minutes', 30)) * 60
                              - (time.time() - float(sess.get('ts') or 0)))
                    info['session_order_id'] = sess.get('order_id')
                    info['session_remaining_min'] = round(max(remain, 0) / 60, 1)
                else:
                    info['session_order_id'] = None
            return self._send(200, info)
        self._send(404, {'error': 'not found'})

    def do_POST(self):
        path = self.path.split('?')[0].strip('/')
        try:
            length = int(self.headers.get('Content-Length') or 0)
            payload = json.loads(self.rfile.read(length).decode('utf-8') or '{}')
        except Exception as e:
            return self._send(400, {'error': 'bad json: %s' % e})
        if not (self._auth() or (TOKEN and payload.get('token') == TOKEN)):
            return self._send(403, {'error': 'token mismatch'})

        if path == 'shutdown':
            self._send(200, {'ok': True, 'bye': True})
            threading.Thread(target=_stop_server, daemon=True).start()
            return
        if path not in ACTIONS:
            return self._send(404, {'error': 'unknown action: %s' % path})
        if path != 'image' and not (payload.get('message') or payload.get('order_id')):
            return self._send(400, {'error': 'message/order_id 不能为空'})
        if path == 'image' and not payload.get('path'):
            return self._send(400, {'error': 'path 不能为空'})

        t0 = time.time()
        STATE.busy = True
        try:
            with REQ_LOCK:
                _precheck()
                result = _dispatch(path, payload)
            elapsed = round(time.time() - t0, 2)
            STATE.requests += 1
            STATE.last_action = path
            STATE.last_elapsed = elapsed
            print('[daemon] %s 完成，耗时 %.2fs' % (path, elapsed))
            self._send(200, {'via': 'daemon', 'action': path,
                             'elapsed': elapsed, 'result': result})
        except Exception as e:  # noqa: BLE001
            elapsed = round(time.time() - t0, 2)
            print('[daemon] %s 异常（%.2fs）：%s: %s' % (path, elapsed, type(e).__name__, e))
            self._send(500, {'via': 'daemon', 'action': path, 'elapsed': elapsed,
                             'error': '%s: %s' % (type(e).__name__, e)})
        finally:
            STATE.busy = False
            # v2.2.1：空闲后自动把页面还原回 WorkBuddy（新请求会取消定时器）
            _schedule_idle_restore()


def serve(port=None, city=None, account=None, password=None, warm=True):
    """启动常驻进程（阻塞）。返回进程退出码。
    v2.3.0：端口/城市/自动建单开关/窗口期/空闲还原时长均读配置文件
    ~/.workbuddy/.myt_daemon_config.json（启动参数优先于配置）。"""
    global TOKEN, _SERVER, CONFIG, RESTORE_IDLE_S
    CONFIG = load_config()
    RESTORE_IDLE_S = float(CONFIG.get('restore_idle_seconds', 10) or 10)
    port = int(port or os.environ.get('MYT_DAEMON_PORT')
               or CONFIG.get('port') or DEFAULT_PORT)
    city = city or CONFIG.get('city') or '南充'
    TOKEN = secrets.token_hex(16)
    if account:
        core.ACCOUNT = account
    if password:
        core.PASSWORD = password
    if city:
        core.DEFAULT_CITY = city

    if _existing_daemon_alive(port):
        print('已有常驻进程运行在 127.0.0.1:%s（pid 见 %s），无需重复启动'
              % (port, STATE_FILE))
        return 0
    try:
        _SERVER = _QuietServer(('127.0.0.1', port), Handler)
    except OSError as e:
        print('端口 %s 被占用且不是本技能 daemon：%s' % (port, e))
        return 1
    _write_state(port)
    print('=' * 52)
    print('麦芽田建单常驻进程已启动：127.0.0.1:%s（pid %s，token 已写入 %s）'
          % (port, os.getpid(), STATE_FILE))
    print('接口：POST /message（自动建单）/create_fast /create /preview /append /image /shutdown；'
          'GET /ping /status')
    print('自动建单：%s | 会话窗口 %s 分钟 | 空闲还原 %ss | 城市 %s'
          % ('开启（电话+地址齐全即建单）' if CONFIG.get('auto_create', True) else '关闭（仅核对）',
             CONFIG.get('session_window_minutes', 30), RESTORE_IDLE_S, city))

    if warm:
        try:
            t0 = time.time()
            core.ensure_browser()
            ok = core.ensure_login()
            print('预热完成（连接+登录态校验）：%.2fs，登录态=%s'
                  % (time.time() - t0, '有效' if ok else '待首个请求校验'))
            try:
                # v2.6.0：不仅构造引擎，还跑一次微型推理把 ONNX session 热起来。
                # 实测只构造不推理时首张大图多付 ~2s 冷启动。
                import numpy as np
                from PIL import Image, ImageDraw
                tiny = Image.new('RGB', (320, 120), 'white')
                ImageDraw.Draw(tiny).text((10, 40), '12345678', fill='black')
                core._get_ocr()(np.array(tiny))
                print('OCR 引擎已预热（含首次推理，图片订单直接识别）')
            except Exception as e:
                print('[warn] OCR 引擎预热失败（图片订单时仍会再尝试）：%s' % str(e)[:80])
            # v2.5.0：预热完把页面还回 WorkBuddy（保留连接），避免常驻服务启动时把用户页面留在麦芽田
            try:
                core.restore_origin_page(keep_connection=True)
            except Exception as e:
                print('[warn] 预热后还原页面失败：%s' % str(e)[:100])
        except Exception as e:
            print('[warn] 预热失败（不影响服务，首个请求会重试）：%s' % e)

    try:
        _SERVER.serve_forever()
    except KeyboardInterrupt:
        print('\n收到中断，正在退出...')
    finally:
        _cancel_idle_restore()   # 退出还原与空闲还原不竞态
        try:
            core.restore_origin_page()   # 还原标签页并关闭 websocket
        except Exception:
            pass
        try:
            os.remove(STATE_FILE)
        except OSError:
            pass
        print('常驻进程已退出，连接已释放。')
    return 0


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser(prog='myt_daemon.py')
    ap.add_argument('--port', type=int, default=None)
    ap.add_argument('--city', default=None, help='覆盖配置文件中的定位城市')
    ap.add_argument('--no-warm', action='store_true')
    a = ap.parse_args()
    sys.exit(serve(port=a.port, city=a.city, warm=not a.no_warm))
