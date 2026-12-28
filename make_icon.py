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

    # 背景圆角矩形：深空蓝 -> 墨绿黑 斜向渐变
    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    top = (36, 56, 78)
    bot = (16, 24, 34)
    step = 4
    for yy in range(0, S, step):
        for xx in range(0, S, step):
            t = (xx * 0.35 + yy * 0.65) / float(S)
            c = tuple(int(top[i] * (1 - t) + bot[i] * t) for i in range(3))
            gd.rectangle([xx, yy, xx + step, yy + step], fill=c + (255,))
    mask = rounded_mask(S, int(S * 0.225))
    img.paste(grad, (0, 0), mask)

    # 内描边细高光（用独立层叠加，保证 alpha 真正半透明）
    overlay = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    pad = int(S * 0.026)
    od.rounded_rectangle(
        [pad, pad, S - 1 - pad, S - 1 - pad],
        radius=int(S * 0.20), outline=(255, 255, 255, 30), width=int(S * 0.010),
    )
    img = Image.alpha_composite(img, overlay)
    d = ImageDraw.Draw(img)

    mint = (82, 222, 158, 255)
    # 主体：横向电池外框（粗描边，小尺寸依然清楚）
    bx0, by0, bx1, by1 = int(S * 0.135), int(S * 0.285), int(S * 0.79), int(S * 0.715)
    bw = int(S * 0.064)
    d.rounded_rectangle([bx0, by0, bx1, by1], radius=int(S * 0.085), outline=mint, width=bw)
    # 电极帽
    d.rounded_rectangle(
        [int(S * 0.825), int(S * 0.405), int(S * 0.895), int(S * 0.595)],
        radius=int(S * 0.03), fill=mint,
    )

    # 内部左侧柔和电量底块（独立层 alpha 叠加，不再叠出死黑）
    inner = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    idr = ImageDraw.Draw(inner)
    idr.rounded_rectangle(
        [int(S * 0.205), int(S * 0.355), int(S * 0.46), int(S * 0.645)],
        radius=int(S * 0.035), fill=(82, 222, 158, 95),
    )
    img = Image.alpha_composite(img, inner)
    d = ImageDraw.Draw(img)

    # 中央闪电（圆润感造型）
    bolt = [
        (0.575, 0.335), (0.375, 0.525), (0.49, 0.525),
        (0.425, 0.665), (0.645, 0.47), (0.53, 0.47),
    ]
    pts = [(int(S * x), int(S * y)) for x, y in bolt]
    d.polygon(pts, fill=(255, 205, 86, 255))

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
