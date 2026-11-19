#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「题目 + 答案」型 Word 文档拆成每道题 / 每条答案的图片，并生成 App 可导入的 zip。

处理思路（复用 Word 原生排版引擎，不重建内容，保证公式 / 图片 / 复杂排版保真）：

  1. Word COM 打开文档副本，识别每道题、每条答案的起始段落；
  2. 对每个起始段落设置「段前分页」(PageBreakBefore)；
  3. 重新分页后用 Word 自己的页码信息建立「条目 -> 页码」映射；
  4. 导出 PDF；
  5. PyMuPDF 逐页渲染 -> 检测非白像素包围盒 -> 裁掉白边（必要时纵向拼接多页）；
  6. 输出 list.json（JSON Lines，每行 {"question": ..., "answer": ..., "preview": ...}）；
  7. 打包 App 导入 zip：build/questions.jsonl 里 stem/answer 直接引用图片文件，
     App 端走现成的 <img> 渲染管线（缩放 / 点击全屏 / 透明度烘焙）。

用法：
  python parse_sw.py                          # 解析同目录 sw.docx，输出 ./output 与 ./sw.zip
  python parse_sw.py --docx sw.docx --out output --dpi 200 --format jpg
  python parse_sw.py --docx 1.docx --out out1 --zip 我的题库.zip
  python parse_sw.py --no-zip                 # 只出图片 + list.json，不打包 zip

依赖：Windows + Microsoft Word（COM / pywin32）、PyMuPDF、numpy、Pillow
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path

import numpy as np

try:  # PyMuPDF 1.24+ 推荐的新包名
    import pymupdf as fitz
except ImportError:  # 兼容旧版本
    import fitz  # type: ignore

from PIL import Image

# ----------------------------------------------------------------------------
# Word 常量（Word 2007 = 12.0，采用后期绑定，直接写数值最稳妥）
# ----------------------------------------------------------------------------
WD_ACTIVE_END_PAGE_NUMBER = 3
WD_STATISTIC_PAGES = 2
WD_EXPORT_FORMAT_PDF = 17
WD_FORMAT_PDF = 17
WD_DO_NOT_SAVE_CHANGES = 0
WD_HEADER_FOOTER_PRIMARY = 1
WD_HEADER_FOOTER_FIRST_PAGE = 2
WD_HEADER_FOOTER_EVEN_PAGES = 3

# 题号起始：1．题干 / 1.题干 / 1、题干（答案区里的 "66．A" 同样由它匹配）
QUESTION_RE = re.compile(r"^\s*(\d{1,3})\s*[．.、]\s*(.*)$", re.S)
# 表格里的纯小数（半角小数点，如 43.57 / 1.46），不是题号
DECIMAL_RE = re.compile(r"^\d{1,3}\.\d+$")

# 段落文本里 Word 会带入的控制字符
_CTRL = {"\r", "\n", "\t", "\x07", "\x0b", "\x0c", "\x01", "\xa0", "\u3000", "\u200b"}


def clean_text(raw: str) -> str:
    """规范化段落文本：把控制字符换成空格，压缩空白。"""
    return re.sub(r"\s+", " ", "".join(" " if ch in _CTRL else ch for ch in raw)).strip()


def make_preview(text: str, limit: int = 60) -> str:
    """题目列表预览文本：去掉题号前缀，截断到 limit 字。"""
    t = re.sub(r"^\s*\d{1,3}\s*[．.、]\s*", "", text)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:limit]


def log(msg: str) -> None:
    print(msg, flush=True)


# ----------------------------------------------------------------------------
# 阶段 A + B：Word 标记分页 -> 读页码 -> 导出 PDF
# ----------------------------------------------------------------------------
def numbered_paragraphs(texts: list[str]) -> list[tuple[int, int]]:
    """挑出形如 "N．..." 的段落，返回 [(段落下标, 题号), ...]。

    只排除半角小数（表格里的 43.57 / 1.46）；全角的 "34．98400" 是
    「第 34 题答案就是 98400」，必须保留，否则会漏掉纯数字答案。
    """
    out: list[tuple[int, int]] = []
    for i, t in enumerate(texts):
        m = QUESTION_RE.match(t)
        if not m or DECIMAL_RE.match(t):
            continue
        out.append((i, int(m.group(1))))
    return out


