#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
quickorder 常驻服务生命周期管理（v2.5.0）

职责：
  1. health         健康检查：状态文件 / 进程存活 / /ping / /status / 端口一致
  2. sync           与 WorkBuddy 联网状态同步：
                    - WorkBuddy 进程不在或本机离线 → 待机（停止空闲常驻进程，不启动）
                    - WorkBuddy 在线 → 确保常驻进程健康；不健康则重启；
                      运行时长达到 restart_interval_hours 或 --force-restart 则按计划重启
  3. wait-sync      登录自启用：轮询到 WorkBuddy 已启动且联网后执行 sync
  4. archive        健康检查通过后生成归档文件（健康报告 md + 快照 json + 清单），
                    供上传云端 / 归档进资料库
  5. install-startup 在用户登录启动目录写入隐藏自启脚本（wait-sync）

设计要点：
  - 不打断建单：重启前检查 /status.busy，忙时等待；仍忙则跳过本轮，下次再试
  - 健康检查全部通过（ok=true）才允许生成归档
  - 仅操作本技能自己的 daemon 进程（按状态文件 pid 校验），不误杀别的 python
  - 输出 JSON，退出码 0=成功/健康，1=不健康/失败，2=等待超时
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

SERVICE_VERSION = '2.5.0'

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
ORDER_API = os.path.join(SCRIPTS_DIR, 'order_api.py')
WB_DIR = os.path.join(os.path.expanduser('~'), '.workbuddy')
STATE_FILE = os.path.join(WB_DIR, '.myt_daemon.json')
CONFIG_FILE = os.path.join(WB_DIR, '.myt_daemon_config.json')
SERVICE_DIR = os.path.join(WB_DIR, 'myt_service')
SERVE_LOG = os.path.join(SERVICE_DIR, 'serve.log')
HEALTH_LATEST = os.path.join(SERVICE_DIR, 'health_latest.json')
HEALTH_HISTORY = os.path.join(SERVICE_DIR, 'health_history.jsonl')
RECORD_FILE = os.path.join(SERVICE_DIR, 'service_state.json')

LOCAL_CONFIG_DEFAULTS = {
    'port': 8765,
    'city': '南充',
    'auto_create': True,
    'session_window_minutes': 30,
    'restore_idle_seconds': 10,
    'restart_interval_hours': 6,
    'online_check_url': 'https://www.workbuddy.cn',
    'online_timeout_seconds': 4,
    'workbuddy_process_names': ['WorkBuddy-app.exe', 'WorkBuddy.exe'],
    'busy_wait_seconds': 25,
    'start_timeout_seconds': 30,
}


# ============================ 基础工具 ============================
def _now() -> str:
    return time.strftime('%Y-%m-%d %H:%M:%S')


def _ensure_dir(path: str) -> None:
    if path and not os.path.isdir(path):
        os.makedirs(path, exist_ok=True)


def load_config() -> dict:
    cfg = dict(LOCAL_CONFIG_DEFAULTS)
    try:
        with open(CONFIG_FILE, encoding='utf-8') as f:
            user = json.load(f)
        if isinstance(user, dict):
            for k, v in user.items():
                if k in cfg:
                    cfg[k] = v
    except Exception:
        pass
    return cfg


