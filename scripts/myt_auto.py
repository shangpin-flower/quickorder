#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
麦芽田全自动建单驱动（v2.1.0 性能与安全改写）

v2.1.0 改写要点（保持对外行为兼容）：
  改进1 安全：账号密码不再硬编码。凭据来源：环境变量 MYT_ACCOUNT/MYT_PASSWORD
       → 本地凭据文件 ~/.workbuddy/.myt_credentials.json → 需要登录时才报错提示。
  改进2 性能：fetch_via_page 改为单次 Runtime.evaluate + awaitPromise（一次往返拿响应，
       取代 0.25s 轮询）；删除 ensure_login 的登录探针请求（登录态由首个真实请求校验）；
       upload_image 改为整串注入 base64 + awaitPromise（不再 1500 字符分片、不再共享全局变量）；
       lookup_goods 改为页面内 Promise.all 一次并发查询全部商品。
  改进3 时序：fetch_via_page 不再共享 window.__r* 全局变量（并发不串数据）；
       建单幂等保护：本地指纹去重（10 分钟内同内容订单直接返回原订单号/拒绝重试），
       创建结果未知时绝不盲目重发，防止重复下单。
  改进4 流程：渐进式建单 create_base_order（电话+地址到位即建基础单，商品占位）
       + enrich_order（商品/备注增量补充，merge 按 goods_id/名称去重防重复追加）
       + update_order 支持 locked_fields（disallow_modify_fields 防覆盖并发编辑）。

CDP 依赖：browser-automation-cdp 技能（默认路径，可用环境变量 CDP_SKILL_DIR 覆盖）。
用法：
  python myt_auto.py "王丽，电话13798761234，万科金色悦城5期3栋1204，红玫瑰x20，明天中午送达"
  python myt_auto.py --file msg.txt
  python myt_auto.py "..." --dry-run        # 只解析+核对+选地址，不创建订单
  python myt_auto.py "..." --fast           # 渐进式：先建基础单，再增量补商品/备注
