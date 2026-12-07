#!/usr/bin/env python3
"""查 App 翻译表里的重复键：Swift 字典字面量键重复时，App 一启动就崩，类型检查查不出来。"""
import collections
import re
import sys

source = open(sys.argv[1], encoding='utf-8').read()
start = source.rfind('= [', 0, source.index('"添加 SIM"')) + 2
depth, end = 0, start
while True:
    char = source[end]
    if char == '"':
        end += 1
        while source[end] != '"':
            end += 2 if source[end] == '\\' else 1
    elif char == '[':
        depth += 1
    elif char == ']':
        depth -= 1
        if depth == 0:
            break
    end += 1
keys = re.findall(r'"((?:[^"\\]|\\.)*)"\s*:\s*"', source[start:end])
print(' '.join(key for key, count in collections.Counter(keys).items() if count > 1))