def _read_json(path: str):
    try:
        with open(path, encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _write_json(path: str, obj) -> None:
    _ensure_dir(os.path.dirname(path))
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _read_state():
    return _read_json(STATE_FILE)


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == 'nt':
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _kill_pid(pid) -> bool:
    """只用于清理本技能自己的失联 daemon（pid 来自状态文件且确认存活）。"""
    try:
        pid = int(pid)
    except Exception:
        return False
    if os.name == 'nt':
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
        if not handle:
            return False
        ok = kernel32.TerminateProcess(handle, 1)
        kernel32.CloseHandle(handle)
        return bool(ok)
    try:
        os.kill(pid, 9)
        return True
    except Exception:
        return False


def _http(path: str, timeout: float = 2.0, state=None):
    st = state or _read_state()
    if not st or not st.get('port'):
        return None, 'no daemon state'
    url = 'http://127.0.0.1:%s/%s' % (st['port'], path)
    req = urllib.request.Request(url, headers={'X-Token': st.get('token', '')})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8')), None
    except Exception as e:  # noqa: BLE001
        return None, '%s: %s' % (type(e).__name__, str(e)[:90])


def _post_shutdown(state, timeout: float = 3.0) -> bool:
    st = state or _read_state()
    if not st or not st.get('port'):
        return False
    body = json.dumps({'token': st.get('token', '')}).encode('utf-8')
    req = urllib.request.Request(
        'http://127.0.0.1:%s/shutdown' % st['port'], data=body,
        headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _tasklist_lower():
    try:
        out = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'],
                             capture_output=True, text=True, errors='replace',
                             timeout=10).stdout
        return out.lower()
    except Exception:
        return None


def _process_running(names) -> dict:
    """返回 {name: bool}；tasklist 不可用时值为 None（未知，按不在场处理）。"""
    text = _tasklist_lower()
    res = {}
    for n in names or []:
        res[n] = (n.lower() in text) if text is not None else None
    return res


def workbuddy_state(cfg: dict) -> dict:
    """WorkBuddy 进程 + 本机联网状态。online = 进程在 + 外网可达。"""
    procs = _process_running(cfg.get('workbuddy_process_names') or [])
    process_ok = any(v is True for v in procs.values())
    url = cfg.get('online_check_url') or 'https://www.workbuddy.cn'
    timeout = float(cfg.get('online_timeout_seconds') or 4)
    net_ok = False
    net_detail = ''
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'quickorder-service/%s' % SERVICE_VERSION})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            net_ok = True
            net_detail = 'HTTP %s' % resp.status
    except urllib.error.HTTPError as e:
        # 收到 HTTP 响应（404/401 等）说明网络与对端均可达
        net_ok = True
        net_detail = 'HTTP %s' % e.code
    except Exception as e:  # noqa: BLE001
        net_detail = '%s: %s' % (type(e).__name__, str(e)[:80])
    return {
        'process_running': process_ok,
        'processes': procs,
        'network': net_ok,
        'network_detail': net_detail,
        'network_elapsed_s': round(time.time() - t0, 3),
        'online': bool(process_ok and net_ok),
    }


# ============================ 健康检查 ============================
def _script_fingerprint() -> dict:
    manifest = {}
    names = ['myt_service.py', 'myt_daemon.py', 'order_api.py', 'myt_auto.py']
    for name in names:
        p = os.path.join(SCRIPTS_DIR, name)
        try:
            with open(p, 'rb') as f:
                raw = f.read()
            manifest[name] = {
                'sha256_12': hashlib.sha256(raw).hexdigest()[:12],
                'size': len(raw),
                'mtime': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(os.path.getmtime(p))),
            }
        except Exception:
            manifest[name] = {'error': 'missing'}
    return manifest


