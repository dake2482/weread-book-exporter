#!/usr/bin/env python3
"""crawl_weread_ego.py — crawl_weread.py 的 ego lite 浏览器版驱动

复用 crawl_weread.py 的全部章节重组 / 目录匹配 / 落盘逻辑，
仅将 Playwright 驱动层替换为 ego-browser CLI（ego lite 浏览器）：

  - 登录态直接复用 ego lite 的用户配置（无需扫码，凭证在浏览器侧）
  - Canvas 挂钩通过 page.cdp("Page.addScriptToEvaluateOnNewDocument") 注入，
    并在每次取数前做幂等重挂（页面若发生整页刷新可自愈）
  - 每次翻页 = 一次 `ego-browser nodejs` 子进程调用：点击页面中部 → ArrowRight
    → 等绘制稳定 → drain 字符 → 收集插图，结果以 RESULT: JSON 行返回 Python
  - 翻页节奏（随机延时/长停顿）、断点续传、逐页落盘与原版完全一致

文本重建相对上游做了三处修正（上游的过滤器是按纯中文书写的，会破坏英文）：
  1. 不再把「长度≥2 的纯英文块」当测量串丢弃——画布会把字距成对的字母（it/ti/li）合并绘制
  2. 按字符坐标余量还原同一行内英文单词间的空格——画布逐字绘制且不绘制空格
  3. 拼行成段时在英文单词间折行的位置补回空格——换行处原本就是一个空格
对应实现在文件前部的 EGO_HOOK / split_pages_v2 / page_lines_v2 / render_md_v2。

用法: python crawl_weread_ego.py <微信读书链接或ID> [--force]
"""
import collections
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.request

from crawl_weread import (
    BASE, IMGS_JS, PAGE_DELAY_RANGE, LONG_PAUSE_EVERY, LONG_PAUSE_RANGE, SENT_END_RE,
    next_long_pause_at, get_crawl_state, save_crawl_state,
    extract_book_id, download_all_images, size_of, cls_of,
    match_catalog_title, norm,
)

EGO_BIN = os.environ.get("EGO_BROWSER_BIN", os.path.expanduser("~/.local/bin/ego-browser"))
# 输出根目录。默认是仓库下的 output/；冒烟测试时用环境变量 WEREAD_OUTPUT_DIR 指到临时目录，免得碰正式数据。
OUTPUT_DIR = os.environ.get("WEREAD_OUTPUT_DIR", os.path.join(BASE, "output"))

# Canvas 挂钩（自包含，不派生自上游 HOOK）。相比上游多记录每个字符块的实测宽度 w：
# 画布逐字绘制且不绘制英文单词间的空格，空格只体现为字符坐标间距，还原它必须知道字符宽度。
# 幂等：重复 evaluate 不会二次包裹 fillText（否则字符会重复入列），也不会清空已捕获的缓冲。
EGO_HOOK = """
(function() {
    var P = CanvasRenderingContext2D.prototype;
    if (P.__wr_v2) return;
    window.__wr_chars = [];
    window.__wr_seq = 0;
    var origClear = P.clearRect;
    var origFill = P.fillText;
    P.clearRect = function(x, y, w, h) {
        if (w > 100 && h > 100) window.__wr_seq++;
        return origClear.apply(this, arguments);
    };
    P.fillText = function(text, x, y) {
        if (text && text.trim()) {
            var st = (this.canvas && this.canvas.getAttribute('style')) || '';
            var wd = 0;
            try { wd = this.measureText(text).width; } catch (e) {}
            window.__wr_chars.push({
                t: text,
                x: Math.round(x * 10) / 10,
                y: Math.round(y * 10) / 10,
                w: Math.round(wd * 100) / 100,
                f: String(this.font),
                side: st.includes('right:') ? 1 : 0,
                seq: window.__wr_seq
            });
        }
        return origFill.apply(this, arguments);
    };
    P.__wr_v2 = true;
    window.__wr_drain = function() {
        var out = window.__wr_chars;
        window.__wr_chars = [];
        return out;
    };
    window.__wr_count = function() { return window.__wr_chars.length; };
})();
"""

# 英文单词边界：实测相邻 ASCII 字符的坐标余量，紧排时 ≤0.03 倍字号（同一单词内、单词与紧邻的
# 标点），有空格时为 0.2~0.55 倍字号（18px 字号 5.6~8px，两端对齐会再拉宽）；12 个样本页共 1563
# 对相邻字符里，0.08~0.2 之间一对都没有。取 0.15 倍字号作为分界，两侧都有充足余量。
_WORD_GAP_RATIO = 0.15
# 全角空格（中文与其它字符之间）：实测为 1.0 倍字号；中文之间被两端对齐拉开的最大约 0.41 倍字号，
# 中英文紧挨着时 ≤0.06 倍字号，0.6~1.0 之间没有样本。取 0.6 倍字号作为分界。
_FULL_GAP_RATIO = 0.6
_ASCII_CHAR = re.compile(r"[\x21-\x7e]")
# 不可见格式字符：零宽空格/连字符类、BOM、软连字符
_INVISIBLE = re.compile(r"[\u200b-\u200f\u2060-\u2064\ufeff\u00ad]")
_ASCII_ONLY = re.compile(r"^[\x20-\x7e]+$")

# 英文文本还原的证据计数（抓取时累计，随逐页数据落盘，供 verify_book.py 核对）。
# 英文损伤有三种形态，都能在抓取时留下确定的痕迹，比事后从结果文本反推可靠：
#   latin_pairs    画布上成对绘制的字母块（it/ti/li…）——上游过滤器会把它们当探测字符丢掉，造成 Reddit→Redd
#   word_gaps      同一行内按坐标还原出的单词间空格——上游不还原，造成 Google AI Mode→GoogleAIMode
#   wrap_gaps      英文句子在单词间折行处补回的空格——上游按中文习惯直接拼接
# 一本书只要含较多英文，这三项就都应该 > 0；用上游旧逻辑抓的书这三项全都是 0。
ENGLISH_EVIDENCE = collections.Counter()


