#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一键自检：跑纯逻辑自测 + 一次 preview（核对+定位，不建单）。

用法：
  python run_checks.py
  python run_checks.py --message "另一条订单原文"
  python run_checks.py --city 南充 --json

退出码：全部通过 0；自测失败或 preview 失败 1。
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import order_api as api      # noqa: E402
import test_order_api        # noqa: E402

DEFAULT_MSG = '庞女士，13649056133，财富天街麻爪爪，明天早上8点送过去，开业花篮1个'


def run_unit_tests(capture: bool = False):
    """跑 test_order_api 全部用例，返回 (是否通过, 总数, 失败数, 错误数)。"""
    suite = unittest.defaultTestLoader.loadTestsFromModule(test_order_api)
    buf = io.StringIO()
    ctx = contextlib.redirect_stdout(buf) if capture else contextlib.nullcontext()
    with ctx:
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    return result.wasSuccessful(), result.testsRun, len(result.failures), len(result.errors)


def run_preview(message: str, city: str):
    """跑一次 preview，返回 (Result, 耗时秒)。with 保证页面还原。"""
    t0 = time.time()
    with api.MaiyatianClient(city=city) as c:
        r = c.preview(message, city=city)
    return r, time.time() - t0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='auto-order 一键自检')
    ap.add_argument('--message', default=DEFAULT_MSG, help='preview 用的订单原文')
    ap.add_argument('--city', default='南充', help='定位城市')
    ap.add_argument('--json', action='store_true', help='输出结构化 JSON')
    args = ap.parse_args(argv)

    print('[1/2] 纯逻辑自测 ...', file=sys.stderr)
    t0 = time.time()
    ok_tests, total, fails, errs = run_unit_tests(capture=args.json)
    test_elapsed = time.time() - t0

    print('[2/2] preview（核对+定位，不建单）...', file=sys.stderr)
    r, preview_elapsed = run_preview(args.message, args.city)
    ok_preview = bool(r.success and r.all_ok)
    all_ok = ok_tests and ok_preview

    if args.json:
        payload = {
            'success': all_ok,
            'selftest': {'success': ok_tests, 'total': total, 'failures': fails,
                         'errors': errs, 'elapsed_sec': round(test_elapsed, 3)},
            'preview': dict(r.to_dict(), elapsed_sec=round(preview_elapsed, 3)),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print('=' * 56)
        print('自测   : %s  %d 项，失败 %d，错误 %d，%.2fs' %
              ('PASS' if ok_tests else 'FAIL', total, fails, errs, test_elapsed))
        print('preview: %s  %s，%.2fs' %
              ('PASS' if ok_preview else 'FAIL',
               '订单号 N/A（预览不建单）', preview_elapsed))
        print('  收货人 : %s' % (r.order or {}).get('receiver', ''))
        print('  地址   : %s' % (r.order or {}).get('address', ''))
        print('  核对   : %d/%d 通过' %
              (sum(1 for c in r.checks if c['ok']), len(r.checks)))
        if r.poi:
            print('  定位   : %s | %s %s' %
                  (r.poi.get('city'), r.poi.get('name'), r.poi.get('address')))
        if r.error:
            print('  错误   : %s' % r.error)
        print('=' * 56)
        print('总结果 : %s' % ('PASS' if all_ok else 'FAIL'))

    return 0 if all_ok else 1


if __name__ == '__main__':
    sys.exit(main())