"""
import sys, os, re, json, time, uuid, hashlib, difflib, argparse, subprocess, threading, importlib.util

SKILL_DIR = os.environ.get('CDP_SKILL_DIR', r'C:\Users\超哥\.workbuddy\skills\browser-automation-cdp\scripts')
CDP = os.path.join(SKILL_DIR, 'cdp.py')
START = os.path.join(SKILL_DIR, 'start_chrome.py')
WORKDIR = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

MYT_HOME = 'https://saas.maiyatian.com/order/'
MYT_LOGIN = 'https://saas.maiyatian.com/login/'
DOMAIN = 'saas.maiyatian.com'

# ============ 凭据（改进1：移出代码） ============
CRED_FILE = os.path.join(os.path.expanduser('~'), '.workbuddy', '.myt_credentials.json')

def _load_credentials():
    acct = os.environ.get('MYT_ACCOUNT', '')
    pwd = os.environ.get('MYT_PASSWORD', '')
    if not (acct and pwd):
        try:
            with open(CRED_FILE, 'r', encoding='utf-8') as f:
                d = json.load(f)
            acct = acct or d.get('account', '')
            pwd = pwd or d.get('password', '')
        except Exception:
            pass
    return acct, pwd

ACCOUNT, PASSWORD = _load_credentials()

# 定位统一规则：所有订单固定南充区域（adcode 511300）
DEFAULT_CITY = os.environ.get('MYT_CITY', '南充')
CITY_ADCODE = {'南充': '511300'}

# v2.9.2：自动进单一律不写价格 —— 只有客户消息里明确写了单价才照填，其余（商品库价/图片命中价/兜底）全部写 0。
# 总价与商品单价由后台人工补，避免系统用默认金额替客户报价。
DEFAULT_SELF_ORDER_PRICE = float(os.environ.get('MYT_DEFAULT_PRICE', '0') or 0)

# v2.8.0：花材词库（按长度降序匹配，长词优先，用于图片/文本检索后的简要花材说明）
FLOWER_TOKENS = (
    '香槟玫瑰', '卡罗拉红玫瑰', '卡罗拉', '戴安娜', '苏醒玫瑰', '粉玫瑰', '白玫瑰', '红玫瑰',
    '黄玫瑰', '蓝玫瑰', '黑玫瑰', '玫瑰', '香水百合', '白百合', '粉百合', '黄百合', '百合',
    '洋桔梗', '桔梗', '康乃馨', '向日葵', '绣球', '郁金香', '马蹄莲', '非洲菊', '扶郎',
    '牡丹', '芍药', '睡莲', '剑兰', '满天星', '尤加利叶', '尤加利', '情人草', '勿忘我',
    '水晶草', '黄莺', '排草', '龟背叶', '散尾葵', '银叶菊', '雪柳', '银柳', '松虫草',
    '小雏菊', '雏菊', '洋甘菊', '乒乓菊', '紫罗兰', '风信子', '蝴蝶兰', '石竹',
    '红掌', '白掌', '多肉', '绿萝', '抱抱桶', '花篮', '礼盒', '蛋糕',
)
FLOWER_TOKEN_RE = re.compile('|'.join(re.escape(t) for t in sorted(FLOWER_TOKENS, key=len, reverse=True)))
FLOWER_COUNT_RE = re.compile(r'(\d{1,3})\s*(支|朵|枝|扎|把|束|个|盆)')
UNIT_WORDS = {'束', '个', '盒', '份', '篮', '扎', '支', '朵', '枝', '把', '盆'}

# 建单互斥锁（改进3：进程内并发建单串行化）
CREATE_LOCK = threading.Lock()

# 幂等去重（改进3）：本地指纹 → {ts, order_id(None=结果未知)}
DEDUPE_FILE = os.path.join(WORKDIR, 'order_dedupe.json')
DEDUPE_WINDOW = 600   # 秒
_dedupe = None
_dedupe_lock = threading.Lock()

def _load_dedupe():
    global _dedupe
    if _dedupe is None:
        try:
            with open(DEDUPE_FILE, 'r', encoding='utf-8') as f:
                _dedupe = json.load(f)
        except Exception:
            _dedupe = {}
        now = time.time()
        _dedupe = {k: v for k, v in _dedupe.items() if now - v.get('ts', 0) < 86400}
    return _dedupe

def _save_dedupe():
    try:
        with open(DEDUPE_FILE, 'w', encoding='utf-8') as f:
            json.dump(_dedupe, f, ensure_ascii=False)
    except Exception:
        pass

def _order_fp(order):
    base = '%s|%s|%s' % (
        order.get('phone', ''),
        (order.get('address') or '') + (order.get('door') or ''),
        ';'.join(sorted('%s%s' % (p.get('name'), p.get('qty')) for p in (order.get('products') or []))))
    return hashlib.md5(base.encode('utf-8')).hexdigest()

def dedupe_check(order):
    """改进3：10 分钟内同指纹订单已建/结果未知 → 返回记录，拒绝重复建单。"""
    with _dedupe_lock:
        rec = _load_dedupe().get(_order_fp(order))
    if rec and time.time() - rec.get('ts', 0) < DEDUPE_WINDOW:
        return rec
    return None

def dedupe_record(order, oid):
    with _dedupe_lock:
        _load_dedupe()[_order_fp(order)] = {'ts': time.time(), 'order_id': str(oid) if oid else None}
        _save_dedupe()

# 计时辅助（阶段耗时输出）
_T0 = time.time()
def phase(label):
    print('  [耗时] %s：%.2fs（累计 %.2fs）' % (label, time.time() - _T0, time.time() - _T0))

# ============ 一、消息解析引擎（与 v2.0 相同规则，仅电话正则加边界断言） ============
def split_segments(text):
    # v2.7.0：括号内的逗号属于商品规格（如「（向日葵+玫瑰，银色圆桶包装）x1」），
    # 不能当字段分隔符拆开，否则商品名只剩最后一段。
    stash = []

    def _keep(m):
        stash.append(m.group(0))
        return '\x01%d\x01' % (len(stash) - 1)

    guarded = re.sub(r'[（(【][^）)】\n]*[）)】]', _keep, text)

    def _restore(s):
        return re.sub(r'\x01(\d+)\x01', lambda m: stash[int(m.group(1))], s)

    return [_restore(s) for s in re.split(r'[，,。;；！!？?\n\r\s]+', guarded) if s.strip()]

def norm_time(t):
    t = t.replace('点', ':').replace('：', ':').rstrip('分')
    if t.endswith(':'):
        t += '00'
    if re.search(r':\d$', t):
        t += '0'
    return t

PHONE_RE = re.compile(r'(?<!\d)1[3-9]\d{9}(?!\d)')
# v2.9.0：到店自取关键词（客户上门取货，无配送地址）
PICKUP_RE = re.compile(r'到店自[取提]|到店取|自[取提]|自己[来去]?取|来店[取拿提]|上门自[取提]')

def _cn_to_int(s):
    """中文/阿拉伯数字转整数（1~99），无法识别返回 0。"""
    s = str(s or '').strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    d = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
         '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
    if s == '十':
        return 10
    if '十' in s:
        a, b = s.split('十', 1)
        return (d.get(a, 1) if a else 1) * 10 + (d.get(b, 0) if b else 0)
    return d.get(s, 0)

def parse_message(raw):
    text = raw.strip()
    # 中文数量词归一：「两束/两个」→「2束/2个」，否则中文数字不参与数量正则匹配
    text = re.sub(r'两(?=[束支朵个盒份箱斤瓶杯扎])', '2', text)
    # v2.6.0：中文时刻归一（「晚上八点左右」→「晚上8点左右」），否则送达时间落到默认 18:00
    _cn = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
           '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}

    def _cn_hour(m):
        s = m.group(1)
        if s == '十':
            n = 10
        elif s.startswith('十'):
            n = 10 + _cn.get(s[1:], 0)
        elif '十' in s:
            a, b = s.split('十', 1)
            n = _cn.get(a, 1) * 10 + _cn.get(b, 0)
        else:
            n = _cn.get(s, 0)
        return '%d点%s' % (n, m.group(2) or '')

    text = re.sub(r'([零一二三四五六七八九十]{1,3})点(半|钟)?', _cn_hour, text)
    text = re.sub(r'(\d{1,2})点半', r'\1:30', text)
    r = {'receiver':'', 'phone':'', 'booker':'', 'address':'', 'door':'',
         'delivery':'', 'store':'其他', 'products':[], 'remark':'',
         'customer_message':'', 'fulfillment':'', 'original':text}
    # v2.10.0：微信「[位置] 商家名」——位置分享的名称即收货地址（正文常无地址标签或地址留空）
    loc_share = ''
    for _lm in re.finditer(r'\[(?:位置|定位|location|地图)\][ \t]*([^\n]+)', text):
        _cand = _lm.group(1).strip(' ，,')
        if _cand:
            loc_share = _cand
    segs = split_segments(text)
    # v2.9.0：到店自取订单（无配送地址；建单走 delivery_type=1 + 自提门店）
    if PICKUP_RE.search(text):
        r['fulfillment'] = 'pickup'

    m = PHONE_RE.search(text)
    r['phone'] = m.group(0) if m else ''

    def label_val(pattern):
        mm = re.search(pattern, text)
        return mm.group(1).strip() if mm else ''

    r['receiver'] = label_val(r'收\s*货\s*人?\s*(?:姓\s*名)?\s*[：:]\s*([^，,。;；\n]+)')
    # v2.7.0：微信原文常写「收货人姓名刘女士」（无冒号），旧版漏掉后靠电话前
    # 启发式抓到「士收货人」（「收货人电话」只剥掉「电话」留下「收货人」）。
    if not r['receiver']:
        r['receiver'] = label_val(r'收\s*货\s*人?\s*姓\s*名\s*([^，,。;；\n\d]{2,8})')
    if r['receiver']:
        r['receiver'] = re.sub(r'^(收货人?|联系人|客户|买家|订购人?|收件人?)', '', r['receiver']).strip() or r['receiver']
    # v2.10.0：① 冒号后只取同行内容 —— 旧版 \s* 会吞掉换行，把空地址标签的下一行
    # 「配送时间：10点前必须送到」误当地址；② 空/缺失时回退到微信位置分享名称。
    _m_la = re.search(r'地[ \t]*址[ \t]*[：:][ \t]*([^\n，,。;；]*)', text)
    labeled_addr = _m_la.group(1).strip() if _m_la else ''
    if not labeled_addr and loc_share:
        labeled_addr = loc_share
    # v2.6.0：备注取整行而非截到第一个逗号（祝福语常被中文逗号切断）
    # v2.8.0：区分「客户留言」（写 user_remark 打印留言框）与「内部备注」（仅 system_remark）；
    # 一行里可同时出现多个标签（如「客户留言：…；客服备注：…」），按标签边界切分。
    r['remark'] = ''
    r['customer_message'] = ''
    _rm_labels = r'(客户留言|买家留言|贺卡留言|贺卡写?|留言|客服备注|内部备注|订单备注|备注)'
    _rm_iter = re.finditer(
        r'(?:^|[，,；;。\n])\s*' + _rm_labels + r'[：:]\s*(.*?)'
        r'(?=(?:[，,；;。\n])\s*' + _rm_labels + r'[：:]|$)', text, re.S)
    for mm in _rm_iter:
        label, val = mm.group(1), mm.group(2).strip(' ；;，,')
        if not val:
            continue
        r['remark'] = val
        if re.search(r'留言|贺卡', label) or re.search(r'祝你|生日快乐|愿你|祝福|岁岁平安|万事如意', val):
            r['customer_message'] = val
    if not r['customer_message']:
        # 无标签的整行祝福语（客户聊天常见）整行留档，不被逗号切成半句，并写入打印留言框
        for line in text.splitlines():
            s = line.strip()
            if (4 <= len(s) <= 120
                    and re.search(r'祝你|生日快乐|愿你|祝福|岁岁平安|万事如意', s)
                    and not re.search(r'1[3-9]\d{9}|\d+\s*(?:束|支|朵|个|盒|份|元)', s)):
                r['remark'] = s
                r['customer_message'] = s
                break
    r['booker'] = label_val(r'预\s*定\s*人[：:]?\s*(1[3-9]\d{9})')

    # 收货人启发式
    if not r['receiver']:
        for i, seg in enumerate(segs):
            if re.fullmatch(r'(号码|电话|手机号?)[：:]?\s*1[3-9]\d{9}', seg):
                for k in range(i-1, -1, -1):
                    prev = segs[k]
                    if len(prev) <= 6 and not re.search(r'\d', prev):
                        r['receiver'] = prev
                        break
                    if len(prev) > 8:
                        break
                if r['receiver']:
                    break
        if not r['receiver'] and r['phone']:
            idx = text.find(r['phone'])
            pre = re.sub(r'[，,。;；:：\s]', '', text[max(0, idx-16):idx])
            # v2.7.0：循环剥离「收货人电话/订货人电话/联系人手机号」等完整标签，
            # 旧版只剥「电话」留下尾部「收货人」，再截 4 字就得到「士收货人」。
            _label_tail = (r'(?:(?:收货人?|联系人|客户|买家|订购人?|订货人|预定人|'
                           r'收件人|姓名)(?:的)?(?:号码|电话|手机号?)?'
                           r'|(?:号码|电话|手机号?))$')
            for _ in range(4):
                _pre2 = re.sub(_label_tail, '', pre)
                if _pre2 == pre:
                    break
                pre = _pre2
            pre = re.sub(r'(叫|送|给)$', '', pre)
            nm = re.search(r'[\u4e00-\u9fa5A-Za-z]{2,4}$', pre)
            if nm:
                r['receiver'] = nm.group(0)

    # 地址启发式
    addr_keys = re.compile(r'小区|花园|广场|大厦|国际|公馆|公寓|家园|庭院|社区|街道|路|街|巷|道|号楼|栋|幢|单元|室|期|苑|湾|城|中心|村|庄|院|楼|酒店|饭店|宾馆|酒楼')
    if not labeled_addr:
        best = ''
        for seg in segs:
            cand = seg
            if r['phone'] and r['phone'] in seg:
                cand = re.sub(r'(号码|电话|手机号?|收货人?)', '', seg.replace(r['phone'], ''))
            if r['receiver'] and cand.startswith(r['receiver']):
                cand = cand[len(r['receiver']):]
            cand = cand.strip()
            if not cand or len(cand) < 4 or cand == r['receiver']:
                continue
            # v2.10.0：带字段标签的行（配送时间/电话/备注等）绝不参与地址启发式
            if re.match(r'^(配送时间|送达时间|期望送达|预约时间|送货时间|收货人|订货人|预定人|电话|手机号?|备注|留言|贺卡)', cand):
                continue
            if addr_keys.search(cand) and len(cand) > len(best):
                best = cand
        labeled_addr = best
    if labeled_addr:
        addr = labeled_addr
        dm = re.search(r'[0-9一二三四五六七八九十]+\s*号楼|[0-9一二三四五六七八九十]+\s*[栋幢座]|[0-9一二三四五六七八九十]+\s*单元|[0-9]{1,4}\s*室|[0-9]{1,3}\s*楼', addr)
        if dm:
            start = addr.find(dm.group(0))
            r['door'] = addr[start:].strip(' ，,、-—')
            addr = addr[:start]
        addr = re.sub(r'^(送|寄|发货|送到|送往|发到|发往|地址在|地址是)', '', addr)
        addr = re.sub(r'(送过来|送达|送到|送一下|麻烦送|请送|发货|寄给|收)$', '', addr)
        r['address'] = addr.strip(' ，,、-—')

    # 期望送达：有「配送时间/送达时间」标签时只在该行内解析，避免把聊天头部的日期当送达日
    dl_labeled = label_val(r'(?:配送时间|送达时间|期望送达|预约时间)[：:]\s*([^\n]+)')
    dl_text = dl_labeled or text
    tm = re.search(r'(今天|今日|明天|明日|后天)?\s*(上午|早上|中午|下午|晚上|夜里)|(立即|尽快|马上|加急)', dl_text)
    hm2 = re.search(r'[01]?\d[:：点][0-5]?\d?分?', dl_text)
    am = re.search(r'(\d{1,2})月(\d{1,2})[号日]', dl_text)
    absday = ('%s月%s号' % (am.group(1), am.group(2))) if am else ''
    if tm and tm.group(3):
        r['delivery'] = '立即送达'
    elif tm or (absday and hm2):
        if tm:
            day = absday or (tm.group(1) or '今天').replace('今日', '今天').replace('明日', '明天')
            part = tm.group(2).replace('早上', '上午').replace('夜里', '晚上')
        else:
            day, part = absday, ''
        r['delivery'] = day + part
        if hm2:
            # v2.6.1：区间时刻（如「晚上6点半到7点之间」）只取起点作为期望送达时刻，
            # 不加「前」——否则核对清单显示「6:30前」被误读成截止时刻；区间原话仍在 original/备注留档
            is_interval = bool(re.search(r'\d{1,2}[:：点]\d{0,2}\s*(?:到|至|-|~)\s*\d{1,2}[:：点]\d{0,2}\s*之?间?', dl_text))
            r['delivery'] += ' ' + norm_time(hm2.group(0)) + ('' if is_interval else '前')
    elif hm2:
        r['delivery'] = '指定时间 ' + norm_time(hm2.group(0))
    else:
        r['delivery'] = '立即送达'

    # 商品（同一段文本只产出一条商品，避免把一束花拆成多条）
    # v2.7.0：商品名允许括号内的「，、」和更长名称（完整花束规格常超 20 字）
    prod_re1 = re.compile(r'([\u4e00-\u9fa5A-Za-z0-9＋+\(\)（），、]{2,60}?)\s*[xX*×by]\s*(\d{1,3})\s*(束|支|朵|个|盒|份|箱|斤|瓶|杯|扎)?')
    prod_re2 = re.compile(r'(\d{1,3})\s*(束|支|朵|个|盒|份|箱|斤|瓶|杯|扎)\s*的?\s*([\u4e00-\u9fa5]{2,15})')
    prod_re3 = re.compile(r'([\u4e00-\u9fa5]{2,15})\s*(\d{1,3})\s*(束|支|朵|个|盒|份|箱|斤|瓶|杯|扎)')
    # v2.10.0：花篮/花束常按「对」计价（一对=2 个），「两对花篮」→ 花篮 x4个
    prod_pair_re = re.compile(r'^([0-9一二两三四五六七八九十]{1,2})\s*对\s*([\u4e00-\u9fa5]{0,6}?(?:花篮|花束|花圈|花牌|绿植|盆栽))$')
    consumed = {r['receiver'], r['phone'], r['booker'], r['address'], r['door'], r['remark'], labeled_addr}
    price_re = re.compile(r'(\d+(?:\.\d+)?)\s*元')
    for idx, seg in enumerate(segs):
        if not seg or seg in consumed:
            continue
        if r['phone'] and r['phone'] in seg:
            continue
        # v2.10.0：「两对花篮」等按对计数的商品 → 换算为个数（1 对 = 2 个）
        _mp = prod_pair_re.match(seg.strip())
        if _mp and not re.search(r'号码|电话|手机|地址|收货', seg):
            _n = _cn_to_int(_mp.group(1))
            if _n > 0:
                r['products'].append({'name': _mp.group(2), 'qty': '%d个' % (_n * 2), 'price': None})
                consumed.add(seg)
                continue
        # v2.8.0：无显式 xN 的详细花材组合（「红玫瑰19枝+满天星1扎+尤加利2枝」）
        # 优先直接作为商品栏内容，不被数量正则拆成单个花材
        combo_tokens = set(FLOWER_TOKEN_RE.findall(seg))
        if (len(combo_tokens) >= 2 and FLOWER_COUNT_RE.search(seg)
                and re.search(r'[+＋、&＆]|加|配', seg) and len(seg) <= 80
                and not re.search(r'[xX*×]\s*\d', seg)
                and not re.search(r'号码|电话|手机|地址|收货', seg)):
            pm = price_re.search(seg)
            price = float(pm.group(1)) if pm else None
            r['products'].append({'name': seg[:60], 'qty': '1', 'price': price,
                                  'spec': seg, 'direct_material': True,
                                  'materials': describe_flower_materials(seg)})
            consumed.add(seg)
            continue
        item = None
        m1 = prod_re1.search(seg) if not re.search(r'号码|电话|手机|地址|收货', seg) else None
        m2 = prod_re2.search(seg)
        m3 = prod_re3.search(seg)
        if m1:
            item = (m1.group(1), m1.group(2) + (m1.group(3) or ''))
        elif m2:
            item = (m2.group(3), m2.group(1) + m2.group(2))
        elif m3:
            item = (m3.group(1), m3.group(2) + m3.group(3))
        if item:
            pm = price_re.search(seg)
            price = float(pm.group(1)) if pm else None
            # v2.6.0：价格常因空格单独成段（「花束 82元」被切成两段），补扫紧邻的价格段
            if price is None and idx + 1 < len(segs):
                pm2 = re.fullmatch(r'(\d+(?:\.\d+)?)元', segs[idx + 1])
                if pm2:
                    price = float(pm2.group(1))
                    consumed.add(segs[idx + 1])
            r['products'].append({'name': item[0], 'qty': item[1], 'price': price})
        elif re.search(r'备注|留言|贺卡', seg) and not r['remark']:
            rm = re.sub(r'^(订单)?(客户|买家)?(备注|留言|贺卡写?|贺卡)[:：]?', '', seg).strip('“”"\' ')
            if rm:
                r['remark'] = rm
                if re.search(r'留言|贺卡', seg):
                    r['customer_message'] = rm
        elif 3 <= len(seg) <= 30 and not r['remark'] \
                and not re.search(r'今天|今日|明天|明日|后天|上午|早上|中午|下午|晚上|夜里|立即|尽快|马上|加急|送过来|送达|送到|发货|寄', seg) \
                and re.search(r'贺|祝|写|卡|留言|愿|要求|轻放|易碎', seg, re.I):
            r['remark'] = seg
            if re.search(r'贺|祝|留言|愿', seg):
                r['customer_message'] = seg
    # v2.8.0：详细花材组合直接填入订单商品栏（spec/name），并标记 direct_material
    # 防止 lookup_goods 用商品库通用名覆盖客户指定的花材明细
    mat_labels = re.compile(r'^(商品材料|花材(?:组合|清单)?|材料|配置|规格|主材|辅材)[:：]?')
    mat_parts = []
    for i, seg in enumerate(segs):
        m_mat = mat_labels.match(seg)
        if not m_mat and not mat_parts:
            continue
        if m_mat:
            material = mat_labels.sub('', seg).strip()
        else:
            if (re.match(r'^(备注|留言|贺卡|地址|电话|配送时间|送达时间|商品|客户|收货人)', seg)
                    or (r['phone'] and r['phone'] in seg)
                    or re.search(r'\d+\s*元|今天|明天|上午|下午|晚上', seg)):
                break
            material = seg
        if not material or len(material) > 80:
            break
        mat_parts.append(material)
        if not m_mat and not FLOWER_TOKEN_RE.search(material):
            break
    combo = '、'.join(m for m in mat_parts if m)
    if combo:
        mat_only = re.compile(r'满天星|尤加利|配草|绿叶|满天|星|尤加|百合|康乃馨|桔梗|绣球')
        for p in list(r['products']):
            nm = p.get('name') or ''
            if nm and (nm in combo or re.search(mat_only, nm)):
                r['products'].remove(p)
        if r['products']:
            spec = ('；'.join(x for x in [r['products'][0].get('spec', ''), combo] if x))
            r['products'][0]['spec'] = spec
            r['products'][0]['direct_material'] = True
            r['products'][0]['materials'] = describe_flower_materials(combo)
        else:
            r['products'].append({'name': combo[:60], 'qty': '1', 'price': None,
                                  'spec': combo, 'direct_material': True,
                                  'materials': describe_flower_materials(combo)})
    if not r['products']:
        for seg in segs:
            if re.search(r'花束|玫瑰|百合|康乃馨|向日葵|绣球|花篮|蛋糕|礼盒|花材|永生花|香皂花', seg) \
                    and len(seg) <= 25 and (not r['phone'] or r['phone'] not in seg):
                kw = re.search(r'(开业花篮|花篮|花束|玫瑰|百合|康乃馨|向日葵|绣球|蛋糕|礼盒|花材|永生花|香皂花)', seg)
                name = kw.group(1) if (kw and (seg.startswith('【') or len(seg) > 8)) else seg
                r['products'].append({'name': name, 'qty': '1', 'price': None})
    # 无标签的详细花材组合（「红玫瑰19枝+白色满天星1扎+尤加利2枝」）直接成为唯一商品
    if not r['products']:
        for seg in segs:
            tokens = set(FLOWER_TOKEN_RE.findall(seg))
            if (len(tokens) >= 2 and FLOWER_COUNT_RE.search(seg)
                    and re.search(r'[+＋、&＆]|加|配', seg) and len(seg) <= 80
                    and (not r['phone'] or r['phone'] not in seg)):
                r['products'].append({'name': seg[:60], 'qty': '1', 'price': None,
                                      'spec': seg, 'direct_material': True,
                                      'materials': describe_flower_materials(seg)})
                break
    if r['receiver']:
        cleaned = re.sub(r'^(收货人?|联系人|客户|买家|订购人?|收件人?)', '', r['receiver']).strip()
        # v2.6.0：启发式会把电话前的「有电梯/顶楼」并入姓名，这里剥离设施性前缀
        cleaned = re.sub(r'^(?:(?:有|带)?电梯|顶楼|楼上|楼下)', '', cleaned).strip(' 的，,')
        if cleaned and len(cleaned) >= 2:
            r['receiver'] = cleaned
    return r

# ============ 二、逐项核对 ============
def verify(order):
    orig = order['original']
    checks = []

    def add(item, ok, detail):
        checks.append((item, ok, detail))

    if order.get('fulfillment') == 'pickup':
        # v2.9.0：到店自取不核对配送地址；电话/收货人缺省按占位值处理
        add('取货方式', True, '客户到店自取')
        add('手机号', (not order['phone']) or order['phone'] in orig,
            order['phone'] or '未提供（占位：门店电话）')
        add('收货人', (not order['receiver']) or order['receiver'] in orig,
            order['receiver'] or '未提供（占位：客户）')
        add('自提时间', bool(order['delivery']), order['delivery'])
    else:
        add('手机号', bool(order['phone']) and order['phone'] in orig, order['phone'] or '未识别')
        add('收货人', bool(order['receiver']) and order['receiver'] in orig, order['receiver'] or '未识别')
        add('地址', bool(order['address']) and order['address'][:4] in orig, order['address'] or '未识别')
        add('门牌号', (not order['door']) or order['door'] in orig.replace(' ', ''), order['door'] or '无')
        add('期望送达', bool(order['delivery']), order['delivery'])
    if order['products']:
        for p in order['products']:
            if p.get('direct_material'):
                # 详细花材组合由多段拼接/规范化，按花材词逐项与原消息核对
                mats = set(FLOWER_TOKEN_RE.findall(p.get('spec') or p['name']))
                name_ok = bool(mats) and all(m in orig for m in mats)
                qty_ok = True
            else:
                name_ok = p['name'] in orig
                qty_base = re.sub(r'[束支朵个盒份箱斤瓶杯扎]', '', p['qty'])
                # v2.9.0：未写数量的商品默认 qty=1，不再要求原文出现「1」
                # v2.10.0：「两对花篮」按对计数，个数=对数×2，原文只有对数
                qty_ok = (qty_base in orig or qty_base == '1'
                          or (qty_base.isdigit() and int(qty_base) % 2 == 0 and '对' in orig))
            add('商品: ' + p['name'], name_ok and qty_ok, 'x' + p['qty'] + ('' if p['price'] is None else ' 单价' + str(p['price']) + '元'))
    else:
        add('商品明细', False, '未识别到商品，请人工补充')
    add('订单备注', (not order['remark']) or order['remark'] in orig, order['remark'] or '无')
    if order.get('customer_message'):
        add('客户留言(打印)', order['customer_message'] in orig, order['customer_message'])
    return checks

# ============ 三、CDP 浏览器驱动（懒加载 + 单连接 + awaitPromise） ============
_cdp = None             # 懒加载的 cdp 模块（纯解析路径不再依赖 CDP 文件存在）
_client = None
_origin_url = None
_page_target_id = None

def _load_cdp():
    global _cdp
    if _cdp is None:
        spec = importlib.util.spec_from_file_location('_wb_cdp', CDP)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _cdp = mod
    return _cdp

def _pick_page(client):
    """挑选要驱动的标签页。

    v2.7.1：旧实现固定取 pages[0]。多标签场景下（遗留的麦芽田页 + WorkBuddy 页）
    会驱动到错误标签页，还原时把「另一个」标签页带回 WorkBuddy，
    用户看到的页面仍停在麦芽田。选页规则：
      1) 上次驱动的 target 仍在 → 继续用它（还原必须回到同一个标签页）；
      2) 非麦芽田域名的标签页（用户当前页）；
      3) WorkBuddy 外壳页；
      4) 兜底取第一个。"""
    pages = client.list_pages()
    if not pages:
        return None
    if _page_target_id:
        for p in pages:
            if p.get('id') == _page_target_id:
                return p
    for p in pages:
        url = p.get('url') or ''
        if DOMAIN not in url:
            return p
    for p in pages:
        if _is_wb_shell(p.get('url') or ''):
            return p
    return pages[0]

def _client_conn():
    """惰性建立到唯一页面的复用连接。
    v2.2.1 修复「建单后回不到首页」：
    - 连接时当前页在麦芽田域名 → 说明标签页已被之前的建单占用（daemon/崩溃遗留），
      改用持久化记录的真实来源页，而不是把麦芽田误记为原页面导致永不还原；
    - 当前页不在麦芽田 → 记录为来源页并持久化（进程结束后仍可补偿还原）。"""
    global _client, _page_target_id, _origin_url, _cdp
    if _client is not None:
        return _client
    _cdp = _load_cdp()
    client = _cdp.CDPClient()
    if not client.is_alive():
        subprocess.run([PY, START], capture_output=True, timeout=40)
    page = _pick_page(client)
    if not page:
        raise RuntimeError('浏览器没有可用标签页，无法连接')
    client.connect_page(page['id'])
    client.target_id = page['id']
    _page_target_id = page['id']
    cur = client.page_url() or ''
    if DOMAIN in cur:
        _origin_url = _wb_clean_url(_load_origin()) or ''
    else:
        _origin_url = _wb_clean_url(cur)
        _save_origin(_origin_url)
    _client = client
    return client

def evaluate_async(js_expr, timeout_s=20):
    """单次 Runtime.evaluate + awaitPromise：一次往返直接拿 Promise 结果。
    改进2：取代"注入 + 0.25s 轮询 window 全局变量"的两段式等待。"""
    client = _client_conn()
    res = client.send('Runtime.evaluate', {
        'expression': js_expr,
        'returnByValue': True,
        'awaitPromise': True,
        'userGesture': True,
    }, timeout=timeout_s)
    if res.get('exceptionDetails'):
        exc = res['exceptionDetails']
        raise RuntimeError('JS 执行异常：%s' % (exc.get('exception', {}).get('description') or exc.get('text')))
    return (res.get('result') or {}).get('value')

def cdp_eval(js_code):
    """同步 JS 求值（登录表单注入等不需要等待 Promise 的场景）。"""
    client = _client_conn()
    res = client.evaluate(js_code)
    val = res.get('value')
    return '' if val is None else val

ORIGIN_FILE = os.path.join(os.path.expanduser('~'), '.workbuddy', '.myt_origin.json')

def _is_wb_shell(url):
    """WorkBuddy 客户端外壳页面（Electron renderer）。"""
    return bool(url) and url.startswith('file:') and 'renderer/index.html' in url

def _wb_clean_url(url):
    """来源页统一存**去掉 query 的外壳地址**。
    带 wbSeedToken/accountSnapshot 的完整 URL 在版本升级或切换账号后失效，
    实测不带参数也能直接加载到 WorkBuddy 新任务首页。"""
    if not url:
        return ''
    base = url.split('?')[0]
    return base if _is_wb_shell(base) else url

def _current_wb_home_url():
    """当前安装版本的 WorkBuddy 外壳页（新任务首页）地址。

    v2.7.1：来源页记录（内存 + .myt_origin.json）都丢失时，
    还原流程必须有兜底目标，否则直接放弃 → 页面永久停在麦芽田。"""
    root = 'D:/wb/WorkBuddy/versions'
    try:
        kids = [d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))]
        if not kids:
            return ''
        ver = max(kids, key=lambda d: os.path.getmtime(os.path.join(root, d)))
        p = os.path.join(root, ver, 'resources', 'app.asar', 'renderer', 'index.html')
        if os.path.exists(p):
            return 'file:///%s' % p.replace('\\', '/')
    except Exception:
        pass
    return ''

def _wb_fallback_home_url(saved):
    """保存的来源页版本目录已不存在（应用升级/迁移）→ 用当前安装版本的外壳地址。"""
    import re
    m = re.search(r'versions/([^/]+)/resources/app\.asar/renderer/index\.html', saved or '')
    root = 'D:/wb/WorkBuddy/versions'
    cand = None
    if m:
        ver = m.group(1)
        if os.path.isdir(os.path.join(root, ver)):
            return saved
        try:
            kids = [d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))]
            if kids:
                cand = max(kids, key=lambda d: os.path.getmtime(os.path.join(root, d)))
        except Exception:
            cand = None
    else:
        try:
            kids = [d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))]
            if kids:
                cand = max(kids, key=lambda d: os.path.getmtime(os.path.join(root, d)))
        except Exception:
            cand = None
    if cand:
        return 'file:///%s/%s/resources/app.asar/renderer/index.html' % (root, cand)
    return ''

def _save_origin(url):
    """把真实来源页（WorkBuddy 外壳页，去 query）持久化，供后续进程补偿还原。"""
    url = _wb_clean_url(url)
    if not url or DOMAIN in url:
        return
    try:
        d = os.path.dirname(ORIGIN_FILE)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with open(ORIGIN_FILE, 'w', encoding='utf-8') as f:
            json.dump({'url': url, 'ts': time.time()}, f)
    except Exception:
        pass

def _load_origin():
    try:
        with open(ORIGIN_FILE, encoding='utf-8') as f:
            return json.load(f).get('url') or ''
    except Exception:
        return ''

def _restore_once(target):
    """执行一次还原，返回 (ok, reason)。reason 非空表示连接层异常，需要重建后重试。"""
    cur = _client.page_url() or ''
    if cur.split('?')[0] == target or cur.startswith(target):
        return True, ''
    targets = [target]
    fb = _wb_fallback_home_url(target)
    if fb and fb not in targets:
        targets.append(fb)
    for t in targets:
        if _client.navigate(t, timeout=18):
            return True, ''
    # 兜底：CDP 历史里最近的 WorkBuddy 外壳页
    try:
        h = _client.send('Page.getNavigationHistory', timeout=5)
        idx = h.get('currentIndex') or 0
        entries = (h.get('entries') or [])[:idx]
        for e in reversed(entries):
            if _is_wb_shell(e.get('url', '')):
                _client.send('Page.navigateToHistoryEntry', {'entryId': e['id']}, timeout=8)
                time.sleep(1.5)
                if _is_wb_shell(_client.page_url() or ''):
                    return True, ''
    except Exception as e:
        return False, str(e)
    return False, '导航未生效'

def restore_origin_page(keep_connection=False, attempts=3):
    """建单结束把标签页还原到进入脚本前的页面（WorkBuddy 新任务首页）。
    v2.2.1：来源页持久化自愈 + 失败保留记录下次补偿；
    v2.4.1：校验导航确实切换到了新文档；来源页版本失效时自动兜底当前版本；
            先试外壳地址，再兜底 CDP 历史中的 WorkBuddy 页面；
    v2.6.2：_client 为 None 时先重建连接再还原；
    v2.7.1（本次修复）：把「连接失效」和「目标缺失」两条断路补上——
      · 旧实现只要 websocket 一失效（浏览器重启/标签页崩溃/网络抖动），
        page_url() 抛异常后整个还原流程直接退出，页面永久停在麦芽田，
        而所谓「下次运行补偿」在没有下一单时永远不会发生；
      · 来源页记录（内存 + .myt_origin.json）都丢失时目标为空，旧实现
        直接 return False，同样把页面丢在麦芽田。
      现在：连接异常 → 丢弃旧连接重建后重试（最多 attempts 次）；
            目标为空 → 兜底用当前安装版本的 WorkBuddy 外壳页。"""
    global _client, _origin_url
    target = _wb_clean_url(_origin_url or _load_origin())
    if not target:
        # v2.7.1：来源页记录丢失 → 用当前安装版本的外壳页兜底
        target = _wb_fallback_home_url('') or _current_wb_home_url()
        if target:
            print('  [info] 来源页记录缺失，改用当前版本 WorkBuddy 首页兜底')
    if not target:
        print('  [warn] 页面还原失败：找不到 WorkBuddy 来源页')
        return False
    last = ''
    try:
        for attempt in range(attempts):
            if _client is None:
                try:
                    _client_conn()   # 内部会探测/重启浏览器，并从持久化 origin 恢复来源页
                except Exception as e:
                    last = '重建连接失败：%s' % e
                    print('  [warn] 还原前重建连接失败：%s' % e)
                    time.sleep(1.0)
                    continue
            try:
                ok, why = _restore_once(target)
            except Exception as e:
                # v2.7.1：连接层异常（websocket 已死）→ 丢弃旧连接，下一轮重建
                last = str(e)
                print('  [warn] 页面还原异常：%s（丢弃旧连接后重试）' % e)
                try:
                    _client.close()
                except Exception:
                    pass
                _client = None
                time.sleep(1.0)
                continue
            if ok:
                try:
                    final = _client.page_url() or target
                except Exception:
                    final = target
                _origin_url = _wb_clean_url(final) or target
                _save_origin(_origin_url)
                print('已还原进入脚本前的页面（WorkBuddy 新任务首页）')
                return True
            last = why or '导航未生效'
            print('  [warn] 页面还原未生效（%s），重试 %d/%d' % (last, attempt + 1, attempts))
            try:
                _client.close()
            except Exception:
                pass
            _client = None
            time.sleep(1.0)
        print('  [warn] 页面还原失败：%s（已保留记录，下次运行补偿还原）' % last)
        _save_origin(target)
        return False
    finally:
        if not keep_connection:
            try:
                _client.close()
            except Exception:
                pass
            _client = None

def ensure_browser():
    """确保 CDP 浏览器可用（连接即验证，不重复起浏览器）。"""
    _client_conn()

LOGIN_JS = """
(function(){
  function sv(sel,val){var el=document.querySelector(sel);if(!el)return;
    var proto=el.tagName==='TEXTAREA'?window.HTMLTextAreaElement.prototype:window.HTMLInputElement.prototype;
    var d=Object.getOwnPropertyDescriptor(proto,'value');if(d&&d.set)d.set.call(el,val);else el.value=val;
    el.dispatchEvent(new Event('input',{bubbles:true}));}
  sv('input[name=username]', __ACCOUNT__); sv('input[name=password]', __PASSWORD__);
  var btn=document.querySelector('#submitAccount')||document.querySelector('button[type=submit]');
  if(btn)btn.click(); return 'submitted';
})()
"""

def ensure_on_site():
    """改进2：只确保浏览器停在麦芽田域名，不发任何探测请求。"""
    client = _client_conn()
    cur = client.page_url() or ''
    if DOMAIN not in cur:
        client.navigate(MYT_HOME, timeout=25)
    return client

def do_login():
    """用凭据重新登录。凭据缺失时给出明确指引（改进1）。"""
    global ACCOUNT, PASSWORD
    if not (ACCOUNT and PASSWORD):
        ACCOUNT, PASSWORD = _load_credentials()
    if not (ACCOUNT and PASSWORD):
        print('登录失败：未配置麦芽田凭据。请设置环境变量 MYT_ACCOUNT/MYT_PASSWORD，'
              '或创建凭据文件 %s' % CRED_FILE)
        return False
    client = _client_conn()
    if DOMAIN not in (client.page_url() or ''):
        client.navigate(MYT_HOME, timeout=25)
    if '/login' not in (client.page_url() or ''):
        client.navigate(MYT_LOGIN, timeout=20)
    js = LOGIN_JS.replace('__ACCOUNT__', json.dumps(ACCOUNT)).replace('__PASSWORD__', json.dumps(PASSWORD))
    cdp_eval(js)
    deadline = time.time() + 20
    while time.time() < deadline:
        time.sleep(0.6)
        if '/login' not in (client.page_url() or ''):
            print('自动登录成功')
            return True
    print('登录失败：可能需要图形验证码，请手动在浏览器登录后重试')
    return False

def ensure_login():
    """改进2：站点检查 + 仅当已停在登录页时才登录；登录态由首个真实请求校验。
    （旧版每次都发 /order/map/?query=x 探针，白耗一次完整往返。）"""
    client = ensure_on_site()
    if '/login' in (client.page_url() or ''):
        return do_login()
    return True

# ============ 四、页面内 API 请求（awaitPromise 单往返 + 登录态自愈） ============
def fetch_via_page(method, path_and_query, body=None, timeout_s=15):
    """改进2+3：一次 evaluate + awaitPromise 直接拿响应；不共享任何 window 全局变量。
    所有插值经 json.dumps 转义（杜绝 JS 注入面）。"""
    method_js = json.dumps(method)
    path_js = json.dumps(path_and_query)
    body_js = ('body: ' + json.dumps(body)) if body else ''
    js = (
        "(function(){"
        "return fetch(%s,{method:%s,credentials:'include',"
        "headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8','X-Requested-With':'XMLHttpRequest'},%s})"
        ".then(function(r){return r.text();})"
        ".then(function(t){return t.slice(0,200000);});})()"
    ) % (path_js, method_js, body_js)
    try:
        return evaluate_async(js, timeout_s=timeout_s + 5) or ''
    except Exception as e:
        return json.dumps({'err': str(e)})

def _looks_logged_out(data):
    """响应是否表明登录态失效：返回 HTML（被重定向到登录页）或页面停在 /login/。"""
    if data is None or data == '':
        return False   # 空响应交给调用方按异常处理，不误触发登录
    if isinstance(data, str) and data.lstrip()[:1] == '<':
        return True
    try:
        client = _client_conn()
        if '/login' in (client.page_url() or ''):
            return True
    except Exception:
        pass
    return False

def _api_request(method, path_and_query, body=None, timeout_s=15):
    """单次 API 请求；检测到登录态失效时自动重登并重试一次。"""
    data = fetch_via_page(method, path_and_query, body=body, timeout_s=timeout_s)
    if _looks_logged_out(data):
        print('  登录态已失效，自动重新登录...')
        if do_login():
            data = fetch_via_page(method, path_and_query, body=body, timeout_s=timeout_s)
    return data

def js_fetch_get(path_and_query, retries=1):
    data = _api_request('GET', path_and_query)
    try:
        j = json.loads(data or 'null')
        if isinstance(j, dict) and 'err' in j and retries > 0:
            print('  [warn] 页面请求失败，重连后台重试...')
            ensure_on_site()
            return js_fetch_get(path_and_query, retries - 1)
    except Exception:
        pass
    return data


ADDR_ALIAS_FILE = os.path.join(os.path.expanduser('~'), '.workbuddy', '.myt_addr_alias.json')


def _load_addr_alias():
    """v2.10.0：地址别名表（位置分享名/工商登记名/简称 → 可解析的正式地址）。
    文件：~/.workbuddy/.myt_addr_alias.json，JSON 对象 {别名: 正式地址}。"""
    try:
        with open(ADDR_ALIAS_FILE, encoding='utf-8') as f:
            d = json.load(f)
        return {str(k).strip(): str(v).strip() for k, v in (d or {}).items() if k and v}
    except Exception:
        return {}


def _alpha_only(s):
    return re.sub(r'[^\u4e00-\u9fa5A-Za-z]', '', s or '')


def _lcs_str(a, b):
    """两串的最长公共子串（字符串短，DP 足够快）。"""
    if not a or not b:
        return ''
    best, end = 0, 0
    dp = [0] * (len(b) + 1)
    for i, ca in enumerate(a, 1):
        prev = 0
        for j, cb in enumerate(b, 1):
            cur = dp[j]
            dp[j] = prev + 1 if ca == cb else 0
            if dp[j] > best:
                best, end = dp[j], j
            prev = cur
    return b[end - best:end]


def _lcs_len(a, b):
    return len(_lcs_str(a, b))


# 纯行政区划锚点（只有省市区/街道/镇村，没有具体地点名）不算有效匹配
_ADMIN_ONLY_RE = re.compile(r'^[\u4e00-\u9fa5]{0,10}?(?:省|市|区|县|街道|镇|乡|社区|村)$')


_REGION_PREFIX_RE = re.compile(r'^(四川省?|南充市?|顺庆区?|高坪区?|嘉陵区?|西充县?|南部县?|营山县?|蓬安县?|仪陇县?|阆中市?)')
_ORG_SUFFIX_RE = re.compile(r'(有限责任公司|股份有限公司|有限公司|公司|工作室|经营部|商行|门市部?)$')


def _org_core(target_alpha):
    """单位名称（以公司/工作室等结尾）返回去掉地区前缀与机构后缀的核心字号；否则返回空串。"""
    # 已带门牌/道路的完整地址（如「…府荆中路二段33号…有限公司」）不是纯单位名，不做字号匹配
    if re.search(r'(?:路|街|巷|道|号|栋|幢|单元|室|层|楼|小区|花园|广场|大厦|公寓|村|组)',
                 target_alpha or ''):
        return ''
    if not _ORG_SUFFIX_RE.search(target_alpha or ''):
        return ''
    s = target_alpha
    for _ in range(3):
        s2 = _REGION_PREFIX_RE.sub('', s)
        if s2 == s:
            break
        s = s2
    return _ORG_SUFFIX_RE.sub('', s)


def _extract_road(text):
    """从地址中抽取道路名与剩余部分：「南充市顺庆区荆溪街道府荆中路二段33号」→（「府荆中路」，「二段33号」）。"""
    q = re.sub(r'[\s()（）]', '', text or '')
    q = re.sub(r'^(四川省)?(南充市)?', '', q)
    q = re.sub(r'^[\u4e00-\u9fa5]{1,4}?(?:区|县|市)', '', q)
    q = re.sub(r'^[\u4e00-\u9fa5]{1,4}?(?:街道|镇|乡)', '', q)
    m = re.match(r'([\u4e00-\u9fa5]{1,6}?(?:大道|路|街|巷|道))(.*)$', q)
    if not m:
        return '', ''
    return m.group(1), m.group(2)


def resolve_address(order, city=None):
    city = city or DEFAULT_CITY
    adcode = CITY_ADCODE.get(city, '')
    region = '&region=' + adcode if adcode else ''
    query = (order['address'] or '') + (order['door'] or '')
    q = query.replace(' ', '') or order['original'][:12]
    # v2.10.0：先查别名表（位置分享的商家名/工商登记名地图库常无 POI，用正式地址解析）
    _alias = _load_addr_alias()
    _alias_addr = _alias.get(q) or _alias.get((order.get('address') or '').strip())
    if _alias_addr:
        order = dict(order)
        order['address'], order['door'] = _alias_addr, ''
        query = _alias_addr
        q = _alias_addr.replace(' ', '')
    raw = js_fetch_get('/order/map/?query=%s&use_gcj02=1%s&f=json' % (_urlenc(q), region))
    j = raw if isinstance(raw, dict) else None
    if j is None:
        try:
            j = json.loads(raw)
        except Exception:
            return None, '地址接口返回异常'
    if j.get('errno') != 1:
        return None, '地址解析失败: ' + str(j.get('message', j.get('msg', '')))
    pois = j.get('data') or []
    # 定位校验：所有候选必须落在目标城市
    pois = [p for p in pois if city in (p.get('city') or '')]
    if not pois:
        return None, '未在%s区域内找到该地址（定位已强制%s，请核对地址）' % (city, city)
    target = (order['address'] + order['door']).replace(' ', '')
    target_alpha = _alpha_only(target)
    org_core = _org_core(target_alpha)
    door = (order.get('door') or '').replace(' ', '')
    want_b = re.search(r'(\d{1,3})\s*栋', door)
    want_u = re.search(r'(\d{1,3})\s*单元', door)
    def score(p):
        s = (p.get('name', '') + p.get('address', ''))
        v = difflib.SequenceMatcher(None, target, s).ratio() + (0.3 if order['address'] and order['address'][:4] in s else 0)
        # 楼栋/单元优先于纯文本相似度：命中门牌楼栋 +2.0、单元 +1.0，明确不符扣分
        nm = p.get('name', '')
        got_b = re.search(r'(\d{1,3})\s*栋', nm)
        got_u = re.search(r'(\d{1,3})\s*单元', nm)
        if want_b:
            if got_b and int(got_b.group(1)) == int(want_b.group(1)):
                v += 2.0
            elif got_b:
                v -= 2.0
        if want_u:
            if got_u and int(got_u.group(1)) == int(want_u.group(1)):
                v += 1.0
            elif got_u:
                v -= 1.0
        return v

    def _is_match(p):
        """v2.10.0：候选必须与目标地址有真实文字锚点，杜绝旧版纯相似度把
        「配送时间…」选成「10点酒吧」、把「润庭雅筑」选成「翠庭雅筑」这类错配。"""
        pname = _alpha_only(p.get('name') or '')
        blurb = pname + _alpha_only(p.get('address') or '')
        if org_core:
            # 单位名称：候选必须完整包含字号（或候选字号本身被目标完整包含）
            return org_core in blurb or (len(pname) >= 3 and pname in org_core)
        # 街道/镇/乡/村等行政区划级 POI 太粗（如「荆溪街道」「荆溪街道办事处」只到街道办），
        # 或最长公共子串只是「XX市/区/街道」这类行政区划锚点，都不算真实匹配，
        # 让带门牌的地址走道路级定位，坐标更贴近实际门牌
        if re.search(r'(?:街道|镇|乡|村|社区|委员会|办事处|政府|居委会|村委会|派出所|服务中心)(?:办事处)?$', pname):
            return False
        anchor = max((_lcs_str(pname, target_alpha),
                      _lcs_str(_alpha_only(p.get('address') or ''), target_alpha)), key=len)
        # 2 字锚点太松（「荆溪宾馆」对「荆溪街道…」也会命中），除非 POI 全名就在目标地址里
        if len(anchor) < 3 and not (len(pname) >= 2 and pname in target_alpha):
            return False
        if _ADMIN_ONLY_RE.match(anchor):
            return False
        return True

    matched = [p for p in pois if _is_match(p)]
    if matched:
        matched.sort(key=score, reverse=True)
        return matched[0], '%s区域内 %d 个候选中按相似度选取' % (city, len(matched))

    # v2.10.0：地图库无精确 POI → 按道路名退化定位（如「府荆中路二段33号」→「府荆中路」），
    # 订单地址栏保留完整真实地址，仅坐标取道路附近最近的候选。
    road, rest = _extract_road(target)
    if road:
        raw2 = js_fetch_get('/order/map/?query=%s&use_gcj02=1%s&f=json' % (_urlenc(road), region))
        j2 = raw2 if isinstance(raw2, dict) else None
        if j2 is None:
            try:
                j2 = json.loads(raw2)
            except Exception:
                j2 = None
        cands = []
        if isinstance(j2, dict) and j2.get('errno') == 1:
            for p in (j2.get('data') or []):
                if city not in (p.get('city') or ''):
                    continue
                blurb = (p.get('name') or '') + (p.get('address') or '')
                if road in blurb:
                    cands.append(p)
        if cands:
            want_seg = re.search(r'([一二三四五六七八九十东西南北中]{1,3}段)', rest or '')
            want_seg = want_seg.group(1) if want_seg else ''
            want_no = re.search(r'(\d{1,4})号', rest or target)
            want_no = int(want_no.group(1)) if want_no else None

            def _road_rank(p):
                blurb = (p.get('address') or '') + (p.get('name') or '')
                seg_ok = 1 if (want_seg and want_seg in blurb) else 0
                nm = re.search(r'(\d{1,4})号', blurb)
                diff = abs(int(nm.group(1)) - want_no) if (nm and want_no is not None) else 99999
                return (seg_ok, -diff)

            cands.sort(key=_road_rank, reverse=True)
            chosen = dict(cands[0])
            shown = cands[0]
            orig_addr = ((order['address'] or '') + (order.get('door') or '')).strip()
            chosen['address'] = orig_addr          # 订单地址栏显示完整真实地址
            chosen['_road_fallback'] = road
            return chosen, ('无精确POI，按道路「%s」定位到「%s」（%s）%s；发单前请核对定位'
                            % (road, shown.get('name'), shown.get('address') or '',
                               '，已按门牌号就近选取' if want_no is not None and org_core == '' else ''))
    return None, ('地址「%s」在%s地图库中无匹配POI（候选均不相关），已中止建单；'
                  '请补充附近地标或核对地址（可在 ~/.workbuddy/.myt_addr_alias.json 配置地址别名）'
                  % (target, city))

def resolve_pickup_shop(order, shop_id=None):
    """v2.9.0：到店自取 —— 读取门店列表并选定自提门店。

    选取规则：MYT_PICKUP_SHOP_ID / shop_id 指定 > 消息里点名的门店 > 推荐门店 > 第一家。
    返回 (shop_dict, info) 或 (None, 错误原因)。"""
    raw = js_fetch_get('/order/getShopsWithRec/?f=json&channel_id=0&longitude=0&latitude=0'
                       '&gcj02_latitude=0&gcj02_longitude=0&use_gjc02=1')
    try:
        j = raw if isinstance(raw, dict) else json.loads(raw)
    except Exception:
        return None, '门店列表接口返回异常: ' + str(raw)[:120]
    if not isinstance(j, dict) or j.get('errno') != 1:
        msg = j.get('message', '') if isinstance(j, dict) else ''
        return None, '门店列表获取失败: ' + str(msg)
    shops = [s for s in (j.get('data') or []) if s.get('id')]
    if not shops:
        return None, '当前账号没有可用的自提门店'
    want = str(shop_id or os.environ.get('MYT_PICKUP_SHOP_ID') or '').strip()
    if want:
        for s in shops:
            if str(s.get('id')) == want:
                return s, '按指定门店 ID %s 选取' % want
        return None, '未找到指定的自提门店 ID %s' % want
    text = order.get('original') or ''
    pick = next((s for s in shops if s.get('title') and str(s['title']) in text), None)
    if pick is None and len(shops) > 1:
        pick = next((s for s in shops if s.get('is_recommend')), None)
    pick = pick or shops[0]
    return pick, '共 %d 家门店，选中自提门店「%s」（%s）' % (
        len(shops), pick.get('title'), pick.get('address_detail') or '')

def _urlenc(s):
    from urllib.parse import quote
    return quote(s)

def delivery_time_unix(delivery_str):
    import datetime
    now = datetime.datetime.now()
    t = None
    if '立即' in delivery_str:
        t = now
    else:
        base = now
        dm_abs = re.search(r'(\d{1,2})月(\d{1,2})[号日]', delivery_str)
        if dm_abs:
            try:
                base = now.replace(month=int(dm_abs.group(1)), day=int(dm_abs.group(2)))
                if base.date() < now.date():
                    base = base.replace(year=now.year + 1)
            except ValueError:
                base = now
        elif '明天' in delivery_str or '明日' in delivery_str:
            base = now + datetime.timedelta(days=1)
        elif '后天' in delivery_str:
            base = now + datetime.timedelta(days=2)
        hour = 9
        if '中午' in delivery_str:
            hour = 12
        elif '下午' in delivery_str:
            hour = 15
        elif '晚上' in delivery_str:
            hour = 18
        minute = 0
        tm = re.search(r'(\d{1,2}):(\d{2})', delivery_str)
        if tm:
            hour, minute = int(tm.group(1)), int(tm.group(2))
        else:
            # v2.7.2：支持中文时刻「12点」「8点半」「9点15分」（此前只认冒号格式，
            # 「12点前」解析失败回退 now+2h，跨过午夜后送达时间直接错天）
            td = re.search(r'(\d{1,2})点(?:半|((?:\d{1,2})分?))?', delivery_str)
            if td:
                hour = int(td.group(1))
                if td.group(0).endswith('半'):
                    minute = 30
                elif td.group(2):
                    minute = int(re.sub(r'[^\d]', '', td.group(2)) or 0)
        if ('下午' in delivery_str or '晚上' in delivery_str) and hour < 12:
            hour += 12
        if ('晚上' in delivery_str or '半夜' in delivery_str or '深夜' in delivery_str) and hour == 12:
            # v2.7.2：晚上12点 = 午夜 24:00（次日 0 点），不是中午 12 点
            hour = 0
            base = base + datetime.timedelta(days=1)
        t = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if t <= now:
            # v2.9.0：刚到点的时刻（15 分钟内，如定时建单 18:00 整写「晚上6点」）
            # 视为立即，不再推后 2 小时（否则 18:00:05 建单自提时间变成 20:00）
            t = now if (now - t).total_seconds() <= 900 else now + datetime.timedelta(hours=2)
    return str(int(t.timestamp()))

def build_internal_remark(order):
    """内部备注（仅商家可见，跑腿不可见）：客户备注 + 客户留言留档 + 原话留档。
    v2.8.0：客户留言同时写入 user_remark（打印留言框），此处仅做内部留档。"""
    parts = []
    cm = order.get('customer_message') or ''
    if order.get('remark'):
        label = '客户备注：' if (cm and cm == order['remark']) else '内部备注：'
        parts.append(label + order['remark'])
    if cm and cm != order.get('remark'):
        parts.append('客户留言：' + cm)
    parts.append('原话：' + order['original'][:200])
    return ' ｜ '.join(parts)

# ============ v2.8.0：图片 ↔ 详情 / 花材简要说明 ============
def describe_flower_materials(text):
    """从商品名/规格/OCR 文本抽取花材并生成简要说明（去重、≤60 字）。"""
    if not text:
        return ''
    text = str(text)
    used = [False] * len(text)
    parts = []
    for m in FLOWER_TOKEN_RE.finditer(text):
        if any(used[m.start():m.end()]):
            continue
        for i in range(m.start(), m.end()):
            used[i] = True
        token = m.group(0)
        # 就近取数量（如「红玫瑰11朵」），只取紧邻 0~3 字符内的数量
        window = text[m.end():m.end() + 4]
        cm = FLOWER_COUNT_RE.match(window)
        if cm and cm.group(2) in UNIT_WORDS - {'支', '朵', '枝', '扎', '把'}:
            continue
        if cm and cm.group(2) in ('支', '朵', '枝', '扎', '把'):
            token = token + cm.group(1) + cm.group(2)
        if token not in parts:
            parts.append(token)
    brief = '、'.join(parts)
    return brief[:60]


def load_goods_catalog(limit=60):
    """只读商品库列表（含缩略图/名称/规格/价格），供以图搜花材使用。"""
    try:
        raw = js_fetch_get('/goods/?f=json&page=1&limit=%d' % int(limit))
        j = json.loads(raw)
        items = (j.get('data') if isinstance(j, dict) else None) or []
        return [g for g in items if isinstance(g, dict)]
    except Exception:
        return []


def _image_dhash(path_or_bytes):
    """8x8 差分感知哈希（64 bit）；返回整数，异常返回 None。"""
    try:
        from io import BytesIO
        from PIL import Image
        src = BytesIO(path_or_bytes) if isinstance(path_or_bytes, (bytes, bytearray)) else path_or_bytes
        with Image.open(src) as im:
            g = im.convert('L').resize((9, 8), Image.Resampling.LANCZOS)
            px = list(g.getdata())
        bits = 0
        for r in range(8):
            for c in range(8):
                bits = (bits << 1) | (1 if px[r * 9 + c] > px[r * 9 + c + 1] else 0)
        return bits
    except Exception:
        return None


def _fetch_thumb_bytes(url):
    """在页面上下文拉取图片缩略图字节（同源/CDN 均可，失败返回 None）。"""
    if not url:
        return None
    url = ('https:' + url) if url.startswith('//') else url
    if not str(url).startswith('http'):
        return None
    try:
        import base64
        js = ("(function(){return fetch(%s,{credentials:'omit'}).then(function(r){return r.blob();})"
              ".then(function(b){return new Promise(function(res,rej){var fr=new FileReader();"
              "fr.onload=function(){res(String(fr.result).split(',')[1]||'');};"
              "fr.onerror=rej;fr.readAsDataURL(b);});});})()") % json.dumps(url)
        b64 = evaluate_async(js, timeout_s=8)
        return base64.b64decode(b64) if b64 else None
    except Exception:
        return None


def match_bouquet_by_image(image_path, catalog=None, thumb_loader=None):
    """一张图片代表一束花：以图检索商品库/详情中的同款花束，输出简要花材说明。

    返回 dict：{name, spec, materials, qty, price, goods_id, match_name,
                match_score, direct_material, from_image}。
    检索失败不抛异常，降级为 OCR 文本里的花材简要说明。
    """
    import os
    ocr_text = ''
    try:
        ocr_text = ocr_image(image_path) if os.path.isfile(image_path) else ''
    except Exception:
        ocr_text = ''
    target_hash = _image_dhash(image_path)
    items = catalog if catalog is not None else load_goods_catalog()
    loader = thumb_loader or _fetch_thumb_bytes
    best, best_dist, best_goods = None, 65, None
    if target_hash is not None:
        for g in (items or [])[:60]:
            thumb = g.get('thumb') or g.get('pic') or ''
            try:
                raw = loader(thumb)
            except Exception:
                raw = None
            gh = _image_dhash(raw) if raw else None
            if gh is None:
                continue
            dist = (target_hash ^ gh).bit_count()
            if dist < best_dist:
                best, best_dist, best_goods = g, dist, g
    match_name = ''
    price = None
    goods_id = 0
    if best_goods is not None and best_dist <= 16:
        match_name = best_goods.get('name') or ''
        goods_id = best_goods.get('id') or 0
        detail_text = ' '.join(str(best_goods.get(k) or '') for k in
                               ('name', 'spec', 'description', 'goods_desc', 'detail'))
        for sku in (best_goods.get('skus') or []):
            pv = sku.get('price')
            if pv and float(pv) > 0:
                price = round(float(pv) / 100, 2)
                break
    else:
        best_goods = None
    # 简要花材说明：优先匹配商品详情，其次 OCR 花材词，最后兜底商品名
    materials = describe_flower_materials(detail_text) if best_goods else ''
    if not materials:
        materials = describe_flower_materials(ocr_text)
    if not materials and match_name:
        materials = describe_flower_materials(match_name)
    brief = materials or (match_name[:60] if match_name else '花束')
    return {
        'name': brief, 'spec': materials, 'materials': materials,
        'qty': '1', 'price': price, 'goods_id': goods_id,
        'match_name': match_name, 'match_score': round(1 - best_dist / 64.0, 3) if best_goods else 0.0,
        'direct_material': True, 'from_image': True,
    }


def _resolve_goods_price_cents(p, catalog_price=None):
    """v2.9.2：自动进单不写价格。消息里明确写了单价才照填；商品库价/兜底一律 0（人工在后台补价）。

    catalog_price 参数保留仅为兼容旧调用，不再使用。"""
    try:
        v = p.get('price')
        if v is not None and float(v) > 0:
            return int(round(float(v) * 100))
    except (TypeError, ValueError):
        pass
    return int(round(DEFAULT_SELF_ORDER_PRICE * 100))


def lookup_goods(order):
    """改进2：页面内 Promise.all 一次并发查询全部商品（原来逐商品串行 N 次往返）。
    v2.8.0：客户已提供详细花材组合（direct_material）时不拿商品库名覆盖商品栏。"""
    prods = [p for p in order['products'] if p.get('name') and not p.get('direct_material')]
    if not prods:
        return
    queries = ','.join(json.dumps(_urlenc(p['name'])) for p in prods)
    js = (
        "(function(){var qs=[%s];"
        "return Promise.all(qs.map(function(q){"
        "return fetch('/goods/?f=json&page=1&limit=10&keyword='+q,{credentials:'include'})"
        ".then(function(r){return r.text();});}))"
        ".then(function(arr){return JSON.stringify(arr);});})()"
    ) % queries
    arr = None
    try:
        raw = evaluate_async(js, timeout_s=25)
        arr = json.loads(raw) if isinstance(raw, str) else None
        if not isinstance(arr, list):
            arr = None
    except Exception:
        arr = None
    for i, p in enumerate(prods):
        items = []
        if arr is not None:
            try:
                j = json.loads(arr[i])
                items = (j.get('data') if isinstance(j, dict) else None) or []
            except Exception:
                items = []
        if not items:
            # 并发查询失败时退回单商品串行查询（保证功能不丢）
            try:
                raw = js_fetch_get('/goods/?f=json&page=1&limit=10&keyword=' + _urlenc(p['name']))
                j = json.loads(raw)
                items = (j.get('data') if isinstance(j, dict) else None) or []
            except Exception:
                items = []
        if not items:
            continue
        def score(g):
            gname = re.sub(r'[\[\]【】\d支朵个份束盒]', '', g.get('name', ''))
            core = re.sub(r'[鲜花送礼同城配送]', '', p['name'])
            return difflib.SequenceMatcher(None, core, gname).ratio()
        best = max(items, key=score)
        p['goods_id'] = best.get('id') or '0'
        thumb = best.get('thumb') or ''
        if thumb.startswith('//'):
            thumb = 'https:' + thumb
        p['thumb'] = thumb
        # v2.9.2：不再用商品库 SKU 价回填单价（自动进单一律不写价，人工后台补）
        print('  图片匹配：%s -> %s%s' % (
            p['name'], best.get('name', '')[:24], ' (已带图)' if thumb else ''))

def _build_goods_list(order):
    """解析结果 → 麦芽田 goods 数组（create/enrich 共用）。
    v2.9.2：详细花材组合直接落商品栏；单价缺省写 0（不替客户报价）。"""
    goods = []
    for p in order['products']:
        price_cents = _resolve_goods_price_cents(p)
        qty_raw = str(p.get('qty') or '')
        name = p['name']
        spec = p.get('spec', '')
        if p.get('direct_material'):
            # 客户给的是整束花材组合：名称/规格直接采用，数量按 1 束处理
            qty_raw = '1'
            spec = spec or name
        else:
            # v2.6.0：「33支红玫瑰花束」是 1 束的规格，不是 33 件；
            # 否则 number=33，金额放大 33 倍。
            sm = re.fullmatch(r'(\d+)\s*(支|朵)', qty_raw)
            if sm and re.search(r'束|盒|篮', name):
                name = qty_raw + name
                spec = '；'.join(x for x in (spec, qty_raw) if x)
                qty_raw = '1'
        qty_num = re.sub(r'[^\d]', '', qty_raw) or '1'
        goods.append({'id': 0, 'sku_id': 0, 'sku_code': '',
                      'goods_id': p.get('goods_id', 0),
                      'name': name, 'price': price_cents, 'number': int(qty_num),
                      'thumb': p.get('thumb', ''), 'goods_channel_id': 0,
                      'spec': spec})
    if not goods:
        goods.append({'id': 0, 'sku_id': 0, 'sku_code': '', 'goods_id': 0,
                      'name': order.get('customer_message') or order.get('remark') or '代配商品',
                      'price': _resolve_goods_price_cents({}), 'number': 1,
                      'thumb': '', 'goods_channel_id': 0, 'spec': ''})
    return goods

def _g_name(g):
    """服务端 goods 条目字段别名：goods_name/name、goods_price/price。"""
    return g.get('name') or g.get('goods_name') or ''


def _to_submit_goods(g):
    """服务端返回字段 → /order/edit 提交字段。
    v2.6.0：直接把详情里的 goods 回传会因 goods_price≠price 把单价清零。"""
    return {'id': 0, 'sku_id': g.get('sku_id') or 0,
            'sku_code': g.get('sku_code') or '',
            'goods_id': g.get('goods_id') or 0,
            'name': _g_name(g),
            'price': int(g.get('goods_price') or g.get('price') or 0),
            'number': int(g.get('number') or 1),
            'thumb': g.get('thumb') or '',
            'goods_channel_id': g.get('goods_channel_id') or 0,
            'spec': g.get('spec') or ''}

def _merge_goods(existing, incoming):
    """改进4：按名称/goods_id 合并商品，同项累加数量，防止增量补充时重复追加。"""
    merged = [dict(g) for g in (existing or [])]
    for g in incoming or []:
        name = _g_name(g)
        gid = str(g.get('goods_id') or '')
        hit = None
        for m in merged:
            if name and (_g_name(m) == name):
                hit = m; break
            if gid and gid != '0' and str(m.get('goods_id') or '') == gid:
                hit = m; break
        if hit:
            def q(x):
                return int(re.sub(r'[^\d]', '', str(x or '1')) or 1)
            hit['number'] = q(hit.get('number')) + q(g.get('number'))
            if g.get('thumb') and not hit.get('thumb'):
                hit['thumb'] = g['thumb']
            if g.get('spec'):
                hit['spec'] = ((hit.get('spec') or '') + '；' + g['spec']).strip('；')
            if g.get('price') or g.get('goods_price'):
                hit['price'] = g.get('price') or g.get('goods_price')
        else:
            merged.append(dict(g))
    return merged

def _post_order_edit(fd, timeout_s=20):
    """POST /order/edit/，登录态失效自动重登重试一次。返回 (raw, ambiguous)。"""
    body = '&'.join('%s=%s' % (k, _urlenc(str(v))) for k, v in fd)
    raw = fetch_via_page('POST', '/order/edit/?f=json', body=body, timeout_s=timeout_s)
    if _looks_logged_out(raw):
        print('  登录态已失效，自动重新登录...')
        if do_login():
            body = '&'.join('%s=%s' % (k, _urlenc(str(v))) for k, v in fd)
            raw = fetch_via_page('POST', '/order/edit/?f=json', body=body, timeout_s=timeout_s)
    ambiguous = (not raw) or (isinstance(raw, str) and raw.lstrip()[:1] == '{' and '"err"' in raw[:60])
    return raw, ambiguous

def _submit_order(fd, order):
    """改进3：建单提交 + 幂等保护。响应丢失/超时绝不重发，防重复下单。"""
    raw, ambiguous = _post_order_edit(fd)
    j = None
    if not ambiguous:
        try:
            j = json.loads(raw)
            if not isinstance(j, dict):
                j = None
        except Exception:
            j = None
    if j is None:
        # 结果未知：本地记录"结果未知"指纹，窗口期内同样内容再进来会被拦截
        dedupe_record(order, None)
        return None, ('创建结果未知（响应丢失或超时）。已在本地记录该订单指纹，'
                      '请先在后台「新订单」列表人工核对是否已建单，确认未建单后再重试，'
                      '避免重复下单。')
    if j.get('errno') == 1:
        oid = j['data'].get('id')
        dedupe_record(order, oid)
        return oid, '创建成功'
    return None, '创建失败: ' + str(j.get('message', ''))

def _order_fd(order, poi, goods, total_cents=0, image_urls=None):
    # v2.3.1 修复：创建订单时同步提交 media_images（订单图片），与改单字段一致；
    # 图片在上传前已拿到云端 URL，缺省为空数组（与后台建单表单行为一致）
    # v2.8.0：自建订单金额按最终 goods 计算并设兜底价，0 元时后台不展示价格；
    # 客户留言写入 user_remark（打印留言框），内部信息仍留在 system_remark。
    goods_sum = sum(int(g.get('price') or 0) * int(g.get('number') or 1) for g in (goods or []))
    if not total_cents or int(total_cents) <= 0:
        total_cents = goods_sum or int(round(DEFAULT_SELF_ORDER_PRICE * 100))
    if order.get('fulfillment') == 'pickup':
        # v2.9.0：到店自取 —— delivery_type=1 + 自提门店；坐标取门店坐标；
        # 电话缺失时用门店电话占位（麦芽田表单手机号必填），店铺地址写入地址/取货地址
        sh = poi or {}
        order_phone = order.get('phone') or sh.get('mobile') or ''
        addr_detail = sh.get('address_detail') or sh.get('address') or ''
        delivery_type = '1'
        shop_id, shop_name = str(sh.get('id') or '0'), sh.get('title') or ''
        map_address = addr_detail
        address_val = (addr_detail + ' ' + (order.get('door') or '')).strip()
        lon, lat = str(sh.get('longitude') or '0.00'), str(sh.get('latitude') or '0.00')
        glon = str(sh.get('gcj02_longitude') or lon)
        glat = str(sh.get('gcj02_latitude') or lat)
    else:
        order_phone = order.get('phone', '')
        delivery_type = '0'
        shop_id, shop_name = '0', ''
        map_address = poi.get('name', '')
        address_val = (poi.get('address', '') + ' ' + (order.get('door') or '')).strip()
        lon, lat = str(poi.get('longitude', '0.00')), str(poi.get('latitude', '0.00'))
        glon, glat = lon, lat
    fd = [
        ('id', '0'), ('shop_id', shop_id), ('shop_name', shop_name), ('city', ''), ('status', ''),
        ('channel_id', 'other'), ('remark_id', '0'), ('extend_code', ''),
        ('real_name', order.get('receiver') or '客户'), ('phone', order_phone),
        ('phone_extend', order.get('booker') or ''),
        ('send_time', str(int(time.time()))),
        ('delivery_type', delivery_type), ('delivery_time', delivery_time_unix(order.get('delivery') or '立即送达')),
        ('map_address', map_address),
        ('address', address_val),
        ('longitude', lon), ('latitude', lat),
        ('gcj02_longitude', glon), ('gcj02_latitude', glat),
        ('total_price', str(total_cents)),
        # v2.8.0：客户留言写入 user_remark（跑腿可见、打印在留言框）；
        # 内部备注/原话留档仍写 system_remark，两者分流不混淆。
        ('user_remark', order.get('customer_message') or ''),
        ('system_remark', build_internal_remark(order)), ('is_hand', '1'),
        ('invoice_title', ''), ('taxer_id', ''), ('pay_type', '0'),
        ('goods', json.dumps(goods, ensure_ascii=False)),
        ('media_images', json.dumps(image_urls or [], ensure_ascii=False)),
        ('extra[]', ''), ('auto_confirm', '0'), ('delivery_time_interval', '0'),
        ('use_gcj02', '1'),
        ('unencrypted_address', '0'), ('unencrypted_map_address', '0'),
        ('unencrypted_phone', '0'), ('unencrypted_phone_extend', '0'),
        ('disallow_modify_fields[]', ''),
    ]
    return fd

def create_base_order(order, poi, image_urls=None):
    """改进4：电话+地址到位即建基础单（商品用占位「代配商品」），最快进单。
    v2.3.1：image_urls（已上传的云端图片 URL）随基础单一并写入 media_images。"""
    dup = dedupe_check(order)
    if dup:
        if dup.get('order_id'):
            return str(dup['order_id']), '重复请求：%.0f 秒内已建过同样的订单，返回原订单号 %s' % (
                (time.time() - dup['ts']), dup['order_id'])
        return None, '重复请求：%.0f 秒内已尝试过同样的订单且结果未知，请先在后台核对，避免重复建单' % (
            time.time() - dup['ts'])
    goods = [{'id': 0, 'sku_id': 0, 'sku_code': '', 'goods_id': 0,
              'name': '代配商品', 'price': _resolve_goods_price_cents({}), 'number': 1,
              'thumb': '', 'goods_channel_id': 0, 'spec': ''}]
    fd = _order_fd(order, poi, goods, image_urls=image_urls)
    with CREATE_LOCK:
        return _submit_order(fd, order)

def enrich_order(order_id, order, note=None, image_urls=None):
    """改进4：把完整商品/备注增量补进已建订单。
    - 商品按名称/goods_id merge 去重，同项累加数量；
    - 占位商品（代配商品/以备注命名的占位）被真实商品替换，不重复追加；
    - 消息无商品时仅补充备注，商品清单保持原样；
    - 地址/电话/定位字段锁定（disallow_modify_fields），防止覆盖基础单。
    v2.6.0：image_urls 写入商品图（服务端不保存 media_images 字段）。"""
    detail, err = fetch_order_detail(order_id)
    if err:
        return False, '读取订单详情失败：' + str(err), []
    placeholder_names = {'代配商品', order.get('remark') or '', order.get('original') or ''}
    existing = [_to_submit_goods(g) for g in (detail.get('goods') or [])
                if _g_name(g) not in placeholder_names]
    if order.get('products'):
        lookup_goods(order)
        goods_in = _build_goods_list(order)
        goods = _merge_goods(existing, goods_in)
    else:
        goods = existing if existing else [_to_submit_goods(g) for g in (detail.get('goods') or [])]
    if image_urls:
        # 服务端不落 media_images，图片真正的落点是 goods[].thumb
        for g in goods[:1]:
            g['thumb'] = image_urls[0]
    old_remark = detail.get('system_remark') or ''
    add_note = '原话：' + (note or order.get('original', ''))[:120]
    new_remark = old_remark if add_note in old_remark else \
        (old_remark + ' ｜ 补充：' + add_note if old_remark else '补充：' + add_note)
    locked = ['real_name', 'phone', 'phone_extend', 'map_address', 'address',
              'longitude', 'latitude', 'gcj02_longitude', 'gcj02_latitude']
    ok, msg = update_order(order_id, goods=goods, system_remark=new_remark,
                           user_remark=(order.get('customer_message') or None),
                           locked_fields=locked, image_urls=image_urls)
    return ok, msg, goods

def create_order(order, poi, image_urls=None):
    """完整建单（原行为）：先并发匹配商品图，再一次性创建。
    v2.3.1：image_urls（已上传的云端图片 URL）随订单一并写入 media_images。"""
    dup = dedupe_check(order)
    if dup:
        if dup.get('order_id'):
            return str(dup['order_id']), '重复请求：%.0f 秒内已建过同样的订单，返回原订单号 %s' % (
                (time.time() - dup['ts']), dup['order_id'])
        return None, '重复请求：%.0f 秒内已尝试过同样的订单且结果未知，请先在后台核对，避免重复建单' % (
            time.time() - dup['ts'])
    lookup_goods(order)   # 先匹配商品图片
    goods = _build_goods_list(order)
    # v2.6.0：金额按最终 goods 的 number 计算，避免「33支=33件」放大金额；
    # 图片写商品图（服务端不保存 media_images）
    total_cents = sum(int(g['price']) * int(g['number']) for g in goods)
    if image_urls and goods:
        goods[0]['thumb'] = image_urls[0]
    fd = _order_fd(order, poi, goods, total_cents=total_cents, image_urls=image_urls)
    with CREATE_LOCK:
        return _submit_order(fd, order)

# ============ 订单图片上传与改单（v2.1.0 改进2/4） ============
def upload_image(image_path, module='goods'):
    """上传本地图片到麦芽田上传服务（saas-upload），返回 (云端URL, err)。
    v2.5: 旧 /upload/image/ 对同一商户返回固定 URL 且互相覆盖（多单共用会串图）；
    改用带 token 的 /upload/image/?f=json&token=..&type=1 + module/guid，每次上传生成独立 URL。"""
    import base64, os
    with open(image_path, 'rb') as f:
        raw = f.read()
    if len(raw) > 5 * 1024 * 1024:
        return None, '图片超过 5MB，已拒绝上传'
    mime = 'image/png' if image_path.lower().endswith('.png') else ('image/webp' if image_path.lower().endswith('.webp') else 'image/jpeg')
    fname = os.path.basename(image_path)
    b64 = base64.b64encode(raw).decode('ascii')
    try:
        token = evaluate_async("(document.cookie.match(/token=([^;]*)/)||[])[1]||''", timeout_s=10)
        token = str(token or '')
    except Exception:
        token = ''
    if not token:
        return None, '上传失败：未取到登录 token'
    url = 'https://saas-upload.maiyatian.com/upload/image/?f=json&token=%s&type=1' % token
    js = (
        "(function(){var bin=atob(%s),arr=new Uint8Array(bin.length);"
        "for(var i=0;i<bin.length;i++)arr[i]=bin.charCodeAt(i);"
        "var blob=new Blob([arr],{type:%s});"
        "var fd=new FormData();fd.append('file',blob,%s);"
        "fd.append('module',%s);fd.append('platform','pc');"
        "fd.append('guid',Date.now().toString(36)+Math.random().toString(36).slice(2));"
        "return fetch(%s,{method:'POST',body:fd,credentials:'include'}).then(function(r){return r.text();});})()"
    ) % (json.dumps(b64), json.dumps(mime), json.dumps(fname), json.dumps(module), json.dumps(url))
    try:
        resp = evaluate_async(js, timeout_s=60)
        j = json.loads(resp) if isinstance(resp, str) else resp
    except Exception as e:
        return None, '上传请求异常: ' + str(e)[:120]
    if j and j.get('code') == 200:
        d = j.get('data')
        if isinstance(d, str):
            try: d = json.loads(d)
            except Exception: d = {}
        u = (d or {}).get('url')
        if u:
            if u.startswith('//'): u = 'https:' + u
            return u, None
    return None, '上传失败: ' + str(j)[:150]

def normalize_image_paths(paths):
    """v2.3.1：校验图片路径 —— 存在且是文件才保留；返回 (valid_paths, warnings)。"""
    valid, warns = [], []
    for p in (paths or []):
        p = str(p or '').strip().strip('"').strip("'")
        if not p:
            continue
        if os.path.isfile(p):
            valid.append(p)
        else:
            warns.append('图片不存在，已跳过：%s' % p)
    return valid, warns

def upload_images(paths):
    """v2.3.1：批量上传本地图片到麦芽田，返回 (urls, warnings)。
    单张失败只记警告，不阻断建单。"""
    valid, warns = normalize_image_paths(paths)
    urls = []
    for p in valid:
        url, err = upload_image(p)
        if url:
            urls.append(url)
            print('  图片已上传：%s -> %s' % (os.path.basename(p), url[:60]))
        else:
            warns.append('图片上传失败（%s）：%s' % (os.path.basename(p), err))
    return urls, warns

def attach_images_to_order(order_id, image_paths):
    """v2.3.1：上传图片并附加到已建订单（media_images 增量合并）。
    返回 (ok, msg, urls)。全部上传失败时返回失败，不静默丢图。"""
    urls, warns = upload_images(image_paths)
    if warns:
        for w in warns:
            print('  [warn] ' + w)
    if not urls:
        return False, '；'.join(warns) or '无可附加的图片', []
    ok, msg = update_order(str(order_id), image_urls=urls)
    if not ok:
        return False, '图片已上传但写入订单失败：%s' % msg, urls
    # v2.7.0：图片必须同时落到商品图，不再依赖 media_images 是否被后台持久化。
    # 实测两种后台都存在：订单图片区有图但商品缩略图仍为 /img/default.jpg，
    # 用户看到的就是「图片被遗漏」。回读详情后无条件把首图写入 goods[0].thumb。
    detail, derr = fetch_order_detail(str(order_id))
    note = ''
    if not derr:
        goods = [_to_submit_goods(g) for g in (detail.get('goods') or [])]
        if goods:
            goods[0]['thumb'] = urls[0]
            ok2, _msg2 = update_order(str(order_id), goods=goods)
            note = ('；已同步写入商品图' if ok2 else '；商品图写入失败，请后台核对')
        else:
            note = '；订单无商品条目，图片仅在订单图片区'
        if not (detail.get('media_images') or []):
            note += '（media_images 未持久化）'
    else:
        note = '；详情回读失败，商品图未同步，请后台核对'
    return True, ('已附加 %d 张图片到订单 %s%s' % (len(urls), order_id, note)), urls

def fetch_order_detail(order_id):
    """读取订单详情（只读）。order_id 经 URL 编码后注入（改进安全）。"""
    raw = js_fetch_get('/order/detail/?f=json&id=%s' % _urlenc(str(order_id)))
    try:
        j = json.loads(raw)
        if j.get('errno') == 1:
            return j['data'], None
        return None, '读取失败: ' + str(j.get('message', ''))
    except Exception:
        return None, '读取异常: ' + str(raw)[:120]

def update_order(order_id, image_urls=None, goods=None, system_remark=None, locked_fields=None,
                 phone=None, real_name=None, user_remark=None):
    """修改已建订单。改进4：locked_fields 写入 disallow_modify_fields[]，
    本次未改动的关键字段声明为禁止修改，防止覆盖他人并发编辑。
    v2.8.0：支持写 user_remark（打印留言框）。
    v2.9.2：total_price 始终按 goods 重算（不再保留详情里的旧总价）。"""
    detail, err = fetch_order_detail(order_id)
    if err:
        return False, err
    def g(k, default=''):
        v = detail.get(k, default)
        return '' if v is None else v
    media = detail.get('media_images') or []
    if image_urls:
        for u in image_urls:
            if u and u not in media:
                media.append(u)
    # v2.6.0：未显式传 goods 时，服务端字段需转换成提交字段，否则单价被清零
    goods_val = goods if goods is not None else [_to_submit_goods(g) for g in (detail.get('goods') or [])]
    goods_sum = sum(int(x.get('price') or 0) * int(x.get('number') or 1) for x in goods_val)
    # v2.9.2：总价一律按商品清单重算（自动单不写价格 → 商品价 0 时总价跟着归 0，
    # 不能沿用旧 total_price 残留的正数金额）
    total_cents = str(goods_sum)
    fd = [
        ('id', str(order_id)), ('shop_id', str(g('shop_id', '0'))), ('shop_name', g('shop_name')),
        ('city', g('city')), ('status', g('status')), ('channel_id', g('channel_id', 'other')),
        ('remark_id', str(g('remark_id', '0'))), ('extend_code', g('extend_code')),
        ('real_name', (real_name if real_name else g('real_name')) or '客户'), ('phone', phone if phone is not None else g('phone')),
        ('phone_extend', g('phone_extend')), ('send_time', str(g('send_time') or int(time.time()))),
        ('delivery_type', str(g('delivery_type', '0'))),
        ('delivery_time', str(g('delivery_time') or int(time.time()))),
        ('map_address', g('map_address')), ('address', g('address')),
        ('longitude', str(g('longitude') or '0.00')), ('latitude', str(g('latitude') or '0.00')),
        ('gcj02_longitude', str(g('gcj02_longitude') or '0.00')),
        ('gcj02_latitude', str(g('gcj02_latitude') or '0.00')),
        ('total_price', str(total_cents)),
        ('user_remark', user_remark if user_remark is not None else g('user_remark')),
        ('system_remark', system_remark if system_remark is not None else g('system_remark')),
        ('is_hand', str(g('is_hand', '1'))), ('invoice_title', g('invoice_title')),
        ('taxer_id', g('taxer_id')), ('pay_type', str(g('pay_type', '0'))),
        ('goods', json.dumps(goods_val, ensure_ascii=False)),
        ('media_images', json.dumps(media, ensure_ascii=False)),
        ('extra[]', ''), ('auto_confirm', str(g('auto_confirm', '0'))),
        ('delivery_time_interval', str(g('delivery_time_interval', '0'))),
        ('use_gcj02', '1'), ('unencrypted_address', '0'), ('unencrypted_map_address', '0'),
        ('unencrypted_phone', '0'), ('unencrypted_phone_extend', '0'),
    ]
    for f in (locked_fields or []):
        fd.append(('disallow_modify_fields[]', f))
    if not locked_fields:
        fd.append(('disallow_modify_fields[]', ''))
    raw, _amb = _post_order_edit(fd)
    try:
        j = json.loads(raw)
    except Exception:
        return False, '改单返回异常: ' + str(raw)[:150]
    if j.get('errno') == 1:
        return True, '改单成功'
    return False, '改单失败: ' + str(j.get('message', ''))[:150]

# ============ 图片订单抓取（RapidOCR 离线识别） ============
_OCR = None
_OCR_CACHE = {}   # (路径, mtime_ns, 大小) -> 文本；同一张图重复识别直接命中

def _get_ocr():
    global _OCR
    if _OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        # v2.6.0：订单截图基本正立，关闭角度分类省一次模型推理；
        # 检测/识别模型与批处理保持默认（实测增大 rec_batch_num 反而更慢）。
        _OCR = RapidOCR(use_angle_cls=False)
    return _OCR

def ocr_image(image_path):
    try:
        st = os.stat(image_path)
        key = (os.path.abspath(image_path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key and key in _OCR_CACHE:
        return _OCR_CACHE[key]
    ocr = _get_ocr()
    result = None
    try:
        import cv2
        img = cv2.imread(image_path)
        if img is not None:
            h, w = img.shape[:2]
            # 长图先等比缩到 1600：实测 2388px 大图 det 耗时减半，关键字段不丢
            if max(h, w) > 1600:
                scale = 1600.0 / max(h, w)
                img = cv2.resize(img, (int(w * scale), int(h * scale)),
                                 interpolation=cv2.INTER_AREA)
            result, _ = ocr(img)
    except Exception:
        result = None
    if result is None:
        result, _ = ocr(image_path)   # 兜底：交给 OCR 自己读文件
    text = '\n'.join(item[1] for item in result) if result else ''
    if key:
        _OCR_CACHE[key] = text
        if len(_OCR_CACHE) > 32:
            _OCR_CACHE.clear()
    return text

# ============ 主流程 ============
def main():
    global _T0
    _T0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument('message', nargs='?', help='订单消息文本')
    ap.add_argument('--file', help='从文件读取消息')
    ap.add_argument('--image', help='从图片提取订单消息（OCR 自动识别）')
    ap.add_argument('--city', default=None, help='定位城市（默认南充，所有订单统一南充区域）')
    ap.add_argument('--dry-run', action='store_true', help='只解析核对，不创建订单')
    ap.add_argument('--fast', action='store_true', help='渐进式建单：先建基础单（电话+地址），再增量补充商品/备注')
    args = ap.parse_args()

    image_bouquet = None
    if args.image:
        print('【0/5】图片检索花材（一张图片代表一束花）：%s' % args.image)
        raw = ocr_image(args.image)
        print('  OCR 识别结果：')
        for line in raw.splitlines():
            print('    ' + line)
        image_bouquet = match_bouquet_by_image(args.image)
        print('  图片检索花材简要说明：%s%s' % (
            image_bouquet['materials'] or '未命中具体花材',
            ('（匹配商品：%s）' % image_bouquet['match_name']) if image_bouquet['match_name'] else ''))
        phase('图片检索')
        print()
        # v2.8.0：纯花束实拍图不含地址/电话，不能把 OCR 文字当整条订单解析
        if not (PHONE_RE.search(raw) and parse_message(raw).get('address')):
            if args.dry_run:
                print('  一张图片代表一束花，已检索花材简要说明；'
                      '补齐电话+地址后与图片一起传入即可建单')
                return
            print('❌ 图片未包含电话+地址，按规则 0 需补齐电话+地址后建单'
                  '（可先记录花材简要说明：%s）' % (image_bouquet['materials'] or '花束'))
            sys.exit(1)
    elif args.file:
        with open(args.file, 'r', encoding='utf-8') as f:
            raw = f.read()
    elif args.message:
        raw = args.message
    else:
        raw = sys.stdin.read()
    if not raw.strip():
        print('❌ 未提供订单消息'); sys.exit(1)

    print('=' * 52)
    print('【1/5】解析订单消息')
    order = parse_message(raw)
    if image_bouquet and not any(p.get('direct_material') for p in order['products']):
        order['products'] = [dict(image_bouquet)]
    phase('解析')
    print('  收货人：%s　手机号：%s' % (order['receiver'], order['phone']))
    print('  地址：%s　门牌：%s' % (order['address'], order['door']))
    print('  送达：%s' % order['delivery'])
    for p in order['products']:
        print('  商品：%s x%s%s' % (p['name'], p['qty'], '' if p['price'] is None else ' @%s元' % p['price']))
    if order['remark']:
        print('  备注：%s' % order['remark'])
    if order.get('customer_message'):
        print('  客户留言(打印)：%s' % order['customer_message'])

    print('【2/5】与原消息逐项核对')
    all_ok = True
    for item, ok, detail in verify(order):
        print('  %s %s — %s' % ('✅' if ok else '⚠️', item, detail))
        if not ok:
            all_ok = False
    if not all_ok:
        print('  ⚠️ 存在未完全核对项，订单备注中将保留原话备查')
    phase('核对')

    print('【3/5】连接浏览器并确认站点')
    ensure_browser()
    if not ensure_login():
        sys.exit(1)
    phase('连接+站点检查')

    if order.get('fulfillment') == 'pickup':
        print('【4/5】读取自提门店（客户到店自取，免配送地址）')
        poi, info = resolve_pickup_shop(order)
        if not poi:
            print('  ❌ ' + str(info)); sys.exit(1)
        phase('自提门店（含登录态校验）')
        print('  ✅ 自提门店：%s（%s）— %s' % (
            poi.get('title'), poi.get('address_detail'), info))
    else:
        print('【4/5】解析配送地址坐标（定位：%s，进单前强制校验）' % (args.city or DEFAULT_CITY))
        poi, info = resolve_address(order, args.city)
        if not poi:
            print('  ❌ ' + info); sys.exit(1)
        if (args.city or DEFAULT_CITY) not in (poi.get('city') or ''):
            print('  ❌ 定位校验失败：%s 不在 %s 区域' % (poi.get('city'), args.city or DEFAULT_CITY))
            sys.exit(1)
        phase('地址解析（含登录态校验）')
        print('  ✅ 定位已确认：%s | %s %s — %s' % (poi.get('city'), poi.get('name'), poi.get('address'), info))

    if args.dry_run:
        print('【5/5】dry-run 模式：跳过创建订单')
        print('  前置链路累计耗时：%.2fs + 建单提交（单次 POST 约 0.5-1.5s）' % (time.time() - _T0))
        return

    # v2.3.1：--image 建单时把原图一并上传并附加到订单（不只 OCR 成文字）
    image_urls, img_warns = [], []
    if args.image:
        print('【4.5/5】上传订单图片（原图随订单附加）')
        image_urls, img_warns = upload_images([args.image])
        for w in img_warns:
            print('  [warn] ' + w)
        phase('图片上传')

    if args.fast:
        print('【5/5】渐进式建单：先建基础单，再增量补充商品/备注')
        oid, msg = create_base_order(order, poi, image_urls=image_urls)
        if not oid:
            print('❌ ' + msg); sys.exit(1)
        phase('基础单创建（电话+地址已写入）')
        print('  基础订单号：%s' % oid)
        if '重复请求' in str(msg):
            ok, msg2, goods = True, '幂等命中原单，跳过增量补充', []
            print('  ℹ️ 重复请求命中原单，跳过增量补充（避免商品数量重复累加）')
        else:
            ok, msg2, goods = enrich_order(oid, order)
        phase('增量补充（商品/备注）')
        if not ok:
            print('  ⚠️ 商品/备注补充失败（基础单已建，订单号 %s）：%s' % (oid, msg2))
        else:
            print('  ✅ 商品/备注已补充：%d 项商品' % len(goods))
    else:
        print('【5/5】自动创建麦芽田订单')
        oid, msg = create_order(order, poi, image_urls=image_urls)
        phase('建单提交')
    if oid:
        print('=' * 52)
        print('🎉 订单创建成功！订单号：%s' % oid)
        print('👉 后台 → 订单 → 新订单，核对本单后点击「发单」；如需继续建单，直接发下一条消息即可')
    else:
        print('❌ ' + msg)
        sys.exit(1)

def _run():
    try:
        main()
    finally:
        restore_origin_page()

if __name__ == '__main__':
    _run()