# 相邻两行是「同一段落的续行」还是「另起一行/段落」，看行距（到下一行的基线距离 ÷ 字号）。
# 实测（推荐语 + 两章正文，共约 500 处相邻行）：正文续行 1.8~2.0 倍，段落间隔 2.7~3.0 倍；
# 引文续行 1.25~1.41 倍，独立条目（推荐人的名字与头衔各占一行）2.05~2.50 倍。
# 引文的 1.41 与 2.05 之间一处样本都没有，阈值取中间的 1.8。
# （曾把阈值写成 2.05 并用「大于」判断，行距恰好 2.05 的 6 行名字被当成了续行。）
_LINE_BREAK_LEAD = 1.8


def _is_word_gap(a, b):
    """同行相邻的两个字符块之间是否隔着空格

    两类空格，间隙大小差得很远：
    - 英文空格：两侧都是 ASCII 字符，间隙 0.2~0.55 倍字号；
    - 全角空格：至少一侧是中文等非 ASCII 字符，间隙约 1.0 倍字号（「李一诺　公众号」）。
    中文之间因两端对齐被拉开的间隙最大约 0.41 倍字号，不是空格；中英文紧挨着时 ≤0.06 倍字号。
    """
    if not a.get("w"):
        return False
    gap = b["x"] - (a["x"] + a["w"])
    ratio = gap / size_of(a["f"])
    a_ascii, b_ascii = bool(_ASCII_CHAR.fullmatch(a["t"][-1])), bool(_ASCII_CHAR.fullmatch(b["t"][0]))
    if a_ascii and b_ascii:
        return ratio > _WORD_GAP_RATIO
    return ratio > _FULL_GAP_RATIO


# 行尾英文单词与下一行行首英文单词之间通常是英文句子在单词间折行，换行处本身就是一个空格。
# 例外是无法断行的长串（正则、URL）被从中间硬断，例如 "…|bar" ▏"d\\.google…"：断点紧邻代码符号。
_WRAP_CODE_CHARS = set("\\/:;=+*?#~^$_<>")
_ASCII_WORD_TAIL = re.compile(r"([A-Za-z0-9]+)$")
_ASCII_WORD_HEAD = re.compile(r"^([A-Za-z0-9]+)")


def _is_wrap_gap(left, right):
    """上一行末尾与下一行开头之间是否隔着英文空格"""
    lw = _ASCII_WORD_TAIL.search(left)
    rw = _ASCII_WORD_HEAD.search(right)
    if not lw or not rw:
        return False
    before = left[lw.start() - 1] if lw.start() > 0 else ""
    after = right[rw.end():rw.end() + 1]
    return before not in _WRAP_CODE_CHARS and after not in _WRAP_CODE_CHARS


def split_pages_v2(chars):
    """上游 split_pages 的修正版：按 (seq, side) 以及 y 坐标回跳切分为独立单页。

    区别在字符块过滤。上游把「长度≥2 的纯英文块」一律当作渲染器的测量串丢弃，但画布会把
    字距成对的字母（it/ti/li…）合并绘制，这些全是真实文字，误删后英文单词缺字母
    （Reddit→Redd、Perplexity→Perplexy）。这里只丢弃真正的探测串：
    "abcdefg…" 开头的，以及同页同栏同基线上没有任何邻居的孤立英文块。
    """
    real = []
    for c in chars:
        t = _INVISIBLE.sub("", c["t"])
        if not t.strip() or t.startswith("abcdefg"):
            continue
        c = dict(c)
        c["t"] = t
        real.append(c)

    rowmates = collections.Counter((c["seq"], c["side"], round(c["y"] / 4)) for c in real)
    kept = []
    for c in real:
        if (len(c["t"]) > 1 and _ASCII_ONLY.fullmatch(c["t"])
                and rowmates[(c["seq"], c["side"], round(c["y"] / 4))] == 1):
            continue
        # 有同行邻居的成对字母块是真实文字（上游过滤器会把它丢掉），记一笔作为英文还原生效的证据
        if len(c["t"]) > 1 and _ASCII_ONLY.fullmatch(c["t"]) and not c["t"].startswith("abcdefg"):
            ENGLISH_EVIDENCE["latin_pairs"] += 1
        kept.append(c)
    real = kept

    if not real:
        return []

    pages = []
    cur = []
    cur_key = None
    last_y = -1.0

    for c in real:
        key = (c["seq"], c["side"])
        if cur_key is None:
            cur_key = key
            cur = [c]
            last_y = c["y"]
            continue
        if key != cur_key or (len(c["t"]) == 1 and last_y > 250 and c["y"] < last_y - 80):
            if cur:
                pages.append((cur_key[1], cur))
            cur = [c]
            cur_key = key
            last_y = c["y"]
        else:
            cur.append(c)
            if len(c["t"]) == 1:
                last_y = c["y"]
    if cur:
        pages.append((cur_key[1], cur))
    return pages


def page_lines_v2(chars):
    """上游 page_lines 的修正版：组装行文本时按字符坐标余量还原空格。

    每行带一个 lead 字段：到同栏下一行的行距（字号倍数）；该栏最后一行没有下一行，lead 为 None。
    """
    rows = {}
    for c in chars:
        rows.setdefault(round(c["y"] / 3) * 3, []).append(c)
    raw_lines = []
    for yk in sorted(rows):
        row = sorted(rows[yk], key=lambda c: c["x"])
        parts = []
        for i, c in enumerate(row):
            if i and _is_word_gap(row[i - 1], c):
                parts.append(" ")
                ENGLISH_EVIDENCE["word_gaps"] += 1
            parts.append(c["t"])
        text = "".join(parts).strip()
        if not text:
            continue
        f = collections.Counter(c["f"] for c in row).most_common(1)[0][0]
        raw_lines.append({"y": yk, "text": text, "cls": cls_of(f), "size": round(size_of(f), 1),
                          "side": row[0]["side"], "seq": row[0]["seq"]})
    # 行距：同一栏（seq、side 相同）内相邻两行
    for a, b in zip(raw_lines, raw_lines[1:]):
        if (a["seq"], a["side"]) == (b["seq"], b["side"]) and a["size"]:
            a["lead"] = round((b["y"] - a["y"]) / a["size"], 2)
    for ln in raw_lines:
        ln.setdefault("lead", None)

    out = []
    for ln in raw_lines:
        if (out and out[-1]["cls"] == "title" and ln["cls"] == "title"
                and out[-1]["size"] == ln["size"] and ln["y"] - out[-1]["y"] < 55):
            out[-1]["text"] += (" " if _is_wrap_gap(out[-1]["text"], ln["text"]) else "") + ln["text"]
            out[-1]["y"] = ln["y"]
            out[-1]["lead"] = ln["lead"]
        else:
            out.append(ln)
    return out


