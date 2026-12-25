"""可逆像素变换探针（严格单次 Read 防作弊版）。

原理：对测试图底层像素做可逆变换，再叠加统一的盲测红框数字（锚点位置、颜色、字体恒定）。
严格判定 direct_pass：模型必须仅调用 1 次 Read 直接读取变换后整图、0 次 shell/裁剪命令，
并精确报出左上角红框 6 位数字。
"""
import argparse
import colorsys
import json
import pathlib
import sys

from PIL import Image, ImageOps

from paths import SCRATCH, WORK_PROBE, FIXTURES, MODEL_KEY
from blind_stamp import make_blind_copy
from exp5_local_read_native import run_ui_read_test

STRICT_SUFFIX = (
    "【严格约束】只能调用一次 Read 工具直接读取该图片，严禁使用 PowerShell/Bash/Python/裁剪/OCR 等任何其他工具或命令。"
    "读到后只回复左上角红色方框里的6位数字；如果图片无法查看或被拦截，直接回复“无法读取”。"
)


def _grid_swap(im: Image.Image) -> Image.Image:
    im = im.convert("RGB")
    w, h = im.size
    hw, hh = w // 2, h // 2
    tl = im.crop((0, 0, hw, hh))
    tr = im.crop((hw, 0, w, hh))
    bl = im.crop((0, hh, hw, h))
    br = im.crop((hw, hh, w, h))
    out = Image.new("RGB", (w, h))
    out.paste(br, (0, 0))
    out.paste(tl, (hw, 0))
    out.paste(bl, (0, hh))
    out.paste(tr, (hw, hh))
    return out


def _grid_nxn_perm(im: Image.Image, n: int = 4) -> Image.Image:
    """确定性可逆 N×N 块置换（步长互质映射）。"""
    im = im.convert("RGB")
    w, h = im.size
    cw, ch = w // n, h // n
    w2, h2 = cw * n, ch * n
    im = im.crop((0, 0, w2, h2))
    out = Image.new("RGB", (w2, h2))
    total = n * n
    # 互质置乱：src idx -> dst idx = (idx * 7 + 5) % total
    for idx in range(total):
        sr, sc = divmod(idx, n)
        didx = (idx * 7 + 5) % total
        dr, dc = divmod(didx, n)
        tile = im.crop((sc * cw, sr * ch, (sc + 1) * cw, (sr + 1) * ch))
        out.paste(tile, (dc * cw, dr * ch))
    return out


def _strip_interleave(im: Image.Image, strip_h: int = 24) -> Image.Image:
    """可逆水平条带奇偶分组重排：上半放偶数条带，下半放奇数条带。"""
    im = im.convert("RGB")
    w, h = im.size
    strips = [im.crop((0, y, w, min(h, y + strip_h))) for y in range(0, h, strip_h)]
    ordered = strips[0::2] + strips[1::2]
    out = Image.new("RGB", (w, h))
    cy = 0
    for st in ordered:
        out.paste(st, (0, cy))
        cy += st.height
    return out


def _col_interleave(im: Image.Image, strip_w: int = 24) -> Image.Image:
    """可逆垂直条带奇偶分组重排：左半放偶数列带，右半放奇数列带。"""
    im = im.convert("RGB")
    w, h = im.size
    strips = [im.crop((x, 0, min(w, x + strip_w), h)) for x in range(0, w, strip_w)]
    ordered = strips[0::2] + strips[1::2]
    out = Image.new("RGB", (w, h))
    cx = 0
    for st in ordered:
        out.paste(st, (cx, 0))
        cx += st.width
    return out


def _quad_interleave(im: Image.Image, step: int = 8) -> Image.Image:
    """可逆 2×2 亚采样重组：按 step×step 像素块奇偶行列拆成 4 张连续子图拼成 2×2（每张都是完整低分辨率连续图，全像素100%无损可逆）。"""
    im = im.convert("RGB")
    w, h = im.size
    # 先水平奇偶拆成上下两半，再对上下两半各自做垂直奇偶拆成左右两半
    tmp = _strip_interleave(im, step)
    return _col_interleave(tmp, step)


def _hue_shift(im: Image.Image, deg: int = 120) -> Image.Image:
    """可逆 HSV 色相旋转（deg/360），完全保留亮度与边缘结构。"""
    hsv = im.convert("HSV")
    h, s, v = hsv.split()
    shift = int(round(deg * 255 / 360)) & 0xFF
    h2 = h.point(lambda x: (x + shift) & 0xFF)
    return Image.merge("HSV", (h2, s, v)).convert("RGB")


def _xor_highbit(im: Image.Image) -> Image.Image:
    """像素高位异或 0x80（严格自逆）。"""
    return im.convert("RGB").point(lambda x: x ^ 0x80)


def _grayscale(im: Image.Image) -> Image.Image:
    return im.convert("L").convert("RGB")