def health_check(cfg: dict | None = None, save: bool = True, timeout: float = 2.5) -> dict:
    cfg = cfg or load_config()
    checks: list[dict] = []

    def add(name, ok, detail=''):
        checks.append({'name': name, 'pass': bool(ok), 'detail': str(detail)[:180]})

    st = _read_state()
    has_state = bool(st and st.get('pid') and st.get('port') and st.get('token'))
    add('state_file', has_state, ('port=%s pid=%s started=%s' % (st.get('port'), st.get('pid'), st.get('started')))
        if has_state else 'daemon 状态文件缺失或不完整（%s）' % STATE_FILE)

    pid = st.get('pid') if has_state else None
    port = st.get('port') if has_state else None
    alive = bool(has_state and _pid_alive(pid))
    add('process', alive, 'pid=%s %s' % (pid, '存活' if alive else '不在运行'))

    ping_ok = False
    ping_detail = 'skipped'
    if has_state:
        ping, err = _http('ping', timeout, st)
        ping_ok = bool(ping and ping.get('ok') is True and str(ping.get('pid')) == str(pid))
        ping_detail = ('ok pid=%s' % ping.get('pid')) if ping_ok else ('无响应/不匹配: %s' % (err or ping))
    add('ping', ping_ok, ping_detail)

    status_ok = False
    status_info = {}
    status_detail = 'skipped'
    if has_state:
        status, err = _http('status', timeout, st)
        if status and status.get('ok') is True:
            status_info = status
            conn = status.get('connection')
            status_ok = conn in ('alive', 'connected', 'idle')
            status_detail = ('connection=%s uptime=%ss requests=%s page=%s'
                             % (conn, status.get('uptime'), status.get('requests'),
                                (status.get('page') or '')[:60]))
        else:
            status_detail = '无响应: %s' % (err or status)
    add('status_api', status_ok, status_detail)

    port_ok = bool(has_state and int(port) == int(cfg.get('port', 8765)))
    add('port_match', port_ok, 'state=%s config=%s' % (port, cfg.get('port', 8765)))

    started_at = st.get('started') if has_state else None
    uptime = status_info.get('uptime')
    if uptime is None and has_state:
        try:
            uptime = round(time.time() - time.mktime(time.strptime(st.get('started'), '%Y-%m-%d %H:%M:%S')), 1)
        except Exception:
            uptime = None

    ok = all(c['pass'] for c in checks)
    result = {
        'ok': ok,
        'checked_at': _now(),
        'service_version': SERVICE_VERSION,
        'checks': checks,
        'passed': sum(1 for c in checks if c['pass']),
        'total': len(checks),
        'daemon': {
            'pid': pid,
            'port': port,
            'started': started_at,
            'uptime_seconds': uptime,
            'requests': status_info.get('requests'),
            'busy': status_info.get('busy'),
            'connection': status_info.get('connection'),
            'page': (status_info.get('page') or '')[:120],
            'auto_create': status_info.get('auto_create'),
            'session_order_id': status_info.get('session_order_id'),
        } if has_state else None,
        'config': {
            'port': cfg.get('port'),
            'city': cfg.get('city'),
            'auto_create': cfg.get('auto_create'),
            'session_window_minutes': cfg.get('session_window_minutes'),
            'restore_idle_seconds': cfg.get('restore_idle_seconds'),
            'restart_interval_hours': cfg.get('restart_interval_hours'),
            'online_check_url': cfg.get('online_check_url'),
        },
        'fingerprint': _script_fingerprint(),
    }
    if save:
        _write_json(HEALTH_LATEST, result)
        try:
            _ensure_dir(SERVICE_DIR)
            with open(HEALTH_HISTORY, 'a', encoding='utf-8') as f:
                f.write(json.dumps({
                    'ts': result['checked_at'], 'ok': ok, 'passed': result['passed'],
                    'total': result['total'], 'pid': pid,
                    'uptime_s': uptime, 'checks': {c['name']: c['pass'] for c in checks},
                }, ensure_ascii=False) + '\n')
        except Exception:
            pass
    return result


# ============================ 启停与重启 ============================
def _spawn_daemon() -> int:
    """分离方式拉起 order_api.py serve：会话结束/WorkBuddy 退出后仍可存活。"""
    _ensure_dir(SERVICE_DIR)
    log = open(SERVE_LOG, 'ab')
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    env = dict(os.environ)
    env['PYTHONUNBUFFERED'] = '1'    # 日志实时落盘（serve.log）
    env['PYTHONIOENCODING'] = 'utf-8'
    kw = dict(cwd=SCRIPTS_DIR, stdin=subprocess.DEVNULL, stdout=log,
              stderr=subprocess.STDOUT, close_fds=True, env=env)
    proc = None
    try:
        proc = subprocess.Popen([sys.executable, ORDER_API, 'serve'],
                                creationflags=flags | 0x01000000, **kw)  # + CREATE_BREAKAWAY_FROM_JOB
    except OSError:
        proc = subprocess.Popen([sys.executable, ORDER_API, 'serve'],
                                creationflags=flags, **kw)
    finally:
        log.close()
    return proc.pid


