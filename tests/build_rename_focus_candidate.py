#!/usr/bin/env python3
"""Assemble a browser-only test asset from stock Nextcloud and the rebuilt NcActions callback."""

import argparse
import hashlib
from pathlib import Path
import re


STOCK_SHA256 = '51acd631de0868268f044620e882b7eda53ad259fe444d322024e406783ee7fb'
STOCK_CALLBACK = (b'this.$nextTick(()=>{this.opened&&this.$refs.menu&&(this.resizePopover(),'
                  b'0===(this.$refs.menu.querySelector("li.active")||[]).length&&this.focusFirstAction())})')
BUILT_CALLBACK = re.compile(r'^    this\.\$nextTick\(\(\) => \{\n'
                            r'      const menu = this\.\$refs\.menu;.*?^    \}\);', re.MULTILINE | re.DOTALL)


def build(stock, actions, output):
    if not stock.is_file() or stock.stat().st_size > 12_000_000:
        raise ValueError('Provide the stock Nextcloud 35.0.4 core-common.js.')
    source = stock.read_bytes()
    if hashlib.sha256(source).hexdigest() != STOCK_SHA256 or source.count(STOCK_CALLBACK) != 1:
        raise ValueError('The stock bundle does not match the tested Nextcloud 35.0.4 release.')
    if not actions.is_file() or actions.stat().st_size > 100_000:
        raise ValueError('Provide the rebuilt legacy NcActions module.')
    callbacks = BUILT_CALLBACK.findall(actions.read_text())
    if len(callbacks) != 1 or not all(needle in callbacks[0] for needle in (
        'this.resizePopover();', 'menu.ownerDocument;', 'menu.contains(activeElement)',
        'trigger?.contains(activeElement)', 'this.focusFirstAction();',
    )):
        raise ValueError('The built module does not contain the expected patched callback.')
    candidate = source.replace(STOCK_CALLBACK, callbacks[0].strip().removesuffix(';').encode())
    with output.open('xb') as asset:
        asset.write(candidate)
    print('Built browser-only candidate SHA-256', hashlib.sha256(candidate).hexdigest())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock_core_common', type=Path)
    parser.add_argument('rebuilt_ncactions_module', type=Path)
    parser.add_argument('new_output_path', type=Path)
    args = parser.parse_args()
    try:
        build(args.stock_core_common, args.rebuilt_ncactions_module, args.new_output_path)
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None
