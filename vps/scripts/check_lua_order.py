#!/usr/bin/env python3
"""查 Lua 脚本里“调用了排在后面才定义的 local 函数”。

这种写法语法没错、能打包，但运行时那个名字是 nil，调用就报错。
1.3.12 的心跳就是这样停掉的，luatos-cli 的打包查不出来，所以单独查。
用法：python3 vps/scripts/check_lua_order.py <目录>；有问题时退出码为 1。
"""
import re
import sys
from pathlib import Path

DEFINE = re.compile(r'^(\s*)local\s+function\s+([A-Za-z_]\w*)')
FORWARD = re.compile(r'^\s*local\s+([A-Za-z_][\w,\s]*?)\s*$')


def strip_comment_and_strings(line):
    line = re.sub(r'"(?:[^"\\]|\\.)*"', '""', line)
    line = re.sub(r"'(?:[^'\\]|\\.)*'", "''", line)
    return line.split('--', 1)[0]


def check(path):
    text = path.read_text(encoding='utf-8', errors='replace')
    # 去掉 --[[ ]] 注释块，保留行数不变。
    text = re.sub(r'--\[(=*)\[.*?\]\1\]', lambda m: '\n' * m.group(0).count('\n'), text, flags=re.S)
    lines = [strip_comment_and_strings(x) for x in text.splitlines()]
    top_defined = {}
    forward = set()
    for number, line in enumerate(lines, 1):
        found = DEFINE.match(line)
        if found and not found.group(1):    # 只看文件顶层的 local 函数
            top_defined.setdefault(found.group(2), number)
        declared = FORWARD.match(line)
        if declared:
            forward.update(name.strip() for name in declared.group(1).split(','))
    problems = []
    for name, defined_at in top_defined.items():
        if name in forward:
            continue
        pattern = re.compile(r'(?<![\w.:])' + re.escape(name) + r'\s*\(')
        for number, line in enumerate(lines[:defined_at - 1], 1):
            if pattern.search(line):
                problems.append('%s:%d 调用了第 %d 行才定义的 local 函数 %s' % (path.name, number, defined_at, name))
    return problems


def main():
    problems = []
    for path in sorted(Path(sys.argv[1]).glob('*.lua')):
        if path.name != 'config.lua':
            problems += check(path)
    print('\n'.join(problems))
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