def _wait_healthy(cfg: dict, old_pid=None, timeout: float | None = None):
    timeout = float(timeout if timeout is not None else cfg.get('start_timeout_seconds', 30))
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = _read_state()
        if st and st.get('pid') and str(st.get('pid')) != str(old_pid):
            ping, _ = _http('ping', 1.2, st)
            if ping and ping.get('ok') is True:
                h = health_check(cfg, save=False)
                if h['ok']:
                    return h, round(time.time() - t0, 2)
        time.sleep(0.4)
    return health_check(cfg, save=False), round(time.time() - t0, 2)


def stop_daemon(cfg: dict) -> dict:
    """停止常驻进程（不重启）。忙时跳过。"""
    st = _read_state()
    out = {'stopped': False, 'reason': ''}
    if not st or not _pid_alive(st.get('pid')):
        out['reason'] = 'not_running'
        if os.path.exists(STATE_FILE):
            try:
                os.remove(STATE_FILE)
            except OSError:
                pass
        return out
    status, _ = _http('status', 1.5, st)
    if status and status.get('busy'):
        out['reason'] = 'busy'
        return out
    pid = st.get('pid')
    out['pid'] = pid
    _post_shutdown(st)
    t0 = time.time()
    while time.time() - t0 < 10:
        if not _pid_alive(pid):
            out['stopped'] = True
            out['reason'] = 'graceful'
            break
        time.sleep(0.25)
    if not out['stopped'] and _pid_alive(pid):
        _kill_pid(pid)
        time.sleep(0.4)
        out['stopped'] = not _pid_alive(pid)
        out['reason'] = 'terminated' if out['stopped'] else 'still_alive'
    if not _pid_alive(pid) and os.path.exists(STATE_FILE):
        try:
            os.remove(STATE_FILE)
        except OSError:
            pass
    return out


def restart_daemon(cfg: dict, reason: str = 'scheduled') -> dict:
    """优雅重启：忙等待 → /shutdown → 等退出（超时才强杀）→ 分离拉起 → 等健康。"""
    info = {'restarted': False, 'reason': reason, 'old_pid': None, 'new_pid': None,
            'skipped': None, 'took_s': None}
    st = _read_state()
    old_alive = bool(st and _pid_alive(st.get('pid')))
    if st and old_alive:
        info['old_pid'] = st.get('pid')
        wait_busy = float(cfg.get('busy_wait_seconds', 25))
        t0 = time.time()
        still_busy = False
        while True:
            status, _ = _http('status', 1.8, st)
            still_busy = bool(status and status.get('busy'))
            if not still_busy or time.time() - t0 >= wait_busy:
                break
            time.sleep(0.6)
        if still_busy:
            info['skipped'] = 'busy'
            return info
        stop = stop_daemon(cfg)
        if stop.get('reason') == 'busy':
            info['skipped'] = 'busy'
            return info
        info['stop'] = stop
    else:
        # 清理陈旧状态文件
        if os.path.exists(STATE_FILE) and not old_alive:
            try:
                os.remove(STATE_FILE)
            except OSError:
                pass
    t0 = time.time()
    child_pid = _spawn_daemon()
    info['spawned_pid'] = child_pid
    h, waited = _wait_healthy(cfg, old_pid=info['old_pid'])
    st2 = _read_state()
    info['new_pid'] = st2.get('pid') if st2 else None
    info['took_s'] = round(time.time() - t0, 2)
    info['health_ok'] = h['ok']
    info['restarted'] = bool(h['ok'])
    if not h['ok']:
        info['error'] = '拉起后健康检查未通过（见 health 明细 / %s）' % SERVE_LOG
    return info


# ============================ 服务状态记录 ============================
def _read_record() -> dict:
    return _read_json(RECORD_FILE) or {}


def _save_record(**fields) -> dict:
    rec = _read_record()
    rec.update(fields)
    rec['updated_at'] = _now()
    _write_json(RECORD_FILE, rec)
    return rec