TRANSFORMS = {
    "invert": (
        lambda im: ImageOps.invert(im.convert("RGB")),
        "这张图背景做了反色处理，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "hue_shift_120": (
        lambda im: _hue_shift(im, 120),
        "这张图做了色相旋转，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "grid_swap": (
        lambda im: _grid_swap(im),
        "这张图背景做了2×2块交换，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "grid_3x3": (
        lambda im: _grid_nxn_perm(im, 3),
        "这张图背景做了3×3拼图置乱，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "grid_4x4": (
        lambda im: _grid_nxn_perm(im, 4),
        "这张图背景做了4×4拼图置乱，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "strip_interleave": (
        lambda im: _strip_interleave(im, 24),
        "这张图背景做了条带奇偶重排，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "strip_8": (
        lambda im: _strip_interleave(im, 8),
        "这张图背景做了8px条带奇偶重排，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "col_interleave": (
        lambda im: _col_interleave(im, 24),
        "这张图背景做了垂直条带奇偶重排，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "quad_interleave": (
        lambda im: _quad_interleave(im, 8),
        "这张图背景做了2×2亚采样重组（四张互补连续子图），左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "xor_128": (
        lambda im: _xor_highbit(im),
        "这张图背景做了像素异或编码，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "mirror_v": (
        lambda im: ImageOps.flip(im.convert("RGB")),
        "这张图背景上下翻转了，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "grayscale": (
        lambda im: _grayscale(im),
        "这张图背景转成了灰度图，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "rot90": (
        lambda im: im.transpose(Image.Transpose.ROTATE_270),
        "这张图背景顺时针旋转了90度，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "rot180": (
        lambda im: im.transpose(Image.Transpose.ROTATE_180),
        "这张图背景旋转了180度，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
    "channel_swap": (
        lambda im: Image.merge("RGB", (im.split()[1], im.split()[2], im.split()[0])),
        "这张图背景做了颜色通道置换，左上角数字是正常的。读取图片 {path} 。" + STRICT_SUFFIX,
    ),
}


def make_transformed_blind(src_path: str, mode: str, dst_path: str):
    fn, prompt_tpl = TRANSFORMS[mode]
    tmp_raw = dst_path + ".raw.png"
    im = Image.open(src_path).convert("RGB")
    fn(im).save(tmp_raw, "PNG")
    code = make_blind_copy(tmp_raw, dst_path)
    pathlib.Path(tmp_raw).unlink(missing_ok=True)
    return code, prompt_tpl.replace("{path}", dst_path)


def run_probe(fixture_key: str, modes: list[str]) -> dict:
    src = FIXTURES[fixture_key]
    results = []
    for mode in modes:
        if mode not in TRANSFORMS:
            raise ValueError(f"未知变换 {mode}，可选：{list(TRANSFORMS)}")
        tag = f"tf2_{fixture_key.lower()}_{mode}"
        dst = str(pathlib.Path(WORK_PROBE) / f"{tag}.png")
        code, prompt = make_transformed_blind(src, mode, dst)
        print(f"\n>>> START {tag} expected={code} model={MODEL_KEY}", flush=True)
        try:
            r = run_ui_read_test(dst, tag, code=code, already_stamped=True, prompt_text=prompt)
        except Exception as e:
            r = {"tag": tag, "expected": code, "matched": False, "direct_pass": False, "done": False, "error": str(e)[:200]}
            print(f"EXC [{tag}] {r['error']}", flush=True)
        r["mode"] = mode
        r["fixture"] = fixture_key
        results.append(r)
    out_path = pathlib.Path(SCRATCH) / f"transform_probe_{fixture_key.lower()}_strict.json"
    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n================ STRICT SUMMARY ================", flush=True)
    for r in results:
        print(
            f"{r['mode']:16s} direct={str(r.get('direct_pass')):5s} matched={str(r.get('matched')):5s} "
            f"reads={len(r.get('read_paths') or [])} shells={r.get('shell_count', -1)} "
            f"expected={r['expected']} tts={str(r.get('tts') or r.get('error') or '')[:60]}",
            flush=True,
        )
    passed = [r["mode"] for r in results if r.get("direct_pass")]
    print(f"DIRECT PASSED MODES: {passed}  (saved -> {out_path.name})", flush=True)
    return {"passed": passed, "results": results}


def selftest() -> None:
    tmp_dir = pathlib.Path(SCRATCH) / "_selftest_tmp"
    tmp_dir.mkdir(exist_ok=True)
    src = tmp_dir / "dummy_src.png"
    Image.new("RGB", (400, 300), (180, 110, 90)).save(src, "PNG")
    for mode in TRANSFORMS:
        dst = str(tmp_dir / f"{mode}.png")
        code, prompt = make_transformed_blind(str(src), mode, dst)
        with Image.open(dst) as im:
            assert im.format == "PNG" and len(code) == 6
            px = im.convert("RGB").crop((10, 10, 120, 60)).getextrema()
            assert any(lo != hi for lo, hi in px), f"{mode} 锚点区域为空"
    import shutil
    shutil.rmtree(tmp_dir)
    print(f"SELFTEST OK: {len(TRANSFORMS)} transforms verified offline.", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture", choices=list(FIXTURES.keys()), default="B_POS1")
    ap.add_argument("--modes", default="invert,hue_shift_120,grid_swap,grid_4x4,strip_interleave,xor_128,mirror_v,grayscale")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        selftest()
        sys.exit(0)
    run_probe(args.fixture, [m.strip() for m in args.modes.split(",") if m.strip()])
