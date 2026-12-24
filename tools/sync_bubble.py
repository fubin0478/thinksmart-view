#!/usr/bin/env python3
"""消息弹窗 tsBubble 在七个页面里是一字不差的同一段。

改弹窗：只改主页 device/home/web/index.html 里「tsBubble 开始」到「tsBubble 结束」那一段，再跑一次这个脚本，
另外六页跟着换。各页自己的位置（--tsb-bottom 这些）写在这一段外面，不受影响。

    python3 -B tools/sync_bubble.py            换
    python3 -B tools/sync_bubble.py --check    只看一不一样
"""
import pathlib
import sys

DEVICE = pathlib.Path(__file__).resolve().parents[1] / 'device'
MAIN = 'home/web/index.html'
OTHERS = ('xiaozhi-client/web/v2/index.html', 'tutor/web/index.html', 'tutor/web/mobile.html', 'study/web/parent.html',
          'admin/web/index.html', 'qqmusic/web/index.html')
START, END = '<!-- tsBubble 开始', '<!-- tsBubble 结束 -->'


def split(name: str) -> tuple[str, str, str]:
    text = (DEVICE / name).read_bytes().decode('utf-8')
    if text.count(START) != 1 or text.count(END) != 1:
        sys.exit(f'{name}：「tsBubble 开始」和「tsBubble 结束」各要有一处')
    a, b = text.index(START), text.index(END) + len(END)
    return text[:a], text[a:b], text[b:]


def main() -> int:
    check, block, old = '--check' in sys.argv[1:], split(MAIN)[1], []
    for name in OTHERS:
        before, mine, after = split(name)
        if mine != block:
            old.append(name)
            if not check:
                (DEVICE / name).write_bytes((before + block + after).encode('utf-8'))
    print(('不一样：' if check else '换好了：') + '、'.join(old) if old else '七个页面的弹窗都一样')
    return 1 if check and old else 0


if __name__ == '__main__':
    sys.exit(main())