def render_md_v2(title, blocks, ch_idx):
    """上游 render_md 的修正版：把一章的块列表渲染成 Markdown。

    相对上游：
    - 拼行成段时，在英文单词间折行的位置补回空格。上游按中文习惯直接拼接相邻两行，
      英文句子在单词间折行时不补会得到 "Google AIOverviews"、"OrganicResearch" 这类粘连词。
    - 支持 "subhead" 块：章内小标题输出为 "## 标题"。上游遇到它不认识的块类别会直接丢弃。
    其余（正文按句末标点合段、引文块、加粗块、插图编号）与上游一致。
    """
    blocks = [dict(b) for b in blocks]
    for a, b in zip(blocks, blocks[1:]):
        if (a["type"] == b["type"] == "line" and a["cls"] == b["cls"]
                and a["cls"] in ("js", "yw") and _is_wrap_gap(a["text"], b["text"])
                and not (a.get("lead") is not None and a["lead"] > _LINE_BREAK_LEAD)):   # 另起一行的不是折行
            a["text"] += " "
            ENGLISH_EVIDENCE["wrap_gaps"] += 1

    out = ["# %s\n" % title]
    imgs = []
    img_n = 0
    buf, buf_cls = [], None   # 同类别的连续行

    def flush():
        nonlocal buf, buf_cls
        if buf and buf_cls == "js":
            merged = []
            for blk in buf:
                line = blk["text"]
                if merged and not SENT_END_RE.search(merged[-1]):
                    merged[-1] += line
                else:
                    merged.append(line)
            for m in merged:
                if m.strip():
                    out.extend([m.strip(), ""])
        elif buf and buf_cls == "yw":
            # 引文块里相邻的行：行距紧的是同一段落的续行，直接接上；行距大的是另起一行的条目
            # （推荐人的名字与头衔各占一行），用 <br> 分开，不能粘成一行。
            # 没有 lead 信息（旧版抓取数据）时维持原行为，直接拼接。
            parts = [buf[0]["text"]]
            for prev, cur in zip(buf, buf[1:]):
                lead = prev.get("lead")
                brk = lead is not None and lead > _LINE_BREAK_LEAD
                parts.append(("<br>" if brk else "") + cur["text"])
            out.extend(['<p class="yw">%s</p>' % "".join(parts).strip(), ""])
        elif buf and buf_cls == "fang":
            for blk in buf:
                if blk["text"].strip():
                    out.extend(['<p class="fang">%s</p>' % blk["text"].strip(), ""])
        buf, buf_cls = [], None

    for b in blocks:
        if b["type"] == "img":
            flush()
            img_n += 1
            m = re.search(r"\.(jpg|jpeg|png|gif|webp)", b["src"].lower())
            name = "ch%04d_img%02d.%s" % (ch_idx, img_n, m.group(1).replace("jpeg", "jpg") if m else "jpg")
            out.append("![图](images/%s)\n" % name)
            imgs.append({"src": b["src"], "name": name})
        elif b["cls"] == "subhead":
            flush()
            if b["text"].strip():
                out.extend(["## %s" % b["text"].strip(), ""])
        else:
            if b["cls"] != buf_cls:
                flush()
                buf_cls = b["cls"]
            buf.append(b)
    flush()
    return "\n".join(out).rstrip() + "\n", imgs


def text_len_of(body):
    """章节正文的字数（不计标题行、Markdown 标题标记和 HTML 标签）"""
    plain = re.sub(r"<[^>]+>", "", body)
    plain = re.sub(r"(?m)^#{1,6}\s*", "", plain)
    return len(plain.split("\n", 1)[1]) if "\n" in plain else 0


# 标题的编号样式。大字号行算不算新章节，取决于它的编号样式有没有出现在官方目录里：
# 按「第N章 / 第N节」编排目录的书，正文里「一、二、三」的大字号行只是章内小标题。
_NUM_STYLES = [
    ("第N章", re.compile(r"^第\s*[0-9０-９零一二三四五六七八九十百千两]+\s*[章回]")),
    ("第N节", re.compile(r"^第\s*[0-9０-９零一二三四五六七八九十百千两]+\s*[节讲部篇卷]")),
    ("Part", re.compile(r"^(?:Chapter|CHAPTER|Part|PART)\s+[0-9IVX]+")),
    ("（一）", re.compile(r"^[（(][一二三四五六七八九十0-9]+[）)]")),
    ("一、", re.compile(r"^[一二三四五六七八九十]+\s*[、.．]")),
]


def _number_style(text):
    """标题的编号样式；没有编号返回 None。数字编号按层级区分（"1.1" 与 "1.1.1" 是不同层级）。"""
    m = re.match(r"^(\d+(?:\.\d+)+)", text)
    if m:
        return "数字%d级" % (m.group(1).count(".") + 1)
    if re.match(r"^\d{1,3}[、.．](?!\d)", text):
        return "数字1级"
    for name, rx in _NUM_STYLES:
        if rx.match(text):
            return name
    return None


def catalog_number_styles(catalog):
    return {s for s in (_number_style(c) for c in catalog) if s}


def merged_heading(cur_title, text, catalog):
    """章标题在书页上分两行显示时（「推荐序」+「构建有成效的职场人生」、「第一章」+「如何打造人脉力」），
    返回合并后的完整标题；不是这种情形返回 None。

    依据只看官方目录：当前章标题与这一行拼起来，恰好等于（或包含）某个目录条目，才合并。
    书页上紧挨着的两个独立标题（「如何把熟人变成朋友」+「系统化地进行人脉管理」是两节）拼起来
    不对应任何目录条目，不会被误合并。
    """
    if not cur_title or norm(text) == norm(cur_title):
        return None
    joined = norm(cur_title) + norm(text)
    for c in catalog:
        nc = norm(c)
        if nc and nc == joined:
            return c
    return None


