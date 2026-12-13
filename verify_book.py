#!/usr/bin/env python3
"""verify_book.py — 交付前核对，防止有缺陷的书进入归档

每一项都对应一个实际踩过的坑。分成两级：

  阻断（FAIL）：产物有实质性缺陷，不应归档。退出码 1。
  提醒（WARN）：需要人工看一眼再决定，不阻断。

阻断项
  1. 章节：章节数与官方目录项数不相称（曾被把 75 项目录切成 343 章）；
     对上目录的章节顺序必须与目录一致。
  2. 重复：每个章内小标题后面不能再跟一行重复文字（画布会把小标题用正文字号再画一遍）。
  3. PDF 文本层：约一成常用汉字（一、人、自、用、长…）不能是部首编码，否则搜不到。
  4. PDF 渲染：不应出现 Markdown 标记「##」、误加的「第 N 条 .」徽章。
  5. 英文：书里英文较多、但抓取时没有还原出任何单词间空格（说明用的是会粘连英文单词的旧抓取逻辑）。
     依据是抓取时写下的证据文件 _english.json；没有证据文件的旧数据只提醒、不阻断。
  6. 元数据：必须有书名和作者。
  7. 文件：三种格式都存在且不为空；EPUB 能打开，章数与章节文件数一致。

提醒项
  - 旧抓取数据（没有 _english.json）：列出文本里「小写接大写」的英文词供人工看。
  - PDF 里残留的极少数无法映射的部首字符（⺎）。
  - 目录里没有对应章节的条目（「扉页」、只出现在目录里的「第N章」层级标题属正常）。
  - 出版社 / ISBN 缺失（版权页没有就属正常）。

用法: python verify_book.py <book_id> [--archive DIR]
  带 --archive 时，另外核对该目录下的副本与本地产物一致。
"""
import collections
import json
import os
import re
import sys
import zipfile

from pypdf import PdfReader

from crawl_weread import BASE, norm

RADICAL = re.compile(r"[\u2e80-\u2fdf]")
BADGE = re.compile(r"第\s*\d{1,4}\s*条\s*[.．、]")
# 只出现在目录里、书页上没有独立页面的层级标题
LEVEL_ONLY = re.compile(r"^(第\s*[0-9一二三四五六七八九十百千]+\s*[章回部篇卷节讲]|Part\b|Chapter\b|\d+(\.\d+)+$)")


def check_chapters(root):
    fails, warns = [], []
    with open(os.path.join(root, "_catalog.json"), encoding="utf-8") as f:
        catalog = json.load(f)
    files = sorted(f for f in os.listdir(os.path.join(root, "chapters")) if f.endswith(".md"))
    texts = [open(os.path.join(root, "chapters", fn), encoding="utf-8").read() for fn in files]
    titles = [t.split("\n", 1)[0].lstrip("# ").strip() for t in texts]
    cn = [norm(c) for c in catalog]
    tn = [norm(t) for t in titles]

    def cat_candidates(nt):
        """章标题可能对应的目录下标：文字相同，或一方包含另一方。
        包含匹配只对 ≥4 字的目录项开放——「序」「扉页」这类短条目做包含匹配会乱命中
        （「5.1.1 小程序短剧…」里的「序」字就曾让它匹配到目录第 3 项）。"""
        return [i for i, c in enumerate(cn) if c and (c == nt or (len(c) >= 4 and (c in nt or nt in c)))]

    # 1b 对上目录的章节，顺序必须与目录一致。
    # 一个章标题常能匹配多个目录项（「深挖数据金矿」同时像「深挖数据」和「深挖数据金矿」；
    # 合并后的「第1部分 量化领域」同时像两项），所以不逐章硬选一项，而是看整条序列能否单调：
    # 每一章在候选里取不小于前一章位置的最小值；取不到（候选全在前一章之前）才是真的乱序。
    # 对不上目录的章节（扉页碎片、推荐语这类）不参与。
    prev = -1
    for k, t in enumerate(tn):
        cand = cat_candidates(t)
        if not cand:
            continue
        nxt = next((i for i in sorted(cand) if i >= prev), None)
        if nxt is None:
            fails.append(f"章节顺序与官方目录不一致：《{titles[k - 1][:20]}》之后出现了《{t[:20]}》")
            break
        prev = nxt

    # 1a 章节数与目录不相称。正常的书章节数接近目录项数；章内小标题被当成章节时，
    # 章节数会是目录项数的几倍。
    ratio = len(titles) / max(len(catalog), 1)
    if len(catalog) >= 3 and ratio > 1.6:
        fails.append(f"章节数 {len(titles)} 是目录 {len(catalog)} 项的 {ratio:.1f} 倍：疑似把章内小标题切成了章节")

    # 1c 目录里找不到对应章节的条目
    missing = [c for c in catalog if norm(c) not in tn and not (len(norm(c)) >= 4 and any(norm(c) in t or t in norm(c) for t in tn))]
    if missing:
        others = [c for c in missing if not LEVEL_ONLY.match(c)]
        warns.append(f"目录里没有对应章节的条目 {len(missing)} 个：{[c[:18] for c in missing[:8]]}")
        if others:
            warns.append(f"      其中不是层级标题、值得人工确认的 {len(others)} 个：{[c[:22] for c in others[:6]]}")

    # 1d 章标题不完整：章标题只是某个目录条目的一部分，并不等于它。
    # 章标题在书页上分两行显示时（「第一章」+「如何打造人脉力」、「推荐序」+「构建有成效的职场人生」），
    # 只取到后一行就会这样——「第一章」「推荐序」这些字丢了，而上面的「互相包含」匹配会放过它。
    # 只看 >=4 字的章标题，免得「序」「后记」这类本身就短的标题被误判。
    partial = []
    for t in titles:
        nt = norm(t)
        if len(nt) < 4:
            continue
        longer = [c for c in catalog if len(norm(c)) > len(nt) + 1 and nt in norm(c)]
        if longer and nt not in cn:
            partial.append((t, longer[0]))
    if partial:
        fails.append(f"{len(partial)} 个章标题不完整，只是目录条目的一部分（书页上标题分两行显示，只取到了后一行）：{[(a[:12], b[:22]) for a, b in partial[:4]]}")

    # 2 章内小标题后面不能再跟一行重复文字
    dup = []
    for fn, t in zip(files, texts):
        lines = t.split("\n")
        for k in range(2, len(lines)):
            if lines[k - 2].startswith("## ") and lines[k].strip() and norm(lines[k]) == norm(lines[k - 2][3:]):
                dup.append((fn, lines[k - 2][3:][:20]))
    if dup:
        fails.append(f"{len(dup)} 个章内小标题后面跟着一行重复文字（标题的不可见重绘）：{dup[:4]}")

    subheads = sum(t.count("\n## ") for t in texts)
    return fails, warns, {"章节数": len(titles), "目录项数": len(catalog), "章内小标题": subheads}