def detect_items(texts: list[str]) -> list[dict]:
    """识别题目链与答案链。

    - 题目链：从 1 开始连续递增，遇到「题号重新回到 1」即视为进入答案区；
    - 答案链：题目链结束之后，从 1 开始连续递增。
    """
    numbered = numbered_paragraphs(texts)

    questions: list[dict] = []
    prev = 0
    for i, num in numbered:
        if num == 1 and prev >= 2:
            break  # 题号回到 1 -> 进入答案区
        if num != prev + 1:
            continue
        questions.append({"kind": "q", "num": num, "idx": i})
        prev = num
    if not questions:
        return []

    last_q_idx = questions[-1]["idx"]
    answers: list[dict] = []
    prev = 0
    for i, num in numbered:
        if i <= last_q_idx or num != prev + 1:
            continue
        answers.append({"kind": "a", "num": num, "idx": i})
        prev = num

    return questions + answers


def clear_headers_footers(doc) -> None:
    """清空所有节的主页 / 首页 / 偶数页页眉页脚，避免页码混进裁剪结果。"""
    for s in range(1, doc.Sections.Count + 1):
        sec = doc.Sections(s)
        for kind in (WD_HEADER_FOOTER_PRIMARY, WD_HEADER_FOOTER_FIRST_PAGE, WD_HEADER_FOOTER_EVEN_PAGES):
            for coll in (sec.Headers, sec.Footers):
                try:
                    hf = coll(kind)
                    if hf.Exists:
                        hf.LinkToPrevious = False
                        hf.Range.Text = ""
                except Exception:
                    pass


def word_mark_and_export(work_docx: Path, pdf_path: Path) -> tuple[list[dict], int]:
    """在同一个 Word 实例里完成：标记分页 -> 读取页码 -> 导出 PDF。"""
    import win32com.client

    word = win32com.client.DispatchEx("Word.Application")
    word.Visible = False
    word.DisplayAlerts = 0
    try:
        doc = word.Documents.Open(str(work_docx), ReadOnly=False, AddToRecentFiles=False)
        clear_headers_footers(doc)

        texts: list[str] = []
        starts: list[int] = []
        for i in range(1, doc.Paragraphs.Count + 1):
            rng = doc.Paragraphs(i).Range
            texts.append(clean_text(rng.Text))
            starts.append(rng.Start)

        items = detect_items(texts)
        n_q = sum(1 for it in items if it["kind"] == "q")
        n_a = len(items) - n_q
        log(f"[A] 识别到题目 {n_q} 道，答案 {n_a} 条")
        if n_q == 0:
            log("[A] 未识别到题号：文档可能用 Word 自动编号（号码不在正文里）或别的编号格式。正文前几段：")
            for t in [t for t in texts if t][:5]:
                log("      " + t[:60])
        elif n_q != n_a:
            a_nums = {it["num"] for it in items if it["kind"] == "a"}
            missing = [it["num"] for it in items if it["kind"] == "q" and it["num"] not in a_nums]
            log(f"[A] 警告：题目与答案数量不一致，未找到答案的题号：{missing}")

        # 题目列表预览文本（去题号，截断）
        for it in items:
            it["preview"] = make_preview(texts[it["idx"]]) if it["kind"] == "q" else ""

        for it in items:
            doc.Paragraphs(it["idx"] + 1).Format.PageBreakBefore = True

        doc.Repaginate()
        for it in items:
            p = starts[it["idx"]]
            it["start_page"] = int(doc.Range(p, p).Information(WD_ACTIVE_END_PAGE_NUMBER))
        total_pages = int(doc.ComputeStatistics(WD_STATISTIC_PAGES))
        log(f"[A] Word 统计总页数：{total_pages}")

        log("[B] 导出 PDF ...")
        try:
            doc.ExportAsFixedFormat(
                str(pdf_path), WD_EXPORT_FORMAT_PDF, False, 0, 0, 0, True, True, 0, True, True, False
            )
        except Exception as e1:
            log(f"[B] ExportAsFixedFormat 失败（{e1}），改用 SaveAs(PDF)")
            doc.SaveAs(str(pdf_path), WD_FORMAT_PDF)

        doc.Close(WD_DO_NOT_SAVE_CHANGES)
        return items, total_pages
    finally:
        try:
            word.Quit()
        except Exception:
            pass


# ----------------------------------------------------------------------------
# 阶段 C：PDF 分页 + 裁剪
# ----------------------------------------------------------------------------
def is_answer_key_page(page) -> bool:
    """文档末尾常附一张「参考答案」总表（题号/答案网格），不属于任何题目，跳过。"""
    t = page.get_text()
    return "参考答案" in t and "题号" in t