def classify_line(text, cls, cur_title, catalog, catalog_styles, seen_titles, prev_heading=None):
    """判断一行文本对章节切分的意义，返回 (动作, 数据)：

      "chapter" → (新章节标题, 与标题画在同一行、粘在标题后面的正文)
      "subhead" → 章内小标题文本
      "skip"    → 标题行的不可见重绘，丢弃
      "line"    → 普通正文行（重复出现的当前章标题也走这里，渲染时会被丢弃）

    上游的兜底规则是「大字号且与当前章标题不同 → 新章节」，会把章内小标题全部切成章节。
    这里限定：带编号的大字号行，只有编号样式出现在官方目录里才算新章节；其余保留为章内小标题。

    prev_heading 是紧挨在上一行、其后还没有任何正文的标题文字（norm 之后）。画布会把章内
    小标题先按标题样式画一遍，紧接着再按正文字号把同样的文字画一遍——页面上只能看到第一遍
    （已对照浏览器截图确认），第二遍必须丢弃，否则每个小标题下面都会多出一行重复文字。
    """
    if prev_heading and norm(text) == prev_heading:
        return "skip", None
    matched_title, remainder = match_catalog_title(text, catalog, seen_titles)
    if matched_title and norm(matched_title) != norm(cur_title):
        return "chapter", (matched_title, remainder)
    if cls == "title" and norm(text) != norm(cur_title):
        if norm(text) in norm(cur_title):
            return "line", None   # 当前章标题的一部分（折行的后半行、重复的标题），不是新内容
        style = _number_style(text)
        if not catalog or style is None or style in catalog_styles:
            return "chapter", (text, "")
        return "subhead", text
    return "line", None


# ---------------------------------------------------------------- ego 桥接层

class LoginRequired(RuntimeError):
    """ego lite 里的微信读书未登录：登录是用户本人的身份操作，只能交还控制权后等待"""


