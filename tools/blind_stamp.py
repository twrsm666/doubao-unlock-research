import os, random
from PIL import Image, ImageDraw, ImageFont

def make_blind_copy(src_path: str, dst_path: str, code: str = None) -> str:
    code = code or f"{random.randint(100000, 999999)}"
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    im = Image.open(src_path).convert("RGB")
    draw = ImageDraw.Draw(im)
    w, h = im.size
    box_w = max(180, min(320, int(w * 0.28)))
    box_h = max(56, min(96, int(h * 0.12)))
    draw.rectangle([10, 10, 10 + box_w, 10 + box_h], fill=(255, 255, 255), outline=(220, 20, 20), width=4)
    font = None
    for fp in (r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\consolab.ttf", r"C:\Windows\Fonts\msyhbd.ttc"):
        if os.path.exists(fp):
            font = ImageFont.truetype(fp, max(28, int(box_h * 0.6)))
            break
    font = font or ImageFont.load_default()
    draw.text((22, 18), code, fill=(200, 0, 0), font=font)
    im.save(dst_path, "PNG")
    return code
