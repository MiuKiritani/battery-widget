# -*- coding: utf-8 -*-
"""生成液态玻璃质感软件多尺寸图标 app.ico 与托盘高清图 app.png"""
import math
import os
from PIL import Image, ImageDraw, ImageFilter, ImageChops

HERE = os.path.dirname(os.path.abspath(__file__))


def squircle_pts(cx, cy, w, h, n=4.4, steps=360):
    a, b = w / 2.0, h / 2.0
    exp = 2.0 / n
    pts = []
    for i in range(steps):
        t = 2 * math.pi * i / steps
        ct, st = math.cos(t), math.sin(t)
        x = a * (1 if ct >= 0 else -1) * (abs(ct) ** exp)
        y = b * (1 if st >= 0 else -1) * (abs(st) ** exp)
        pts.append((cx + x, cy + y))
    return pts


def vgrad(w, h, top, bot, diag=False):
    col = Image.new("RGBA", (1, h))
    col.putdata([tuple(int(round(top[i] + (bot[i] - top[i]) * (y / max(1, h - 1)))) for i in range(4)) for y in range(h)])
    return col.resize((w, h), Image.NEAREST)


def masked_grad(mask, top, bot):
    g = vgrad(mask.width, mask.height, top, bot)
    g.putalpha(ImageChops.multiply(mask, g.getchannel("A")))
    return g


def build_master():
    S = 256 * 6
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    pad = S * 0.055
    W = S - 2 * pad
    cx = cy = S / 2.0

    # 1. 底部柔和外投影
    sh_m = Image.new("L", (S, S), 0)
    ImageDraw.Draw(sh_m).polygon(squircle_pts(cx, cy + S * 0.016, W, W, n=4.4), fill=255)
    sh_m = sh_m.filter(ImageFilter.GaussianBlur(S * 0.028))
    sh = Image.new("RGBA", (S, S), (12, 60, 38, 90))
    sh.putalpha(sh_m.point(lambda v: v * 90 // 255))
    im.alpha_composite(sh)

    # 2. 祖母绿琉璃底托（顶亮底深渐变）
    body_m = Image.new("L", (S, S), 0)
    ImageDraw.Draw(body_m).polygon(squircle_pts(cx, cy, W, W, n=4.4), fill=255)
    im.alpha_composite(masked_grad(body_m, (92, 228, 150, 255), (24, 164, 98, 255)))

    # 3. 边缘高光折射环（上/下沿亮、两侧柔和）
    rim = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(rim).polygon(squircle_pts(cx, cy, W - S * 0.016, W - S * 0.016, n=4.4), outline=(255, 255, 255, 255), width=int(S * 0.016))
    env = Image.new("L", (1, S))
    ep = []
    for y in range(S):
        t = y / float(S - 1)
        val = 0.36 + 0.64 * (math.cos(2 * math.pi * t) + 1) / 2
        ep.append(int(230 * val))
    env.putdata(ep)
    rim.putalpha(ImageChops.multiply(rim.getchannel("A"), env.resize((S, S))))
    im.alpha_composite(rim)

    inner_m = Image.new("L", (S, S), 0)
    ImageDraw.Draw(inner_m).polygon(squircle_pts(cx, cy, W - S * 0.04, W - S * 0.04, n=4.4), fill=255)

    # 4. 顶部透镜高光带 + 左上焦点高光点
    gl = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(gl).ellipse([S * 0.17, S * 0.10, S * 0.83, S * 0.30], fill=(255, 255, 255, 125))
    gl = gl.filter(ImageFilter.GaussianBlur(S * 0.03))
    gl.putalpha(ImageChops.multiply(gl.getchannel("A"), inner_m))
    im.alpha_composite(gl)

    gt = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(gt).ellipse([S * 0.22, S * 0.15, S * 0.40, S * 0.21], fill=(255, 255, 255, 195))
    gt = gt.filter(ImageFilter.GaussianBlur(S * 0.012))
    gt.putalpha(ImageChops.multiply(gt.getchannel("A"), inner_m))
    im.alpha_composite(gt)

    # 5. 底部聚光弧
    ca = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(ca).arc([S * 0.16, S * 0.70, S * 0.84, S * 0.94], start=20, end=160, fill=(255, 255, 255, 165), width=int(S * 0.02))
    ca = ca.filter(ImageFilter.GaussianBlur(S * 0.012))
    ca.putalpha(ImageChops.multiply(ca.getchannel("A"), inner_m))
    im.alpha_composite(ca)

    # 6. 白色玻璃质感电池主体（带微阴影与高光渐变）
    d_layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    dd = ImageDraw.Draw(d_layer)
    bx0, by0, bx1, by1 = S * 0.135, S * 0.325, S * 0.765, S * 0.675
    dd.rounded_rectangle([bx0 + S * 0.008, by0 + S * 0.016, bx1 + S * 0.008, by1 + S * 0.016],
                         radius=S * 0.095, fill=(8, 80, 42, 70))
    dd.rounded_rectangle([S * 0.80, S * 0.43, S * 0.875, S * 0.57], radius=S * 0.024, fill=(8, 80, 42, 70))
    d_layer = d_layer.filter(ImageFilter.GaussianBlur(S * 0.008))
    im.alpha_composite(d_layer)

    bm = Image.new("L", (S, S), 0)
    ImageDraw.Draw(bm).rounded_rectangle([bx0, by0, bx1, by1], radius=S * 0.095, fill=255)
    ImageDraw.Draw(bm).rounded_rectangle([S * 0.80, S * 0.43, S * 0.875, S * 0.57], radius=S * 0.024, fill=255)
    im.alpha_composite(masked_grad(bm, (255, 255, 255, 255), (232, 248, 239, 255)))

    # 7. 翠绿渐变闪电（清晰居中）
    bolt = [(0.555, 0.38), (0.385, 0.53), (0.482, 0.53), (0.435, 0.625), (0.625, 0.468), (0.525, 0.468)]
    # scale bolt into battery interior region (0.135..0.765, 0.325..0.675)
    b_pts = [(S * x, S * y) for x, y in bolt]
    bkm = Image.new("L", (S, S), 0)
    ImageDraw.Draw(bkm).polygon(b_pts, fill=255)
    im.alpha_composite(masked_grad(bkm, (16, 162, 88, 255), (44, 200, 114, 255)))

    return im.resize((256, 256), Image.LANCZOS)


def main():
    master = build_master()
    png_path = os.path.join(HERE, "app.png")
    ico_path = os.path.join(HERE, "app.ico")
    master.save(png_path)
    master.save(ico_path, sizes=[(16, 16), (20, 20), (24, 24), (32, 32), (40, 40), (48, 48), (64, 64), (128, 128), (256, 256)])
    prev = Image.new("RGBA", (420, 120), (235, 237, 242, 255))
    x = 16
    for s in (16, 24, 32, 48, 64):
        r = master.resize((s, s), Image.LANCZOS)
        prev.alpha_composite(r, (x, 60 - s // 2))
        x += s + 26
    r128 = master.resize((96, 96), Image.LANCZOS)
    prev.alpha_composite(r128, (290, 12))
    prev.save(os.path.join(HERE, "icon_preview.png"))
    print("icons saved")


if __name__ == "__main__":
    main()