def check_english(root, text):
    """英文文本是否完好。

    损伤来自上游的过滤器：把画布上成对绘制的字母（it/ti/on…）当探测字符丢掉（Reddit→Redd）、
    不还原单词间空格（Google AI Mode→GoogleAIMode）、英文句子折行处直接拼接（OrganicResearch）。

    判定依据是抓取时记录的证据（_english.json，由 crawl_weread_ego.py 在抓取结束时写出）：
    上面三种还原各做了多少处。这是抓取时的确定事实。书里只要英文词够多，这三项就都应 > 0。

    不从结果文本反推：粘连词（TwoSigma、LogMeIn）和本来就连写的品牌名（YouTube、HubSpot）
    在文本上长得一模一样，事后区分只能靠猜（试过词典、驼峰切分几种做法，误报漏报都多）。
    没有证据文件的旧数据，只把文本里「小写接大写」的词列出来供人工看，不据此阻断。
    """
    fails, warns = [], []
    words = len(re.findall(r"[A-Za-z]{2,}", re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)))
    info = {"英文词": words}
    path = os.path.join(root, "_english.json")
    evidence = None
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            evidence = json.load(f)
    if evidence is not None:
        info.update({k: evidence.get(k, 0) for k in ("latin_pairs", "word_gaps", "wrap_gaps")})
        if words >= 300 and not evidence.get("word_gaps"):
            fails.append(f"书里有 {words} 处英文，但抓取时没有还原出任何单词间空格：这份抓取数据不是用修正后的抓取逻辑得到的，英文单词会粘连")
    else:
        camel = sorted({w for w in re.findall(r"[A-Za-z][A-Za-z’-]+", text) if len(w) >= 6 and re.search(r"[a-z][A-Z]", w)})
        warns.append(f"这份抓取数据没有记录英文还原的证据（旧版抓取逻辑）。文本里「小写接大写」的英文词 {len(camel)} 种，需人工看是否粘连：{camel[:10]}")
    return fails, warns, info


def check_pdf(path):
    fails, warns = [], []
    pdf = PdfReader(path)
    pages = [(re.sub(r"\s+", "", p.extract_text() or "")) for p in pdf.pages]
    text = "".join(pages)

    # 3 文本层的部首编码
    rads = collections.Counter(RADICAL.findall(text))
    if sum(rads.values()) > 30:
        fails.append(f"PDF 文本层有 {sum(rads.values())} 个汉字是部首编码（搜不到「人」「一」这类常用字），文本层修正未生效")
    elif rads:
        warns.append(f"PDF 文本层残留 {sum(rads.values())} 个无法映射的字符：{dict(rads)}")
    if len(pdf.pages) >= 4 and not any(ch in text for ch in "一人用长"):
        fails.append("PDF 文本层搜不到「人」「一」「用」「长」中的任何一个")

    # 4 渲染缺陷
    if text.count("##"):
        fails.append(f"PDF 里有 {text.count('##')} 处 Markdown 标记「##」被原样输出")
    badge = sum(len(BADGE.findall(t)) for t in pages)
    if badge:
        fails.append(f"PDF 里有 {badge} 处误加的「第 N 条」徽章")
    if len(pdf.pages) < 4:
        fails.append(f"PDF 只有 {len(pdf.pages)} 页")
    return fails, warns, {"PDF 页数": len(pdf.pages), "大纲条目": len(pdf.outline) if pdf.outline else 0, "文本层部首字符": sum(rads.values())}


