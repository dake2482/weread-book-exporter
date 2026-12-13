#!/usr/bin/env python3
"""export_book_ego.py — 上游 export_book.py 的修正版入口

上游文件保持不动，在运行时替换/补充它的 PDF 环节：

1. 章内小标题（章节文件里的 "## 标题" 行）。上游的 PDF 渲染不认识 Markdown 标题，
   会把 "## 标题" 当普通段落原样输出。这里渲染成小标题样式（p.sub-head）。
   EPUB 与两个 Markdown 文件上游本来就能正确处理，不受影响。
2. 「第 N 条」徽章。上游只要引文块以数字开头就加徽章（本意是给法条用的），
   会把小标题 "1.核心要求" 渲染成 "第 1 条 .核心要求"。这里只在原文确实写了「第N条」时才加。
3. 加粗行与后文的粘连（refine_chapter_text）。上游把不含句末标点的加粗行当成段首引导语，
   把下一行并进加粗标记里，得到 "**图1-2海盗指标**海盗指标（PirateMetrics）：…" 这种
   标题与正文粘连、整行变粗的结果。这里按行宽判断：写满整行的加粗行才是一句话被折行断开。
4. PDF 文本层的汉字编码（fix_pdf_unicode）。Chromium 生成 PDF 时，会把约一成常用汉字
   （一、人、自、用、生、长……）的「字形 → 字符」对照写成外观相同的部首编码
   （人→⼈ U+2F08），导致在 PDF 里搜不到这些字、复制出来也是另一种字符。
   这里在生成之后把对照表改回对应的汉字。

用法:
  python export_book_ego.py <微信读书链接或ID>       抓取完成后导出三种格式
  python export_book_ego.py --fix-unicode <pdf路径>   只修正一份已有 PDF 的文本层
"""
import asyncio
import json
import os
import re
import sys
import unicodedata

import export_book as upstream

_upstream_md_to_html = upstream.md_to_html_simple
_HEADING = re.compile(r"^#{2,4}\s+(.+)$")