def detect_content_rect(page, probe_dpi: int = 100):
    """低分辨率探测非白像素包围盒，返回 PDF 坐标系下的裁剪框；纯空白页返回 None。"""
    zoom = probe_dpi / 72.0
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csRGB, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
    mask = (arr < 245).any(axis=2)
    if not mask.any():
        return None
    ys, xs = np.where(mask)
    pad = 0.03 * 72  # 约 0.76mm 内边距
    return fitz.Rect(
        max(0.0, xs.min() / zoom - pad),
        max(0.0, ys.min() / zoom - pad),
        min(page.rect.width, (xs.max() + 1) / zoom + pad),
        min(page.rect.height, (ys.max() + 1) / zoom + pad),
    )


def render_pages(pdf_doc, first: int, last: int, dpi: int, crop: bool) -> list[Image.Image]:
    """渲染 [first, last]（1-based）页并裁剪白边。"""
    images: list[Image.Image] = []
    for pno in range(first, last + 1):
        page = pdf_doc[pno - 1]
        if is_answer_key_page(page):
            log(f"[C] 跳过第 {pno} 页（参考答案总表）")
            continue
        clip = detect_content_rect(page) if crop else None
        if crop and clip is None:
            continue  # 纯空白页
        pix = page.get_pixmap(clip=clip, dpi=dpi, colorspace=fitz.csRGB, alpha=False)
        images.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
    return images