def check_epub(path, n_chapters):
    fails, warns = [], []
    try:
        with zipfile.ZipFile(path) as z:
            bad = z.testzip()
            names = z.namelist()
            chaps = [n for n in names if re.search(r"chap_\d+\.xhtml$", n)]
            imgs = [n for n in names if "/images/" in n]
            h1 = sum(z.read(n).decode("utf-8").count("<h1>") for n in chaps)
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError) as e:
        return [f"EPUB 无法打开：{e}"], warns, {}
    if bad:
        fails.append(f"EPUB 内有损坏的文件：{bad}")
    if len(chaps) != n_chapters:
        fails.append(f"EPUB 里有 {len(chaps)} 章，章节文件有 {n_chapters} 个")
    if h1 != len(chaps):
        warns.append(f"EPUB 中 {h1} 个章标题 / {len(chaps)} 章")
    return fails, warns, {"EPUB 章数": len(chaps), "EPUB 插图": len(imgs)}


def check_meta(root):
    with open(os.path.join(root, "meta.json"), encoding="utf-8") as f:
        meta = json.load(f)
    fails, warns = [], []
    if not meta.get("title") or not meta.get("author"):
        fails.append(f"缺少书名或作者：{meta.get('title')!r} / {meta.get('author')!r}")
    if not meta.get("publisher") or not meta.get("isbn"):
        warns.append(f"出版社 / ISBN 缺失：{meta.get('publisher')!r} / {meta.get('isbn')!r}（版权页没有就属正常）")
    return fails, warns, meta


def verify(book_id, archive=None, quiet=False):
    """核对一本书。返回 (阻断项列表, 提醒项列表)；quiet 时不打印。"""
    root = os.path.join(BASE, "output", book_id + "_v2")
    fails, warns, info = [], [], {}
    if not os.path.isdir(root):
        return [f"没有这本书的抓取数据：{root}"], warns, info

    f, w, i = check_chapters(root); fails += f; warns += w; info.update(i)
    f, w, meta = check_meta(root); fails += f; warns += w

    title = meta.get("title") or book_id
    safe = re.sub(r'[<>:"/\\|?*]', "_", title) or book_id
    paths = {
        "PDF": os.path.join(BASE, "output", f"{safe}（双字体精排）.pdf"),
        "EPUB": os.path.join(BASE, "output", f"{safe}（双字体精排）.epub"),
        "MD": os.path.join(BASE, "output", f"{safe}_纯Markdown笔记版.md"),
    }
    for kind, p in paths.items():
        if not os.path.isfile(p) or os.path.getsize(p) < 10_000:
            fails.append(f"{kind} 文件缺失或过小：{os.path.basename(p)}")

    if os.path.isfile(paths["PDF"]) and os.path.getsize(paths["PDF"]) >= 10_000:
        f, w, i = check_pdf(paths["PDF"]); fails += f; warns += w; info.update(i)
    if os.path.isfile(paths["EPUB"]) and os.path.getsize(paths["EPUB"]) >= 10_000:
        f, w, i = check_epub(paths["EPUB"], info.get("章节数", 0)); fails += f; warns += w; info.update(i)
    if os.path.isfile(paths["MD"]) and os.path.getsize(paths["MD"]) >= 10_000:
        with open(paths["MD"], encoding="utf-8") as fh:
            md = fh.read()
        f, w, i = check_english(root, re.sub(r"<[^>]+>", "", md)); fails += f; warns += w; info.update(i)
        info["MD 字符数"] = len(md)

    if archive:
        if not os.path.isdir(archive):
            warns.append(f"归档目录不存在：{archive}")
        else:
            stale = [k for k, p in paths.items() if not os.path.isfile(os.path.join(archive, os.path.basename(p)))
                     or os.path.getsize(os.path.join(archive, os.path.basename(p))) != os.path.getsize(p)]
            if stale:
                warns.append(f"归档目录里的副本与本地不一致：{stale}")

    if not quiet:
        print("《%s》  %s" % (title, "  ".join(f"{k} {v}" for k, v in info.items())))
        for x in fails:
            print(f"  ✗ {x}")
        for x in warns:
            print(f"  ! {x}")
        if fails:
            print(f"❌ 核对未通过：{len(fails)} 项阻断，{len(warns)} 项提醒。不要归档。")
        else:
            print(f"✅ 核对通过：0 项阻断，{len(warns)} 项提醒" + ("" if not warns else "（见上）"))
    return fails, warns, info


def main(argv):
    args, archive = [a for a in argv if not a.startswith("--")], None
    if "--archive" in argv:
        i = argv.index("--archive")
        if i + 1 >= len(argv):
            print("用法: python verify_book.py <book_id> [--archive DIR]")
            return 2
        archive = argv[i + 1]
        args = [a for a in args if a != archive]
    if not args:
        print("用法: python verify_book.py <book_id> [--archive DIR]")
        return 2
    fails, _, _ = verify(args[0], archive)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