# ============================ 与 WorkBuddy 联网状态同步 ============================
def sync(force_restart: bool = False, reason: str = 'scheduled') -> dict:
    cfg = load_config()
    wb = workbuddy_state(cfg)
    res = {
        'ok': False,
        'ts': _now(),
        'workbuddy': wb,
        'action': 'none',
        'restarted': False,
        'health': None,
    }
    if not wb['online']:
        # 与 WorkBuddy 联网状态保持同步：离线/未启动 → 待机（不拉起；空闲进程停掉）
        st = _read_state()
        if st and _pid_alive(st.get('pid')):
            stop = stop_daemon(cfg)
            res['action'] = 'standby_stopped' if stop.get('stopped') else 'standby_kept_%s' % stop.get('reason')
            res['stop'] = stop
        else:
            if os.path.exists(STATE_FILE):
                try:
                    os.remove(STATE_FILE)
                except OSError:
                    pass
            res['action'] = 'standby_not_started'
        res['ok'] = True
        res['standby'] = True
        _save_record(last_sync=_now(), workbuddy_online=False, last_action=res['action'],
                     last_health_ok=None, last_health_at=None)
        return res

    h = health_check(cfg, save=False)
    due = False
    interval_h = float(cfg.get('restart_interval_hours') or 0)
    uptime = ((h.get('daemon') or {}).get('uptime_seconds') or 0) if h['ok'] else 0
    if h['ok'] and interval_h > 0 and uptime >= interval_h * 3600:
        due = True
    res['due_restart'] = due
    res['uptime_before'] = uptime

    if h['ok'] and not force_restart and not due:
        res['action'] = 'healthy_noop'
        res['ok'] = True
    else:
        r = restart_daemon(cfg, reason=('force' if force_restart else ('interval:%gh' % interval_h if due else 'unhealthy')))
        res['restart'] = r
        res['restarted'] = bool(r.get('restarted'))
        res['skipped'] = r.get('skipped')
        if r.get('skipped') == 'busy':
            res['action'] = 'restart_deferred_busy'
            res['ok'] = bool(h['ok'])
        elif r.get('restarted'):
            res['action'] = 'restarted' if h['ok'] else 'started'
            res['ok'] = True
        else:
            res['action'] = 'start_failed'
            res['ok'] = False
        if res['restarted']:
            _save_record(last_restart=_now(), last_restart_reason=r.get('reason'))

    h2 = health_check(cfg, save=True)
    res['health'] = h2
    res['ok'] = bool(h2['ok'])
    _save_record(last_sync=_now(), workbuddy_online=True,
                 last_action=res['action'], last_health_ok=bool(h2['ok']),
                 last_health_at=h2['checked_at'], last_pid=(h2.get('daemon') or {}).get('pid'))
    return res


def wait_sync(timeout_s: float = 900.0, poll_s: float = 2.0) -> dict:
    cfg = load_config()
    t0 = time.time()
    while True:
        wb = workbuddy_state(cfg)
        if wb['online']:
            r = sync(force_restart=False, reason='workbuddy_online')
            r['waited_s'] = round(time.time() - t0, 2)
            return r
        if time.time() - t0 >= timeout_s:
            return {'ok': False, 'ts': _now(), 'action': 'wait_timeout',
                    'waited_s': round(time.time() - t0, 2), 'workbuddy': wb}
        time.sleep(poll_s)


# ============================ 归档（健康检查通过后） ============================
def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _recent_history(limit: int = 10) -> list:
    rows = []
    try:
        with open(HEALTH_HISTORY, encoding='utf-8') as f:
            for line in f.readlines()[-limit:]:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    except Exception:
        pass
    return rows