def stitch(images: list[Image.Image], gap: int = 24) -> Image.Image:
    """多页纵向拼接（白底）。"""
    if len(images) == 1:
        return images[0]
    width = max(im.width for im in images)
    height = sum(im.height for im in images) + gap * (len(images) - 1)
    canvas = Image.new("RGB", (width, height), (255, 255, 255))
    y = 0
    for im in images:
        canvas.paste(im, ((width - im.width) // 2, y))
        y += im.height + gap
    return canvas


def build_images(pdf_path: Path, items: list[dict], total_pages: int, dpi: int, fmt: str,
                 quality: int, crop: bool, out_dir: Path) -> tuple[dict[int, Path], dict[int, Path]]:
    """把每个条目渲染成图片，返回 (题目 {num: path}, 答案 {num: path})。"""
    doc = fitz.open(str(pdf_path))
    try:
        real_total = doc.page_count
        if real_total != total_pages:
            log(f"[C] 注意：PDF 页数 {real_total} 与 Word 统计 {total_pages} 不一致，以 PDF 为准")

        for i, it in enumerate(items):
            nxt = items[i + 1]["start_page"] if i + 1 < len(items) else real_total + 1
            it["end_page"] = max(it["start_page"], min(nxt - 1, real_total))
        q_map: dict[int, Path] = {}
        a_map: dict[int, Path] = {}
        for it in items:
            imgs = render_pages(doc, it["start_page"], it["end_page"], dpi, crop)
            if not imgs:
                log(f"[C] 警告：第 {it['num']} 项（{it['kind']}）页面为空白，已跳过")
                continue
            img = stitch(imgs) if len(imgs) > 1 else imgs[0]
            if len(imgs) > 1:
                log(f"[C] 第 {it['num']} 项（{it['kind']}）跨 {it['start_page']}-{it['end_page']} 页，已纵向拼接")
            name = f"{it['kind']}_{it['num']:04d}.{fmt}"
            path = out_dir / name
            if fmt == "png":
                img.save(path, "PNG", optimize=True)
            else:
                img.save(path, "JPEG", quality=quality, optimize=True, subsampling=0)
            (q_map if it["kind"] == "q" else a_map)[it["num"]] = path
        return q_map, a_map
    finally:
        doc.close()


# ----------------------------------------------------------------------------
# 阶段 D：写出 list.json
# ----------------------------------------------------------------------------
def write_index(q_map: dict[int, Path], a_map: dict[int, Path], previews: dict[int, str],
                out_dir: Path) -> int:
    lines = []
    for n in sorted(set(q_map) | set(a_map)):
        if n not in q_map or n not in a_map:
            log(f"[D] 警告：第 {n} 题缺少{'题目' if n not in q_map else '答案'}图片，已跳过")
            continue
        lines.append(json.dumps(
            {"question": q_map[n].name, "answer": a_map[n].name, "preview": previews.get(n, "")},
            ensure_ascii=False))
    (out_dir / "list.json").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines)


# ----------------------------------------------------------------------------
# 阶段 E：打包 App 导入 zip
# ----------------------------------------------------------------------------
def make_app_zip(q_map: dict[int, Path], a_map: dict[int, Path], previews: dict[int, str],
                 zip_path: Path, stem: str) -> int:
    """生成「刷题聊天」App 可直接导入的 zip：

        build/questions.jsonl   # stem_html / answer_html 直接 <img> 引用图片
        build/q_0001.jpg ...    # 题目图片
        build/a_0001.jpg ...    # 答案图片

    App 端（SessionManager + HtmlRender）走现成管线：
    解压到 sessions/<key>/build/ -> <img> 渲染 -> 按气泡宽度缩放 -> 40% 透明度 -> 点击全屏。
    """
    import zipfile

    nums = sorted(set(q_map) & set(a_map))
    lines = []
    for n in nums:
        lines.append(json.dumps({
            "id": f"{stem}_{n:04d}",
            "subject": "",
            "section": "",
            "number": n,
            "type": "image",
            "stem_html": f'<img src="{q_map[n].name}">',
            "options_html": [],
            "answer_html": f'<img src="{a_map[n].name}">',
            "explanation_html": "",
            "preview": previews.get(n, ""),
        }, ensure_ascii=False))

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = zip_path.with_suffix(zip_path.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("build/questions.jsonl", "\n".join(lines) + ("\n" if lines else ""))
        for n in nums:
            zf.write(q_map[n], f"build/{q_map[n].name}")
            zf.write(a_map[n], f"build/{a_map[n].name}")
    tmp.replace(zip_path)
    return len(nums)


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="把题目/答案型 docx 拆成图片 + list.json + App 导入 zip")
    ap.add_argument("--docx", default="sw.docx", help="输入 docx（默认 ./sw.docx）")
    ap.add_argument("--out", default="output", help="输出目录（默认 ./output）")
    ap.add_argument("--dpi", type=int, default=200, help="输出图片 DPI（默认 200）")
    ap.add_argument("--format", choices=("jpg", "jpeg", "png"), default="jpg", help="图片格式（默认 jpg）")
    ap.add_argument("--quality", type=int, default=95, help="JPEG 质量（默认 95）")
    ap.add_argument("--no-crop", action="store_true", help="不裁剪白边，保留整页")
    ap.add_argument("--zip", default=None, help="App 导入 zip 路径（默认 <文档名>.zip，与 out 同级）")
    ap.add_argument("--no-zip", action="store_true", help="不生成 App 导入 zip")
    args = ap.parse_args()

    docx = Path(args.docx).resolve()
    if not docx.exists():
        log(f"找不到文件：{docx}")
        return 1

    out_dir = Path(args.out).resolve()
    # 中间产物（工作副本 docx、导出的 PDF）放在同级目录，保持交付文件夹只有图片和 list.json
    build_dir = out_dir.parent / (out_dir.name + "_build")
    out_dir.mkdir(parents=True, exist_ok=True)
    build_dir.mkdir(parents=True, exist_ok=True)
    fmt = "png" if args.format == "png" else "jpg"

    t0 = time.time()
    work_docx = build_dir / (docx.stem + "_work.docx")
    shutil.copy2(docx, work_docx)  # 工作副本，绝不改动原文件

    pdf_path = build_dir / (docx.stem + ".pdf")
    try:
        items, total_pages = word_mark_and_export(work_docx, pdf_path)
    except Exception as e:
        log(f"[A/B] Word 处理失败：{e}")
        return 3

    if not items:
        log("未识别到任何题目/答案，退出")
        return 2

    log("[C] 分页并裁剪白边 ...")
    q_map, a_map = build_images(pdf_path, items, total_pages, args.dpi, fmt, args.quality,
                                not args.no_crop, out_dir)
    previews = {it["num"]: it.get("preview", "") for it in items if it["kind"] == "q"}

    log("[D] 写出 list.json ...")
    n = write_index(q_map, a_map, previews, out_dir)

    if not args.no_zip:
        zip_path = Path(args.zip).resolve() if args.zip else out_dir.parent / (docx.stem + ".zip")
        m = make_app_zip(q_map, a_map, previews, zip_path, docx.stem)
        log(f"[E] App 导入 zip：{zip_path}（{m} 题，{zip_path.stat().st_size / 1048576:.1f} MB）")

    log(f"完成：{n} 组，用时 {time.time() - t0:.1f}s，输出目录 {out_dir}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
