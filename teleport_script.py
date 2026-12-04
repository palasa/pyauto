"""teleport.script：被随机传送后「走回原位置」的坐标表。

文件放在工程目录下（和脚本同级），一行一个方案，冒号后面是坐标点列表：

    kannabela : [ (45, 59) , (36, 59) , (30, 59) , (20, 31) ]

也可以一行一个点写（两种写法可以混用）：

    pig : [
        (3, 96) ,
        (3, 86) ,
        (4, 22)
    ]

- 名字后面用冒号（中英文冒号都行），方括号里是 (东, 南) 坐标，按顺序一个个走过去；
- `#` 开头的是注释（行尾的注释也认），空行忽略；
- 文件不存在、方括号里是空的，都按「还没有坐标表」处理；
- 写回时只替换同名那一块，其它方案和注释原样保留。
"""
import os
import re

# 坐标表文件路径（工程目录下的 teleport.script）
SCRIPT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "teleport.script")

_NAME_START_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_\-]*)\s*[:：]\s*\[(.*)$")
_PAIR_RE = re.compile(r"\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)")


def parse_points(body) -> list:
    """解析方括号里的坐标串，返回 [(东, 南), ...]；看不懂的内容直接报错。"""
    text = str(body).strip()
    if not text:
        return []
    points = [(int(east), int(south)) for east, south in _PAIR_RE.findall(text)]
    leftover = _PAIR_RE.sub("", text).strip(" \t,，、")
    if leftover:
        raise ValueError(f"坐标表里有看不懂的内容：{leftover}")
    return points


def _strip_comment(line) -> str:
    """去掉行尾注释（# 后面的内容）。"""
    return line.split("#", 1)[0]


def _scan(lines):
    """把文件内容扫成 [(名字, 坐标点, 起始行, 结束行(不含)), ...]。

    坐标表可以写在一行，也可以跨多行；看不懂的行直接报错，避免默默忽略写错的表。
    """
    blocks = []
    index = 0
    total = len(lines)
    while index < total:
        text = _strip_comment(lines[index]).strip()
        if not text:
            index += 1
            continue
        start = index
        match = _NAME_START_RE.match(text)
        if match is None:
            raise ValueError(f"第 {index + 1} 行格式不对：{text}")
        name = match.group(1)
        body = match.group(2)
        while "]" not in body:
            index += 1
            if index >= total:
                raise ValueError(f"「{name}」的坐标表没有闭合的 ]")
            body += " " + _strip_comment(lines[index])
        points = parse_points(body.split("]", 1)[0])
        blocks.append((name, points, start, index + 1))
        index += 1
    return blocks


def parse_line(line):
    """解析单独一行；不是坐标表格式的行返回 None。"""
    text = _strip_comment(line).strip()
    match = _NAME_START_RE.match(text)
    if match is None or "]" not in match.group(2):
        return None
    return match.group(1), parse_points(match.group(2).split("]", 1)[0])


def load_routes(path=None) -> dict:
    """读出全部方案 {名字: [(东, 南), ...]}；文件不存在返回空字典。"""
    path = SCRIPT_PATH if path is None else path
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    routes = {}
    for name, points, _start, _end in _scan(lines):
        routes[name] = points
    return routes


def get_route(name, path=None) -> list:
    """取某个方案的坐标表；没有这个方案就返回空列表。"""
    path = SCRIPT_PATH if path is None else path
    return list(load_routes(path).get(name) or [])


def format_line(name, points) -> str:
    """把坐标表写成一行。"""
    body = " , ".join(f"({int(east)}, {int(south)})" for east, south in points)
    return f"{name} : [ {body} ]"


def format_block(name, points) -> str:
    """把坐标表写成「一行一个点」的多行块（和手写文件的习惯一致）。"""
    if not points:
        return f"{name} : [ ]"
    rows = [f"    ({int(east)}, {int(south)})" for east, south in points]
    body = " ,\n".join(rows)
    return f"{name} : [ \n{body}\n]"


def save_route(name, points, path=None) -> str:
    """把某个方案的坐标表写回文件（同名块替换、没有就追加），返回文件路径。"""
    path = SCRIPT_PATH if path is None else path
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()

    block = format_block(name, points).splitlines()
    out = list(lines)
    replaced = False
    for found, _pts, start, end in _scan(lines):
        if found == name and not replaced:
            out[start:end] = block
            replaced = True
            break
    if not replaced:
        while out and not out[-1].strip():
            out.pop()
        if out:
            out.append("")
        out.extend(block)

    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(out) + "\n")
    return path
