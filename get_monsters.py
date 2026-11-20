"""从一张 642x507 的游戏截图里裁出 4 张怪物区域图，存成以当前时间戳命名的 PNG。

用法：
    python get_monsters.py <图片路径>
    python get_monsters.py <图片路径> --out <输出目录>

裁图区域共 4 块，每块都含左上、右下两个端点像素，所以每张都是 98x128：
    (91,194)~(188,321)、(204,194)~(301,321)、(314,194)~(411,321)、(427,194)~(524,321)
4 张图共用同一个时间戳，靠文件名末尾的 __1 ~ __4 区分，形如 20261118_153045_123__1.png。
默认存到输入图片所在目录。
"""

import argparse
import os
import sys
from datetime import datetime

from PIL import Image

# 4 块裁图区域：(左, 上, 右, 下)。PIL 的 crop 只含左上、不含右下，
# 要让右下角的像素也裁进来，右/下边界各 +1 → 每张都是 98x128
CROP_BOXES = (
    (91, 194, 189, 322),     # (91,194)~(188,321)
    (204, 194, 302, 322),    # (204,194)~(301,321)
    (314, 194, 412, 322),    # (314,194)~(411,321)
    (427, 194, 525, 322),    # (427,194)~(524,321)
)
# 约定输入图片的尺寸（仅用于提示，尺寸不符也照裁）
EXPECTED_SIZE = (642, 507)


def timestamp_stem() -> str:
    """当前时间戳（毫秒级），4 张图共用，后面拼 __1 ~ __4。"""
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]


def unique_path(directory, name) -> str:
    """同名文件已存在时加序号，绝不覆盖已有图片。"""
    path = os.path.join(directory, name)
    if not os.path.exists(path):
        return path
    stem = os.path.splitext(name)[0]
    index = 1
    while True:
        candidate = os.path.join(directory, f"{stem}_{index}.png")
        if not os.path.exists(candidate):
            return candidate
        index += 1


def crop_monster(src_path, out_dir=None):
    """裁出 4 张怪物区域图并保存，返回生成的文件绝对路径列表。"""
    if not os.path.isfile(src_path):
        raise FileNotFoundError(f"找不到图片：{src_path}")

    out_paths = []
    with Image.open(src_path) as img:
        size = img.size
        if size != EXPECTED_SIZE:
            print(f"提示：图片尺寸为 {size[0]}x{size[1]}，与约定的 "
                  f"{EXPECTED_SIZE[0]}x{EXPECTED_SIZE[1]} 不一致，仍按原区域裁剪")
        target = out_dir or os.path.dirname(os.path.abspath(src_path))
        os.makedirs(target, exist_ok=True)
        stem = timestamp_stem()
        for index, box in enumerate(CROP_BOXES, start=1):
            cropped = img.crop(box)
            out_path = unique_path(target, f"{stem}__{index}.png")
            cropped.save(out_path, format="PNG")
            out_paths.append(out_path)
            print(f"已生成：{out_path}（{cropped.width}x{cropped.height}）")
    return out_paths


def main(argv=None):
    parser = argparse.ArgumentParser(description="截取游戏截图中的 4 块怪物区域并另存为时间戳命名的 PNG")
    parser.add_argument("image", help="输入图片路径（642x507 的 PNG 截图）")
    parser.add_argument("--out", dest="out_dir", help="输出目录，默认与输入图片同目录")
    args = parser.parse_args(argv)

    try:
        paths = crop_monster(args.image, args.out_dir)
    except Exception as exc:     # 路径不存在、图片损坏等，给出明确提示而不是抛栈
        print(f"处理失败：{exc}")
        return 1
    print(f"共生成 {len(paths)} 张 98x128 的图片")
    return 0


if __name__ == "__main__":
    sys.exit(main())