def md_to_html_simple(md_text, img_dir):
    """连续的普通段落交给上游处理；Markdown 小标题单独渲染成 p.sub-head"""
    out, run = [], []

    def flush():
        if run:
            out.append(_upstream_md_to_html("\n\n".join(run), img_dir))
            run.clear()

    for para in (p.strip() for p in md_text.split("\n\n")):
        m = _HEADING.match(para)
        if m:
            flush()
            out.append('<p class="sub-head">%s</p>' % re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", m.group(1)))
        else:
            run.append(para)
    flush()
    return "\n".join(out)


def format_yw_html(inner):
    """引文块：只有原文确实写了「第N条」才提取徽章"""
    m = re.match(r"^第\s*(\d{1,4})\s*条\s*[:：]?\s*(.*)$", inner)
    if m:
        return f'<p class="yw"><span class="yw-badge">第 {m.group(1)} 条</span>{m.group(2)}</p>'
    return f"<p class=\"yw\">{inner}</p>"


upstream.md_to_html_simple = md_to_html_simple
upstream.format_yw_html = format_yw_html

_upstream_refine = upstream.refine_chapter_text
_line_width = [0.0]     # 本书画布上一整行的大致宽度（汉字计 1，ASCII 计 0.5），由 measure_line_width 填入


def _visual_width(text):
    return sum(0.5 if ch.isascii() else 1.0 for ch in text)


def measure_line_width(raw_dir):
    """量出画布上一整行的宽度：取正文行宽度的 98 分位（两端对齐的整行都顶到右边距，段末行较短）"""
    widths = []
    try:
        for fn in sorted(os.listdir(raw_dir)):
            if not (fn.startswith("page_") and fn.endswith(".json")):
                continue
            with open(os.path.join(raw_dir, fn), encoding="utf-8") as f:
                for b in json.load(f).get("blocks", []):
                    if b.get("type") == "line" and b.get("cls") == "js":
                        widths.append(_visual_width(b["text"]))
    except OSError:
        widths = []
    if not widths:
        return 0.0
    widths.sort()
    return widths[int(len(widths) * 0.98)]


def refine_chapter_text(text):
    """上游清洗之后再做一步修正：把被并进加粗行里的后续文字拆出来。

    上游把「不含句末标点的加粗行」一律当成段首引导语，把紧跟的下一行并进加粗标记里，
    得到 "**图1-2海盗指标**海盗指标（PirateMetrics）：…" 这种标题与正文粘连、整行变粗的结果。
    加粗行大多是独立的小标题、图题或表格单元；只有写满整行的加粗行才是一句话被折行断开、
    需要与下一行相连。这里按行宽判断：不到一行宽的加粗行，把后面的文字拆成独立的一段。
    """
    res = _upstream_refine(text)
    limit = 0.92 * _line_width[0] if _line_width[0] > 0 else 24.0

    def split(m):
        return "**%s**\n\n" % m.group(1) if _visual_width(m.group(1)) < limit else m.group(0)

    # 不限定行首：上游还会把加粗行接在上一段末尾（"…前文**4.留存阶段**后文"），后半同样要拆开
    return re.sub(r"\*\*([^*\n]+?)\*\*(?=\S)", split, res)


upstream.refine_chapter_text = refine_chapter_text

_upstream_build_markdown = upstream.build_markdown_files
_SPLIT_QUOTE = re.compile(r"^> \*\*(.*?)\*\*$", re.M)


def build_markdown_files(book_id, title, texts):
    """上游生成两个 Markdown 文件之后，改写笔记版里「分行的引文块」的写法。

    引文块里另起一行的条目（推荐人的名字与头衔各占一行）在章节文件里用 <br> 分隔。
    上游把引文块统一转成 "> **内容**"，于是得到 "> **张玫<br>头衔**"：<br> 夹在加粗标记内部，
    各家 Markdown 渲染器处理不一致，有的会把 ** 原样显示出来。
    这里改写成两行引用："> **张玫**" 换行 "> 头衔"。HTML 排版版保留 <br> 不变。
    """
    pure_md_path = _upstream_build_markdown(book_id, title, texts)
    with open(pure_md_path, encoding="utf-8") as f:
        text = f.read()

    def to_quote(m):
        parts = [p.strip() for p in m.group(1).split("<br>") if p.strip()]
        return "\n".join("> **%s**" % p for p in parts)

    fixed, n = _SPLIT_QUOTE.subn(lambda m: to_quote(m) if "<br>" in m.group(1) else m.group(0), text)
    if n:
        with open(pure_md_path, "w", encoding="utf-8") as f:
            f.write(fixed)
    return pure_md_path


upstream.build_markdown_files = build_markdown_files


# 部首补充区（U+2E80~U+2EF3）没有标准的汉字对应关系，按「与哪个汉字共用字形」确定
# （用系统字体 PingFang/冬青黑体/黑体-简/宋体-简 的字符表逐一比对，各字体结论一致）。
# 未列入的（例如 ⺎）在各字体里都是独立字形，无法确定对应哪个字，保持不动。
_RADICAL_HAN = {
    0x2ED3: "长", 0x2EC6: "角", 0x2EDB: "风", 0x2EC5: "见", 0x2EDA: "页", 0x2ED4: "门", 0x2EC4: "西",
    0x2EE2: "马", 0x2ECB: "车", 0x2E9F: "母", 0x2EC9: "贝", 0x2EDC: "飞", 0x2EDD: "食", 0x2EF0: "龙",
    0x2ED8: "青", 0x2EE3: "骨", 0x2EE9: "黄", 0x2EEC: "齐", 0x2EA0: "民", 0x2EC1: "虎", 0x2EE5: "鱼",
    0x2EE8: "麦", 0x2ED9: "韦", 0x2EE6: "鸟", 0x2EEE: "齿", 0x2EE4: "鬼",
}


def _radical_to_han(ch):
    """康熙部首 / 部首补充区字符 → 对应的汉字；不是这类字符或无法确定时返回 None"""
    cp = ord(ch)
    if 0x2F00 <= cp <= 0x2FD5:      # 康熙部首：Unicode 自带标准的兼容分解
        return unicodedata.normalize("NFKC", ch)
    if cp in _RADICAL_HAN:
        return _RADICAL_HAN[cp]
    compat = unicodedata.normalize("NFKC", ch)     # 部首补充区里少数几个 Unicode 也带了兼容分解（如 ⻳→龟）
    return compat if compat != ch and len(compat) == 1 else None


def _remapped_dst(dst):
    """ToUnicode 条目的目标 <....>（UTF-16BE）指向部首编码时，返回对应汉字的 <....>，否则 None"""
    try:
        text = bytes.fromhex(dst[1:-1]).decode("utf-16-be")
    except (ValueError, UnicodeDecodeError):
        return None
    if len(text) != 1:
        return None
    han = _radical_to_han(text)
    return "<%s>" % han.encode("utf-16-be").hex().upper() if han else None


def _fix_cmap(text):
    """改写一份 ToUnicode CMap，返回 (新文本, 改动条目数)"""
    changed = 0
    extra = []        # 由区间条目展开出来的 bfchar 条目 [(源编码, 目标)]，最后追加到对照表末尾

    def tokens(body):
        return re.findall(r"<[0-9A-Fa-f]+>|\[|\]", body)

    def do_bfchar(m):
        nonlocal changed
        toks = tokens(m.group(2))
        out, touched = [], False
        for i in range(0, len(toks) - 1, 2):
            new = _remapped_dst(toks[i + 1])
            if new:
                changed += 1
                touched = True
                toks[i + 1] = new
            out.append(toks[i] + " " + toks[i + 1])
        return "%s%d beginbfchar\n%s\nendbfchar" % (m.group(1), len(out), "\n".join(out)) if touched else m.group(0)

    def do_bfrange(m):
        nonlocal changed
        toks = tokens(m.group(2))
        out, touched, i = [], False, 0
        while i + 1 < len(toks):
            lo, hi = toks[i], toks[i + 1]
            i += 2
            if i < len(toks) and toks[i] == "[":          # <lo> <hi> [<d1> <d2> …]
                j = toks.index("]", i)
                items = []
                for it in toks[i + 1:j]:
                    new = _remapped_dst(it)
                    if new:
                        changed += 1
                        touched = True
                        it = new
                    items.append(it)
                i = j + 1
                out.append("%s %s [%s]" % (lo, hi, " ".join(items)))
                continue
            dst = toks[i]
            i += 1
            new = _remapped_dst(dst)
            a, b, d = int(lo[1:-1], 16), int(hi[1:-1], 16), int(dst[1:-1], 16)
            if lo == hi or not (d <= 0x2FDF and d + (b - a) >= 0x2E80):
                if new:
                    changed += 1
                    touched = True
                    dst = new
                out.append("%s %s %s" % (lo, hi, dst))
                continue
            # 区间条目：目标按码位依次递增。Chromium 会把码位相邻的部首（如 长 2ED3、门 2ED4）
            # 合并写成 <lo> <hi> <起始码位>，无法原位改写，只能展开成逐条 bfchar。
            width = len(lo) - 2
            touched = True
            for k in range(b - a + 1):
                dd = "<%04X>" % (d + k)
                mapped = _remapped_dst(dd)
                if mapped:
                    changed += 1
                extra.append(("<%0*X>" % (width, a + k), mapped or dd))
        if not touched:
            return m.group(0)
        return "%s%d beginbfrange\n%s\nendbfrange" % (m.group(1), len(out), "\n".join(out)) if out else ""

    text = re.sub(r"(\d*)[ \t]*beginbfchar(.*?)endbfchar", do_bfchar, text, flags=re.S)
    text = re.sub(r"(\d*)[ \t]*beginbfrange(.*?)endbfrange", do_bfrange, text, flags=re.S)
    for k in range(0, len(extra), 100):        # 规范建议每个 bfchar 块不超过 100 条
        chunk = extra[k:k + 100]
        text = text.replace("endcmap", "%d beginbfchar\n%s\nendbfchar\nendcmap" % (len(chunk), "\n".join("%s %s" % p for p in chunk)), 1)
    return text, changed


def fix_pdf_unicode(path):
    """把 PDF 文本层里的部首编码改回对应的汉字，使这些字可以被搜索、复制出来也是正确的字符"""
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(path)
    before_pages = len(reader.pages)
    changed = streams = skipped = 0
    seen = set()
    for page in reader.pages:
        try:
            fonts = page["/Resources"].get("/Font", {})
        except (KeyError, AttributeError):
            continue
        for ref in fonts.values():
            try:
                font = ref.get_object()
                tu = font.get("/ToUnicode")
                if tu is None:
                    continue
                stream = tu.get_object()
                key = stream.indirect_reference.idnum if stream.indirect_reference is not None else id(stream)
                if key in seen:
                    continue
                seen.add(key)
                new, c = _fix_cmap(stream.get_data().decode("latin-1"))
                if c:
                    stream.set_data(new.encode("latin-1"))
                changed += c
                streams += 1
            except Exception as e:      # 单个字体对照表有问题不应让整次导出失败
                skipped += 1
                print(f"⚠️ 处理某个字体的字符对照表时出错（已跳过）: {e}", flush=True)
    if not changed:
        return 0

    tmp = path + ".tmp"
    writer = PdfWriter(clone_from=reader)
    with open(tmp, "wb") as f:
        writer.write(f)

    check = PdfReader(tmp)
    if len(check.pages) != before_pages:
        raise RuntimeError("修正文本层后页数发生变化，已放弃，原 PDF 未改动")
    os.replace(tmp, path)
    note = f"，{skipped} 份出错跳过" if skipped else ""
    print(f"🔤 PDF 文本层修正: 改回 {changed} 条汉字对照（{streams} 份字符表）{note}", flush=True)
    return changed


def export(book_id_or_url):
    """走上游流程导出三种格式，然后修正 PDF 文本层"""
    book_id = upstream.extract_book_id(book_id_or_url)
    _line_width[0] = measure_line_width(os.path.join(upstream.BASE, "output", book_id + "_v2", "raw"))
    ok = asyncio.run(upstream.main(book_id_or_url))
    if not ok:
        return False
    meta_path = os.path.join(upstream.BASE, "output", book_id + "_v2", "meta.json")
    try:
        with open(meta_path, encoding="utf-8") as f:
            title = json.load(f).get("title") or book_id
    except (OSError, ValueError):
        title = book_id
    safe = re.sub(r'[<>:"/\\|?*]', "_", title) or book_id
    pdf_path = os.path.join(upstream.BASE, "output", f"{safe}（双字体精排）.pdf")
    if os.path.isfile(pdf_path):
        fix_pdf_unicode(pdf_path)
    return True


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--fix-unicode":
        n = fix_pdf_unicode(sys.argv[2])
        print("没有需要修正的条目" if not n else f"✅ 已修正 {n} 条")
        sys.exit(0)
    if len(sys.argv) < 2:
        print("用法: python export_book_ego.py <微信读书链接或ID> | python export_book_ego.py --fix-unicode <pdf路径>")
        sys.exit(1)
    sys.exit(0 if export(sys.argv[1]) else 1)
