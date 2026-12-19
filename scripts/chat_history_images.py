#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.7.0：从微信聊天记录附件（zip 或已解压目录）中提取订单图片。

背景：微信分享的聊天记录 zip 经常只导出「聊天记录.txt」，正文里的 [图片]
并没有落盘；即使 zip 里有图，也需要一个稳定的入口把图片交给建单流程。

用法：
  python chat_history_images.py <zip路径或已解压目录> [--out 输出目录] [--min-bytes 8192]

输出：stdout 打印 JSON {"images": [绝对路径...], "warnings": [...]}，
stderr 打印人类可读摘要。图片按文件名排序（微信文件名自带时间戳）。
"""
import argparse
import json
import os
import sys
import tempfile
import time
import zipfile

IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp')
SKIP_PARTS = ('__macosx',)


def _is_image(name):
    low = name.lower()
    return low.endswith(IMAGE_EXTS) and not any(p in low for p in SKIP_PARTS)


def _safe_name(name, idx):
    base = os.path.basename(name.replace('\\', '/')) or ('image_%d.jpg' % idx)
    return '%03d_%s' % (idx, base)


def extract_images(source, out_dir=None, min_bytes=8192):
    """返回 (paths, warnings)。source 为 zip 文件或目录。"""
    warnings = []
    paths = []
    source = os.path.abspath(os.path.expanduser(str(source or '').strip()))
    if not source or not os.path.exists(source):
        return [], ['来源不存在：%s' % source]

    out_dir = os.path.abspath(os.path.expanduser(str(out_dir or '').strip())) if out_dir else \
        os.path.join(tempfile.gettempdir(), 'wch_order_images_%d' % int(time.time()))
    os.makedirs(out_dir, exist_ok=True)

    if os.path.isfile(source):
        if not zipfile.is_zipfile(source):
            return [], ['来源不是 zip：%s' % source]
        with zipfile.ZipFile(source) as zf:
            entries = [i for i in zf.infolist() if not i.is_dir() and _is_image(i.filename)]
            for idx, info in enumerate(entries, 1):
                if info.file_size < min_bytes:
                    warnings.append('跳过过小图片（疑似表情）：%s' % info.filename)
                    continue
                dest = os.path.join(out_dir, _safe_name(info.filename, idx))
                try:
                    with zf.open(info) as src, open(dest, 'wb') as dst:
                        dst.write(src.read())
                    paths.append(dest)
                except Exception as exc:
                    warnings.append('解压失败 %s：%s' % (info.filename, exc))
    else:
        found = []
        for root, dirs, files in os.walk(source):
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_PARTS]
            for fn in files:
                if _is_image(fn):
                    found.append(os.path.join(root, fn))
        for idx, p in enumerate(sorted(found), 1):
            try:
                if os.path.getsize(p) < min_bytes:
                    warnings.append('跳过过小图片（疑似表情）：%s' % p)
                    continue
            except OSError:
                continue
            dest = os.path.join(out_dir, _safe_name(p, idx))
            try:
                if os.path.abspath(p) != os.path.abspath(dest):
                    with open(p, 'rb') as src, open(dest, 'wb') as dst:
                        dst.write(src.read())
                paths.append(dest)
            except Exception as exc:
                warnings.append('复制失败 %s：%s' % (p, exc))

    return sorted(paths), warnings


def main(argv=None):
    ap = argparse.ArgumentParser(description='提取微信聊天记录 zip / 目录中的订单图片')
    ap.add_argument('source', help='聊天记录 zip 路径或已解压目录')
    ap.add_argument('--out', help='图片输出目录（默认系统临时目录）')
    ap.add_argument('--min-bytes', type=int, default=8192, help='小于该字节数的图片跳过（默认 8192）')
    args = ap.parse_args(argv)

    paths, warnings = extract_images(args.source, args.out, args.min_bytes)
    print(json.dumps({'images': paths, 'warnings': warnings}, ensure_ascii=False))
    print('提取到 %d 张图片，输出目录：%s' % (len(paths), os.path.dirname(paths[0]) if paths else (args.out or '')),
          file=sys.stderr)
    for w in warnings:
        print('[warn] ' + w, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
