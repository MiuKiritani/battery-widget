# -*- coding: utf-8 -*-
"""生成软件多尺寸图标 app.ico 与托盘高清图 app.png"""
import math
import os
from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
SS = 4  # supersample


def rounded_mask(size, radius):
    m = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(m)
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
    return m


def build_master():
    S = 256 * SS
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # 背景圆角矩形：深空蓝黑渐变
    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    top = (26, 32, 42)
    bot = (16, 20, 28)
    for y in range(S):
        t = y / max(1, S - 1)
        c = tuple(int(top[i] * (1 - t) + bot[i] * t) for i in range(3))
        gd.line([(0, y), (S, y)], fill=c + (255,))
    mask = rounded_mask(S, int(S * 0.22))
    img.paste(grad, (0, 0), mask)

    d = ImageDraw.Draw(img)
    # 内描边细高光
    pad = int(S * 0.03)
    d.rounded_rectangle(
        [pad, pad, S - 1 - pad, S - 1 - pad],
        radius=int(S * 0.19), outline=(255, 255, 255, 26), width=int(S * 0.012),
    )

    mint = (88, 214, 156, 255)
    # 主体：横向电池外框（粗描边，小尺寸依然清楚）
    bx0, by0, bx1, by1 = int(S * 0.13), int(S * 0.29), int(S * 0.80), int(S * 0.71)
    bw = int(S * 0.062)
    d.rounded_rectangle([bx0, by0, bx1, by1], radius=int(S * 0.085), outline=mint, width=bw)
    # 电极帽
    d.rounded_rectangle(
        [int(S * 0.835), int(S * 0.41), int(S * 0.90), int(S * 0.59)],
        radius=int(S * 0.025), fill=mint,
    )

    # 内部左侧渐变电量块
    d.rounded_rectangle(
        [int(S * 0.20), int(S * 0.36), int(S * 0.44), int(S * 0.64)],
        radius=int(S * 0.035), fill=(88, 214, 156, 110),
    )
    # 中央大闪电
    bolt = [
        (0.565, 0.345), (0.375, 0.525), (0.485, 0.525),
        (0.435, 0.655), (0.645, 0.475), (0.53, 0.475),
    ]
    pts = [(int(S * x), int(S * y)) for x, y in bolt]
    d.polygon(pts, fill=(255, 209, 92, 255))

    return img.resize((256, 256), Image.LANCZOS)


def main():
    master = build_master()
    png_path = os.path.join(HERE, "app.png")
    ico_path = os.path.join(HERE, "app.ico")
    master.save(png_path)
    master.save(ico_path, sizes=[(16, 16), (20, 20), (24, 24), (32, 32), (40, 40), (48, 48), (64, 64), (128, 128), (256, 256)])
    # 同时导出一张预览图检查 16/32/64 缩小效果
    prev = Image.new("RGBA", (360, 110), (40, 40, 40, 255))
    x = 16
    for s in (16, 24, 32, 48, 64):
        prev.paste(master.resize((s, s), Image.LANCZOS), (x, 52 - s // 2), master.resize((s, s), Image.LANCZOS))
        x += s + 26
    prev.paste(master.resize((96, 96), Image.LANCZOS), (250, 7), master.resize((96, 96), Image.LANCZOS))
    prev.save(os.path.join(HERE, "icon_preview.png"))
    print("icons saved")


if __name__ == "__main__":
    main()