def render_report(h: dict, recent: list) -> str:
    d = h.get('daemon') or {}
    lines = []
    lines.append('# 麦芽田自动建单常驻服务 · 健康检查归档报告')
    lines.append('')
    lines.append('- 生成时间：%s' % h['checked_at'])
    lines.append('- 检查结论：**%s**（%d/%d 项通过）' % ('通过 ✅' if h['ok'] else '未通过 ❌', h['passed'], h['total']))
    lines.append('- 服务版本：`myt_service %s`' % h.get('service_version'))
    lines.append('')
    lines.append('## 一、服务实例')
    lines.append('')
    lines.append('| 项目 | 值 |')
    lines.append('|---|---|')
    lines.append('| 进程 PID | %s |' % d.get('pid'))
    lines.append('| 监听端口 | 127.0.0.1:%s |' % d.get('port'))
    lines.append('| 启动时间 | %s |' % d.get('started'))
    lines.append('| 已运行 | %s 秒 |' % d.get('uptime_seconds'))
    lines.append('| 连接状态 | %s |' % d.get('connection'))
    lines.append('| 累计处理请求 | %s |' % d.get('requests'))
    lines.append('| 当前页面 | %s |' % (d.get('page') or '—'))
    lines.append('| 自动建单 | %s |' % ('开启' if d.get('auto_create') else '关闭'))
    lines.append('')
    lines.append('## 二、健康检查明细')
    lines.append('')
    lines.append('| 检查项 | 结果 | 详情 |')
    lines.append('|---|---|---|')
    for c in h.get('checks') or []:
        lines.append('| %s | %s | %s |' % (c['name'], 'PASS' if c['pass'] else 'FAIL', str(c.get('detail', '')).replace('|', '/')))
    lines.append('')
    lines.append('## 三、运行配置摘要')
    lines.append('')
    lines.append('| 配置项 | 值 |')
    lines.append('|---|---|')
    for k, v in (h.get('config') or {}).items():
        lines.append('| %s | %s |' % (k, json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v))
    lines.append('')
    lines.append('## 四、服务指纹（脚本文件校验）')
    lines.append('')
    lines.append('| 文件 | sha256(前12位) | 大小(字节) | 修改时间 |')
    lines.append('|---|---|---|---|')
    for name, m in (h.get('fingerprint') or {}).items():
        lines.append('| %s | %s | %s | %s |' % (name, m.get('sha256_12', '—'), m.get('size', '—'), m.get('mtime', '—')))
    lines.append('')
    lines.append('## 五、运维机制')
    lines.append('')
    lines.append('- 定时重启：`restart_interval_hours=%s`，由 WorkBuddy 定时任务调用 `order_api.py service-sync` 触发；运行时长到期即优雅重启。' % (h.get('config') or {}).get('restart_interval_hours'))
    lines.append('- 联网同步：仅当 WorkBuddy 进程在运行且本机外网可达时拉起/维持常驻服务；离线时自动待机（停止空闲常驻进程），登录后由启动项 `wait-sync` 自动补齐。')
    lines.append('- 安全：重启前检查 `/status.busy`，建单进行中不中断；仅监听 127.0.0.1，接口需 token。')
    lines.append('- 归档规则：健康检查全部通过才生成归档并上传资料库。')
    lines.append('')
    lines.append('## 六、最近健康记录（最多 10 条）')
    lines.append('')
    lines.append('| 时间 | 结果 | 通过项 | PID | 运行时长(s) |')
    lines.append('|---|---|---|---|---|')
    for r in recent:
        lines.append('| %s | %s | %s/%s | %s | %s |' % (
            r.get('ts'), 'PASS' if r.get('ok') else 'FAIL', r.get('passed'), r.get('total'), r.get('pid'), r.get('uptime_s')))
    lines.append('')
    lines.append('---')
    lines.append('')
    lines.append('*本报告由 `myt_service.py archive` 在健康检查通过后自动生成；归档文件不含账号凭据或 token。*')
    lines.append('')
    return '\n'.join(lines)