def ego_run(js, timeout=120, retries=2):
    """执行一段 ego-browser nodejs 脚本，返回其打印的 RESULT: JSON 行。
    多本书并发时 CLI 偶发争用/瞬断，自动重试。"""
    last_err = None
    for attempt in range(retries + 1):
        if attempt:
            time.sleep(3 + 2 * attempt)
        try:
            proc = subprocess.run(
                [EGO_BIN, "nodejs", "-e", js],
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            last_err = RuntimeError("ego-browser 调用超时 (%ds)" % timeout)
            continue
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        m = None
        for line in out.splitlines():
            if line.startswith("RESULT:"):
                m = line[len("RESULT:"):]
        if m is None:
            # ego 的硬停止（任务空间归用户控制等）：明确要求不重试、不自行接管，原样上抛
            if "browser commands are paused" in out or "hard stop" in out:
                raise RuntimeError(
                    "ego 浏览器命令已暂停：任务空间当前由用户控制。"
                    "需用户明确同意后，用 takeOverTaskSpace 接管再续跑。\n" + out[-600:]
                )
            last_err = RuntimeError("ego-browser 未返回结果: " + out[-800:])
            continue
        data = json.loads(m)
        if isinstance(data, dict) and data.get("fatal"):
            msg = str(data["fatal"])
            if "EGO_TASK_SPACE_NAME_IN_USE" in msg:
                raise LoginRequired("任务空间当前由用户控制（上次因未登录而交出），需先 takeOverTaskSpace 接管再续跑")
            raise RuntimeError("ego-browser 执行失败: %s" % msg)
        return data
    raise last_err


def js_preamble(space_arg):
    """连接（或创建）任务空间，并取回页面 p1"""
    return """
const task = await taskSpace(%s);
// task.page(label) 对不存在的标签也返回真值句柄，所以先用 pages() 确认标签真实存在
// （从用户手里接管回的空间可能已没有 p1 标签）
let managed = await task.pages();
const lbl = (managed.find((p) => p.label === "p1") || managed[0] || {}).label;
let page = lbl ? task.page(lbl) : null;
if (!page) {
  const tabs = await task.tabs();
  page = tabs.length ? await task.adopt(tabs[0].page) : await task.newPage();
}
""" % (json.dumps(space_arg) if isinstance(space_arg, str) else space_arg)


JS_WAIT_DRAIN = """
const waitStable = async (ms) => {
  let last = 0, ticks = 0;
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    let n = -1;
    try { n = await page.evaluate(() => (typeof window.__wr_count === "function" ? window.__wr_count() : -1)); } catch (e) { n = -1; }
    if (n === -1) return { lost: true, n: 0 };
    if (n > 0) {
      if (n === last) { if (++ticks >= 2) break; }
      else { last = n; ticks = 0; }
    }
    await new Promise((r) => setTimeout(r, 180));
  }
  return { lost: false, n: last };
};
const drain = async () => {
  let st = await waitStable(6000);
  if (st.lost) {  // 页面被整页刷新，挂钩丢失 → 幂等重挂后重试
    try { await page.evaluate(HOOK); } catch (e) {}
    await new Promise((r) => setTimeout(r, 1500));
    st = await waitStable(4000);
  }
  let chars = [];
  try { chars = await page.evaluate(() => (typeof window.__wr_drain === "function" ? window.__wr_drain() : [])); } catch (e) {}
  let imgs = [];
  try { imgs = await page.evaluate("(" + IMGS + ")()"); } catch (e) {}
  let vw = 1200;
  try { vw = await page.evaluate(() => window.innerWidth); } catch (e) {}
  return { chars, imgs, vw };
};
"""


def ego_setup(book_id, space_arg, timeout=360):
    """打开书籍页 → 校验登录 → 切双栏 → 取元数据与目录"""
    url = "https://weread.qq.com/web/reader/%s" % book_id
    js = js_preamble(space_arg) + """
const HOOK = %s;
const IMGS = %s;
const main = async () => {
  try { await page.cdp("Page.addScriptToEvaluateOnNewDocument", { source: HOOK }); } catch (e) {}
  await page.goto(%s, { timeout: 60000 });
  await new Promise((r) => setTimeout(r, 3000));
  try {
    const t = await page.evaluate(() => typeof window.__wr_drain);
    if (t !== "function") await page.evaluate(HOOK);
  } catch (e) { try { await page.evaluate(HOOK); } catch (e2) {} }

  // 登录判定：只看顶栏是否出现「登录」链接（已登录时该位置是头像）。
  // 不读 cookie：ego lite 禁止读取 cookie；阅读器 DOM 未登录时同样存在，不能当作登录依据。
  const isLoggedOut = () => page.evaluate(() => Array.from(document.querySelectorAll("a.readerTopBar_link")).some((a) => (a.textContent || "").trim() === "登录"));
  if (await isLoggedOut()) {
    await task.handOff();   // 登录由用户本人在 ego lite 中完成，不代点、不等待
    return { needLogin: true, spaceId: task.spaceId };
  }

  // 唤出右侧自动隐藏的工具栏；若处于上下滚动模式则点击切换为水平双栏
  const dims0 = await page.evaluate(() => ({ w: window.innerWidth, h: window.innerHeight }));
  await page.mouse.move(dims0.w - 40, Math.round(dims0.h / 2), { label: "唤出工具栏" });
  await new Promise((r) => setTimeout(r, 600));
  let switched = false;
  const swBtn = await page.evaluate(() => {
    const b = document.querySelector("button.readerControls_item.isNormalReader");
    if (!b) return null;
    const r = b.getBoundingClientRect();
    return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2), w: r.width };
  });
  if (swBtn && swBtn.w > 0) {
    await page.mouse.click(swBtn.x, swBtn.y, { label: "切换双栏翻页" });
    switched = true;
    await new Promise((r) => setTimeout(r, 3000));
  }

  const meta = await page.evaluate(() => { const info = (window.__INITIAL_STATE__ && window.__INITIAL_STATE__.reader && window.__INITIAL_STATE__.reader.bookInfo) || {}; return { title: info.title || document.title.replace(' - 微信读书', '').trim(), author: info.author || '', cover: info.cover || '', intro: info.intro || '', publisher: info.publisher || '' }; });

  const catalogRaw = await page.evaluate(() => Array.from(document.querySelectorAll('.readerCatalog_list_item')).map((e) => e.innerText));
  const dims = await page.evaluate(() => ({ w: window.innerWidth, h: window.innerHeight }));
  return { spaceId: task.spaceId, switched, meta, catalogRaw, vw: dims.w, vh: dims.h };
};
try { console.log("RESULT:" + JSON.stringify(await main())); }
catch (e) { console.log("RESULT:" + JSON.stringify({ fatal: String((e && e.message) || e) })); }
""" % (json.dumps(EGO_HOOK), json.dumps(IMGS_JS), json.dumps(url))
    setup = ego_run(js, timeout=timeout)
    if setup.get("needLogin"):
        raise LoginRequired("微信读书未登录，任务空间已交还用户")
    return setup


def ego_navigate(space_id, nav_idx, timeout=90):
    """通过目录面板跳转到指定章节，然后清屏并取回首屏数据"""
    js = js_preamble(space_id) + """
const HOOK = %s;
const IMGS = %s;
""" % (json.dumps(EGO_HOOK), json.dumps(IMGS_JS)) + JS_WAIT_DRAIN + """
const main = async () => {
  // 丢弃跳转前累积的历史渲染（阅读器可能恢复到上次阅读位置）
  try { await page.evaluate(() => { if (typeof window.__wr_drain === "function") window.__wr_drain(); }); } catch (e) {}

  const dims = await page.evaluate(() => ({ w: window.innerWidth, h: window.innerHeight }));
  const itemsVisible = () => page.evaluate(() => { const el = document.querySelector(".readerCatalog_list_item"); return !!(el && el.getBoundingClientRect().width > 0); });

  // 打开目录面板：唤出工具栏 → 坐标点击目录按钮
  if (!(await itemsVisible())) {
    await page.mouse.move(dims.w - 40, Math.round(dims.h / 2), { label: "唤出工具栏" });
    await new Promise((r) => setTimeout(r, 600));
    const btn = await page.evaluate(() => { const b = document.querySelector("button.readerControls_item.catalog"); if (!b) return null; const r = b.getBoundingClientRect(); return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2), w: r.width }; });
    if (!btn || btn.w === 0) throw new Error("catalog button not visible");
    await page.mouse.click(btn.x, btn.y, { label: "打开目录" });
    await new Promise((r) => setTimeout(r, 1500));
  }
  if (!(await itemsVisible())) throw new Error("catalog panel did not open");

  // 坐标点击目标章节条目（合成 el.click() 不触发微信读书绑在子元素上的处理器）
  const item = await page.evaluate((i) => { const el = document.querySelectorAll(".readerCatalog_list_item")[i]; if (!el) return null; el.scrollIntoView({ block: "center" }); const r = el.getBoundingClientRect(); return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2), w: r.width }; }, %d);
  if (!item || item.w === 0) throw new Error("catalog item not clickable");
  await page.mouse.click(item.x, item.y, { label: "跳转章节" });
  await new Promise((r) => setTimeout(r, 2500));
  try { await page.keyboard.press("Escape"); } catch (e) {}
  await new Promise((r) => setTimeout(r, 800));
  try { await page.evaluate(HOOK); } catch (e) {}   // 幂等重挂护栏
  const data = await drain();
  return data;
};
try { console.log("RESULT:" + JSON.stringify(await main())); }
catch (e) { console.log("RESULT:" + JSON.stringify({ fatal: String((e && e.message) || e) })); }
""" % (nav_idx,)
    return ego_run(js, timeout=timeout)


def ego_turn_page(space_id, vw, vh, timeout=90):
    """翻到下一页并取回本页字符与插图数据"""
    js = js_preamble(space_id) + """
const HOOK = %s;
const IMGS = %s;
""" % (json.dumps(EGO_HOOK), json.dumps(IMGS_JS)) + JS_WAIT_DRAIN + """
const main = async () => {
  // 优先坐标点击页脚"下一页"按钮（weread 的键盘处理器不认合成键盘事件）
  let btn = await page.evaluate(() => {
    const b = document.querySelector(".renderTarget_pager_button_right");
    if (!b) return null;
    const r = b.getBoundingClientRect();
    return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2), w: r.width };
  });
  if (btn && btn.w > 0) {
    await page.mouse.click(btn.x, btn.y, { label: "下一页" });
  } else {
    await page.mouse.click(%d, %d, { label: "聚焦阅读区" });
    await page.keyboard.press("ArrowRight");
  }
  return await drain();
};
try { console.log("RESULT:" + JSON.stringify(await main())); }
catch (e) { console.log("RESULT:" + JSON.stringify({ fatal: String((e && e.message) || e) })); }
""" % (int(vw / 2), int(vh / 2))
    return ego_run(js, timeout=timeout)


def ego_finish(space_id, timeout=60):
    js = js_preamble(space_id) + """
const main = async () => { await task.finish({ keep: [] }); return { done: true }; };
try { console.log("RESULT:" + JSON.stringify(await main())); }
catch (e) { console.log("RESULT:" + JSON.stringify({ fatal: String((e && e.message) || e) })); }
"""
    try:
        ego_run(js, timeout=timeout)
    except Exception as e:
        print(f"⚠️ 关闭 ego 任务空间失败(可忽略): {e}")


# ---------------------------------------------------------------- 主流程

def main(book_id_or_url, force=False, max_pages=None):
    """max_pages：只抓前 N 页就停（冒烟测试用），此时不把书标记为已完成"""
    book_id = extract_book_id(book_id_or_url)
    if not book_id:
        print("❌ 错误: 未能解析出有效的微信读书书籍 ID 或链接")
        return False

    book_dir = os.path.join(OUTPUT_DIR, book_id + "_v2")
    md_dir = os.path.join(book_dir, "chapters")
    raw_dir = os.path.join(book_dir, "raw")
    img_dir = os.path.join(book_dir, "images")
    os.makedirs(md_dir, exist_ok=True)
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(img_dir, exist_ok=True)

    state = get_crawl_state(book_dir)
    existing_mds = sorted(f for f in os.listdir(md_dir) if f.endswith(".md"))
    raw_pages = sorted(f for f in os.listdir(raw_dir) if f.startswith("page_") and f.endswith(".json"))

    if state.get("completed") and existing_mds and not force:
        print(f"📖 检测到书籍《{book_id}》此前已完整抓取（共 {len(existing_mds)} 章），跳过重复抓取。")
        download_all_images(raw_dir, img_dir)
        return True

    print(f"📖 目标书籍 ID: {book_id}")

    # 复用已有的 ego 任务空间（支持进程级断点续传），失效则自动新建
    space_arg = state.get("ego_space_id") or ("weread export " + book_id)
    print(f"🌐 正在通过 ego lite 浏览器打开书籍页面 ...", flush=True)
    try:
        setup = ego_setup(book_id, space_arg)
    except LoginRequired as e:
        print("\n" + "=" * 55)
        print("👉 微信读书未登录，无法抓取。")
        print(f"   （{e}）")
        print("   请在 ego lite 中登录微信读书（页面右上角「登录」），登录后再运行即可续跑。")
        print("=" * 55 + "\n", flush=True)
        return False
    except RuntimeError as e:
        # 空间归用户控制是硬停止：不新建空间绕过，直接停下等用户发话
        if "浏览器命令已暂停" in str(e):
            print("\n" + "=" * 55)
            print("⏸ 任务空间当前由你控制，按约定不自动接管。")
            print("   登录完成后回复「继续」，我会接管该空间并续跑。")
            print("=" * 55 + "\n", flush=True)
            return False
        if state.get("ego_space_id"):
            print(f"⚠️ 历史任务空间不可用（{e}），自动新建...", flush=True)
            setup = ego_setup(book_id, "weread export " + book_id)
        else:
            raise
    space_id = setup["spaceId"]
    vw, vh = setup.get("vw") or 1200, setup.get("vh") or 900

    book_meta = setup["meta"]
    book_meta["book_id"] = book_id
    with open(os.path.join(book_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(book_meta, f, ensure_ascii=False, indent=2)
    print(f"📚 书名: {book_meta.get('title')}")
    if book_meta.get("author"):
        print(f"✍️ 作者: {book_meta.get('author')}")
    if setup.get("switched"):
        print("🔄 已切换至双栏翻页模式")

    cover_url = book_meta.get("cover")
    if cover_url:
        try:
            req = urllib.request.Request(cover_url, headers={"Referer": "https://weread.qq.com/", "User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=15).read()
            if len(raw) > 500:
                with open(os.path.join(book_dir, "cover.jpg"), "wb") as f:
                    f.write(raw)
                print("🖼️ 原版高清封面下载完成")
        except Exception as e:
            print(f"⚠️ 封面下载跳过: {e}")

    # 目录清洗（与原版一致）
    catalog = []
    for txt in setup.get("catalogRaw") or []:
        txt = re.sub(r"\s*当前读到.*$", "", txt.strip().replace("\n", " ")).strip()
        if txt:
            catalog.append(txt)
    n = len(catalog)
    with open(os.path.join(book_dir, "_catalog.json"), "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
    print(f"📑 目录共 {n} 项: {catalog[:3]} ... {catalog[-2:] if n > 3 else ''}", flush=True)
    if n == 0:
        print("❌ 未读取到目录，退出")
        return False
    catalog_styles = catalog_number_styles(catalog)

    # 断点续传：匹配已完成章节
    existing_chap_files = sorted(f for f in os.listdir(raw_dir) if f.startswith("chap_") and f.endswith(".json"))
    completed_titles = []
    for cf in existing_chap_files:
        try:
            with open(os.path.join(raw_dir, cf), encoding="utf-8") as f:
                cdata = json.load(f)
                if cdata.get("title"):
                    completed_titles.append(cdata["title"])
        except Exception:
            pass

    resume_cat_idx = 0
    if completed_titles and catalog:
        last_done_norm = norm(completed_titles[-1])
        for ci, cat in enumerate(catalog):
            if norm(cat) == last_done_norm or last_done_norm.startswith(norm(cat)):
                resume_cat_idx = ci + 1
                break
        if resume_cat_idx >= n:
            print(f"🎉 目录所有 {n} 个章节此前均已全部抓取完成！")
            save_crawl_state(book_dir, {
                "book_id": book_id, "completed": True,
                "saved_chapter_count": len(completed_titles),
                "total_words": state.get("total_words", 0),
            })
            ego_finish(space_id)
            download_all_images(raw_dir, img_dir)
            return True

    if resume_cat_idx > 0:
        print("\n" + "=" * 55)
        print(f"🔄 检测到未完成进度，执行【真·断点续传】：")
        print(f"   - 历史已完成: {len(completed_titles)} 卷/章")
        print(f"   - 续跑跳转点: 目录第 {resume_cat_idx + 1}/{n} 项《{catalog[resume_cat_idx]}》")
        print("=" * 55 + "\n", flush=True)
    nav_idx = min(resume_cat_idx, n - 1)

    # 跳转至起始章节并取回首屏
    first = ego_navigate(space_id, nav_idx)
    chars, imgs = first.get("chars") or [], first.get("imgs") or []
    vw = first.get("vw") or vw
    mid = vw / 2

    cur_title = catalog[nav_idx] if nav_idx < len(catalog) else "扉页"
    seen_titles = set(completed_titles + [cur_title])
    saved_idx = len(completed_titles)
    buf = []
    pending_heading = None   # 刚出现、其后还没有任何正文的标题文字（norm 后），用于识别标题的不可见重绘
    chapter_started = [False]   # 书页上是否已出现当前章的标题行（只有标题的章也要落盘）
    stale = 0
    seen_last = False
    last_after_seen = 0
    last_cat = norm(catalog[-1]) if catalog else ""
    seen_page_sigs = set()
    seen_imgs = set()

    start_step = len(raw_pages) if resume_cat_idx > 0 else 0
    total_words_accum = state.get("total_words", 0) if resume_cat_idx > 0 else 0
    t_start = time.time()
    long_pause_at = next_long_pause_at(start_step)

    print(f"\n🚀 开始遍历抓取页面 (从第 {start_step} 页开始，翻页节奏与原版一致，全书预计需 1~3 小时)...", flush=True)

    def process_page(step, chars, imgs, got_any_hint=False):
        """与原版一致的页块处理：切页 → 行重组 → 章节匹配 → 实时落盘"""
        nonlocal buf, cur_title, seen_titles, saved_idx, seen_last, pending_heading
        nonlocal seen_page_sigs, seen_imgs, total_words_accum

        def save_cur_chapter(at_step):
            """把当前章落盘。有正文就写；只有标题、没有正文的章（「第二章 如何把陌生人变成熟人」，
            正文直接从第一节开始）也要写出来，与官方目录一致——但只限书页上确实出现过章节标题之后。"""
            nonlocal saved_idx
            if not buf and not chapter_started[0]:
                return
            saved_idx += 1
            body, im_list = render_md_v2(cur_title, buf, saved_idx)
            txt_len = text_len_of(body)
            with open(os.path.join(md_dir, "%04d.md" % saved_idx), "w", encoding="utf-8") as f:
                f.write(body)
            with open(os.path.join(raw_dir, "chap_%04d.json" % saved_idx), "w", encoding="utf-8") as f:
                json.dump({"title": cur_title, "images": im_list, "text_len": txt_len}, f, ensure_ascii=False)
            note = "" if buf else "（只有标题）"
            print(f"\n  💾 [章节实时落盘] [{saved_idx:02d}] 《{cur_title}》({txt_len} 字){note}", flush=True)
            save_crawl_state(book_dir, {
                "book_id": book_id, "completed": False, "last_step": at_step,
                "saved_chapter_count": saved_idx, "last_title": cur_title,
                "seen_titles": list(seen_titles), "total_words": total_words_accum,
                "ego_space_id": space_id,
            })
            chapter_started[0] = False

        pages = split_pages_v2(chars)
        left_imgs = [im for im in imgs if im["left"] < mid]
        right_imgs = [im for im in imgs if im["left"] >= mid]

        got_any = False
        step_words = 0
        page_blocks = []

        for side, pchars in pages:
            lines = page_lines_v2(pchars)
            if not lines:
                continue
            sig = norm("".join(ln["text"] for ln in lines))
            if len(sig) > 8 and sig in seen_page_sigs:
                continue
            if len(sig) > 8:
                seen_page_sigs.add(sig)
            got_any = True

            for ln in lines:
                txt = ln["text"].strip()
                step_words += len(txt)
                action, data = classify_line(txt, ln["cls"], cur_title, catalog, catalog_styles, seen_titles, pending_heading)

                if action == "chapter":
                    # 章标题在书页上分两行显示：当前章还没有正文，且这一行接在章标题后面正好是目录条目
                    # （「第一章」+「如何打造人脉力」）→ 并入当前章标题，不开新章
                    full = merged_heading(cur_title, txt, catalog) if not buf else None
                    if full is not None:
                        cur_title = full
                        seen_titles.add(cur_title)
                        pending_heading = norm(txt)
                        page_blocks.append({"type": "line", "cls": "heading", "text": txt})
                        print(f"\n  🔗 [第 {step:03d} 页] 章标题分行，合并为: 《{cur_title}》", flush=True)
                        if last_cat and norm(cur_title) == last_cat:
                            seen_last = True
                        continue
                    new_title, remainder = data
                    pending_heading = norm(txt)
                    # 把触发切分的这一行记进逐页原始数据：以后切分规则有变，可以离线重切，不必重抓
                    page_blocks.append({"type": "line", "cls": "heading", "text": txt})
                    save_cur_chapter(step)
                    buf = []
                    cur_title = new_title
                    seen_titles.add(cur_title)
                    chapter_started[0] = True
                    print(f"\n  📑 [第 {step:03d} 页] 识别新章节: 《{cur_title}》", flush=True)
                    if last_cat and norm(cur_title) == last_cat:
                        seen_last = True
                    if remainder:
                        rem_blk = {"type": "line", "cls": "js", "text": remainder}
                        buf.append(rem_blk)
                        page_blocks.append(rem_blk)
                        pending_heading = None
                    continue

                if action == "subhead":
                    pending_heading = norm(txt)
                    # 章内小标题保留在章内；同一页重复绘制出来的同一条不重复收
                    if not (buf and buf[-1].get("cls") == "subhead" and buf[-1]["text"] == txt):
                        sub_blk = {"type": "line", "cls": "subhead", "text": txt}
                        buf.append(sub_blk)
                        page_blocks.append(sub_blk)
                    continue

                if buf and buf[-1]["type"] == "line" and buf[-1]["text"] == txt and buf[-1]["cls"] == ln["cls"]:
                    continue
                pending_heading = None
                # lead（到下一行的行距）用于区分引文块里「段内续行」和「另起一行的条目」
                line_blk = {"type": "line", "cls": ln["cls"], "text": txt, "lead": ln.get("lead")}
                buf.append(line_blk)
                page_blocks.append(line_blk)

            side_imgs = left_imgs if side == 0 else right_imgs
            for im in side_imgs:
                if im["src"] not in seen_imgs:
                    seen_imgs.add(im["src"])
                    img_blk = {"type": "img", "src": im["src"]}
                    buf.append(img_blk)
                    page_blocks.append(img_blk)
                    got_any = True

        if not pages and imgs:
            for im in imgs:
                if im["src"] not in seen_imgs:
                    seen_imgs.add(im["src"])
                    img_blk = {"type": "img", "src": im["src"]}
                    buf.append(img_blk)
                    page_blocks.append(img_blk)
                    got_any = True

        total_words_accum += step_words
        if got_any:
            with open(os.path.join(raw_dir, "page_%04d.json" % step), "w", encoding="utf-8") as pf:
                json.dump({
                    "step": step, "chapter": cur_title, "words": step_words,
                    "blocks": page_blocks,
                    "lines": [b["text"] for b in page_blocks if b.get("type") == "line"],
                }, pf, ensure_ascii=False)
        return got_any, step_words

    step = start_step
    max_steps = start_step + (max_pages or 5000)
    while step < max_steps:
        if step > start_step:
            res = ego_turn_page(space_id, vw, vh)
            chars, imgs = res.get("chars") or [], res.get("imgs") or []
            delay = random.uniform(*PAGE_DELAY_RANGE)
            time.sleep(delay)
            if step >= long_pause_at:
                pause = random.uniform(*LONG_PAUSE_RANGE)
                print(f"  ⏸ 已抓取 {step} 页，触发温和长停顿 {pause:.0f} 秒...", flush=True)
                time.sleep(pause)
                long_pause_at = next_long_pause_at(step)
        # 首屏数据来自 ego_navigate，其余来自 ego_turn_page

        got_any, step_words = process_page(step, chars, imgs)

        elapsed_sec = int(time.time() - t_start)
        elapsed_str = f"{elapsed_sec // 60}分{elapsed_sec % 60}秒"
        if got_any:
            stale = 0
            print(f"  [进度 第 {step:03d} 页] 本页 +{step_words:3d} 字 | 累计 {total_words_accum:6d} 字 | 所在: 《{cur_title[:12]}》 | 已用时 {elapsed_str}", flush=True)
            if seen_last:
                last_after_seen += 1
                if last_after_seen >= 4:
                    print("  🏁 末章内容已抓取完成", flush=True)
                    break
        else:
            stale += 1
            if seen_last and stale >= 2:
                print("  🏁 已到达末章且无新内容，抓取完成", flush=True)
                break
            if stale >= 8:
                print(f"  🏁 连续 {stale} 页无新内容，判定全书抓取结束", flush=True)
                break
        step += 1

    # 末章：有正文、或是只有标题的章（书页上出现过它的标题）才落盘
    if cur_title and (buf or chapter_started[0]):
        saved_idx += 1
        body, im_list = render_md_v2(cur_title, buf, saved_idx)
        txt_len = text_len_of(body)
        with open(os.path.join(md_dir, "%04d.md" % saved_idx), "w", encoding="utf-8") as f:
            f.write(body)
        with open(os.path.join(raw_dir, "chap_%04d.json" % saved_idx), "w", encoding="utf-8") as f:
            json.dump({"title": cur_title, "images": im_list, "text_len": txt_len}, f, ensure_ascii=False)
        print(f"\n  💾 [末章落盘] [{saved_idx:02d}] 《{cur_title}》({txt_len} 字)", flush=True)

    truncated = max_pages is not None and step >= max_steps
    save_crawl_state(book_dir, {
        "book_id": book_id, "completed": not truncated, "last_step": step,
        "saved_chapter_count": saved_idx, "last_title": cur_title,
        "seen_titles": list(seen_titles), "total_words": total_words_accum,
    })
    # 英文文本还原的证据（成对字母块 / 行内单词空格 / 折行处空格 各还原了多少处），
    # 供 verify_book.py 核对；抓取中途崩溃时保留上一次完整抓取留下的文件
    if not truncated:
        with open(os.path.join(book_dir, "_english.json"), "w", encoding="utf-8") as f:
            json.dump({k: ENGLISH_EVIDENCE.get(k, 0) for k in ("latin_pairs", "word_gaps", "wrap_gaps")}, f, ensure_ascii=False, indent=2)

    print("\n" + "=" * 50)
    if truncated:
        print(f"⏹ 已达到 --max-pages {max_pages} 的上限：抓了 {step - start_step} 页、{saved_idx} 章，未标记为完成。")
    else:
        print(f"🎉 抓取成功！全书已保存 {saved_idx} 个章节，累计 {total_words_accum} 字")
    print("=" * 50)
    ego_finish(space_id)
    download_all_images(raw_dir, img_dir)
    return True


def _parse_args(args):
    """解析命令行参数，返回 (位置参数, 是否 --force, 页数上限或 None)"""
    positional, force, max_pages, i = [], False, None, 0
    while i < len(args):
        a = args[i]
        if a in ("--force", "-f"):
            force = True
        elif a == "--max-pages":
            i += 1
            if i >= len(args) or not args[i].isdigit():
                raise SystemExit(f"--max-pages 后面要跟一个正整数，收到的是: {args[i] if i < len(args) else '空'}")
            max_pages = int(args[i])
        elif a.startswith("--max-pages="):
            max_pages = int(a.split("=", 1)[1])
        elif not a.startswith("-"):
            positional.append(a)
        i += 1
    return positional, force, max_pages


if __name__ == "__main__":
    positional, force_flag, max_pages = _parse_args(sys.argv[1:])
    if not positional:
        print("用法: python crawl_weread_ego.py <微信读书链接或ID> [--force] [--max-pages N]")
        sys.exit(1)
    ok = main(extract_book_id(positional[0]), force=force_flag, max_pages=max_pages)
    sys.exit(0 if ok else 1)