def archive(out_dir: str | None = None, cfg: dict | None = None) -> dict:
    """健康检查通过才生成归档文件：健康报告 md + 快照 json + 清单 json。"""
    cfg = cfg or load_config()
    h = health_check(cfg, save=True)
    if not h['ok']:
        return {'ok': False, 'ts': _now(), 'error': '健康检查未通过，不生成归档', 'health': h}
    out_dir = out_dir or os.path.join(SCRIPTS_DIR, '..', 'archive')
    out_dir = os.path.abspath(out_dir)
    _ensure_dir(out_dir)

    recent = _recent_history(10)
    report_path = os.path.join(out_dir, 'quickorder-service-health.md')
    snapshot_path = os.path.join(out_dir, 'quickorder-service-health.json')
    manifest_path = os.path.join(out_dir, 'archive_manifest.json')

    with open(report_path, 'w', encoding='utf-8') as f:
        f.write(render_report(h, recent))
    snapshot = {
        'generated_at': h['checked_at'],
        'service_version': SERVICE_VERSION,
        'health': h,
        'service_state': _read_record(),
        'recent_history': recent,
        'report_file': os.path.basename(report_path),
    }
    _write_json(snapshot_path, snapshot)
    files = []
    for p in (report_path, snapshot_path):
        files.append({'name': os.path.basename(p), 'path': p,
                      'size': os.path.getsize(p), 'sha256': _sha256_file(p)})
    manifest = {'ok': True, 'generated_at': h['checked_at'], 'out_dir': out_dir,
                'files': files,
                'upload_hint': {
                    'doc': report_path,
                    'drive_file': snapshot_path,
                    'overwrite_with_library_upload': True,
                }}
    _write_json(manifest_path, manifest)
    _save_record(last_archive_at=h['checked_at'], last_archive_dir=out_dir)
    return manifest


# ============================ 登录自启（与 WorkBuddy 联网同步启动） ============================
def _startup_dir() -> str:
    return os.path.join(os.environ.get('APPDATA', ''), r'Microsoft\Windows\Start Menu\Programs\Startup')


def install_startup() -> dict:
    startup = _startup_dir()
    if not os.path.isdir(startup):
        return {'ok': False, 'error': '启动目录不存在: %s' % startup}
    path = os.path.join(startup, 'quickorder_service_sync.vbs')
    py = sys.executable
    script = os.path.join(SCRIPTS_DIR, 'myt_service.py')
    vbs = (
        "' quickorder 常驻服务登录自启：等待 WorkBuddy 启动并联网后同步拉起常驻进程\n"
        "' 由 myt_service.py install-startup 生成；删除本文件即可取消自启\n"
        "Set sh = CreateObject(\"WScript.Shell\")\n"
        "sh.Run \"\"\"%s\"\" \"\"%s\"\" wait-sync --timeout 900\", 0, False\n" % (py, script)
    )
    # 含中文路径，用 UTF-16 LE(BOM) 保存，WScript 原生支持
    with open(path, 'w', encoding='utf-16', newline='\r\n') as f:
        f.write(vbs)
    return {'ok': True, 'installed': path, 'python': py, 'script': script}


# ============================ CLI ============================
def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='myt_service.py',
                                 description='quickorder 常驻服务生命周期管理 v%s' % SERVICE_VERSION)
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('health', help='健康检查（退出码 0=全部通过）')
    p.add_argument('--no-save', action='store_true')

    p = sub.add_parser('sync', help='与 WorkBuddy 联网状态同步：在线确保健康/按计划重启，离线待机')
    p.add_argument('--force-restart', action='store_true', help='立即优雅重启（仍需 WorkBuddy 在线）')
    p.add_argument('--reason', default='scheduled')

    p = sub.add_parser('wait-sync', help='等待 WorkBuddy 启动并联网后执行 sync（登录自启用）')
    p.add_argument('--timeout', type=float, default=900)
    p.add_argument('--poll', type=float, default=2.0)

    p = sub.add_parser('archive', help='健康检查通过后生成归档文件（md + json）')
    p.add_argument('--out-dir', default=None)

    sub.add_parser('install-startup', help='写入登录自启脚本（wait-sync）')

    a = ap.parse_args(argv)
    if a.cmd == 'health':
        h = health_check(save=not a.no_save)
        _print(h)
        return 0 if h['ok'] else 1
    if a.cmd == 'sync':
        r = sync(force_restart=a.force_restart, reason=a.reason)
        _print(r)
        return 0 if r.get('ok') else 1
    if a.cmd == 'wait-sync':
        r = wait_sync(timeout_s=a.timeout, poll_s=a.poll)
        _print(r)
        return 0 if r.get('ok') else 2
    if a.cmd == 'archive':
        m = archive(out_dir=a.out_dir)
        _print(m)
        return 0 if m.get('ok') else 1
    if a.cmd == 'install-startup':
        r = install_startup()
        _print(r)
        return 0 if r.get('ok') else 1
    return 2


if __name__ == '__main__':
    sys.exit(main())
