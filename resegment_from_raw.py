#!/usr/bin/env python3
"""resegment_from_raw.py — 不重新抓取，用逐页落盘的原始数据重新切分章节

改了 crawl_weread_ego.py 里的切分规则（classify_line）或章节渲染（render_md_v2）之后，
用它重新生成 chapters/ 与 raw/chap_*.json，不必重抓整本书。

只适用于带 "heading" 块的抓取数据：crawl_weread_ego.py 在识别出新章节时，会把触发切分的
那一行以 cls="heading" 记进 raw/page_*.json。更早的抓取数据没有记录章节标题行，不能重切。

用法: python resegment_from_raw.py <book_id> [--dry-run]
"""
import json
import os
import re
import shutil
import sys

from crawl_weread import norm
from crawl_weread_ego import OUTPUT_DIR, catalog_number_styles, classify_line, merged_heading, render_md_v2, text_len_of


def load_blocks(raw_dir):
    blocks = []
    for fn in sorted(f for f in os.listdir(raw_dir) if f.startswith("page_") and f.endswith(".json")):
        with open(os.path.join(raw_dir, fn), encoding="utf-8") as f:
            for b in json.load(f).get("blocks", []):
                blocks.append(b)
    return blocks


def resegment(blocks, catalog):
    """按与实时抓取相同的规则（crawl_weread_ego.py 的 classify_line / render_md_v2）把块流切成章节"""
    styles = catalog_number_styles(catalog)
    cur_title = catalog[0] if catalog else "扉页"
    seen_titles = {cur_title}
    pending_heading = None   # 刚出现、其后还没有任何正文的标题文字（norm 后）
    buf, chapters = [], []
    # 是否已经在书页上见过章节标题。见过之后，一个只有标题、没有正文的章
    # （「第二章 如何把陌生人变成熟人」，正文直接从第一节开始）也要作为一个章节写出来，
    # 与官方目录一致；在第一个标题之前的内容不属于任何章，照旧没有正文就不写。
    started = [False]

    def flush():
        if buf or started[0]:
            body, imgs = render_md_v2(cur_title, buf, len(chapters) + 1)
            chapters.append({"title": cur_title, "body": body, "images": imgs})
            buf.clear()
            started[0] = False

    for b in blocks:
        if b.get("type") == "img":
            buf.append({"type": "img", "src": b["src"]})
            continue
        text = b["text"].strip()
        cls = "title" if b.get("cls") == "heading" else b.get("cls")
        action, data = classify_line(text, cls, cur_title, catalog, styles, seen_titles, pending_heading)
        if action == "chapter":
            # 章标题在书页上分两行显示：当前章还没有正文，且这一行接在章标题后面正好是目录条目
            # （「第一章」+「如何打造人脉力」）→ 并入当前章标题，不开新章。与实时抓取的逻辑一致。
            full = merged_heading(cur_title, text, catalog) if not buf else None
            if full is not None:
                cur_title = full
                seen_titles.add(cur_title)
                pending_heading = norm(text)
                continue
            flush()
            cur_title, remainder = data
            seen_titles.add(cur_title)
            pending_heading = norm(text)
            started[0] = True
            if remainder:
                buf.append({"type": "line", "cls": "js", "text": remainder})
                pending_heading = None
        elif action == "subhead":
            pending_heading = norm(text)
            if not (buf and buf[-1].get("cls") == "subhead" and buf[-1]["text"] == text):
                buf.append({"type": "line", "cls": "subhead", "text": text})
        elif action != "skip":
            pending_heading = None
            # lead（到下一行的行距）要一起带上：引文块靠它区分段内续行和另起一行的条目
            buf.append({"type": "line", "cls": cls, "text": text, "lead": b.get("lead")})
    flush()
    return chapters


def load_image_names(raw_dir):
    """raw/chap_*.json 里的「原图 URL → 文件名」对应。必须在改写这些文件之前读取。"""
    names = {}
    for fn in os.listdir(raw_dir):
        if fn.startswith("chap_") and fn.endswith(".json"):
            with open(os.path.join(raw_dir, fn), encoding="utf-8") as f:
                for im in json.load(f).get("images", []):
                    names[im["src"]] = im["name"]
    return names


def rename_images(img_dir, old, chapters):
    """章节编号变了，插图文件名（ch章号_img序号）要跟着改。按原图 URL 建立新旧对应。"""
    new = {im["src"]: im["name"] for ch in chapters for im in ch["images"]}
    if not os.path.isdir(img_dir):
        return 0
    changes = [(old[s], new[s]) for s in new if s in old and old[s] != new[s]
               and os.path.exists(os.path.join(img_dir, old[s]))]
    tmp = os.path.join(img_dir, "_rename_tmp")
    os.makedirs(tmp, exist_ok=True)
    for a, _ in changes:   # 先全部挪到临时目录，避免新旧文件名互相覆盖
        os.rename(os.path.join(img_dir, a), os.path.join(tmp, a))
    for a, b in changes:
        os.rename(os.path.join(tmp, a), os.path.join(img_dir, b))
    os.rmdir(tmp)
    return len(changes)


def main(book_id, dry_run):
    root = os.path.join(OUTPUT_DIR, book_id + "_v2")
    ch_dir, raw_dir, img_dir = (os.path.join(root, d) for d in ("chapters", "raw", "images"))
    with open(os.path.join(root, "_catalog.json"), encoding="utf-8") as f:
        catalog = json.load(f)

    blocks = load_blocks(raw_dir)
    n_head = sum(1 for b in blocks if b.get("cls") == "heading")
    if not n_head:
        print("❌ 这份抓取数据没有记录章节标题行（heading 块），是旧版驱动抓的，无法离线重切")
        return False

    chapters = resegment(blocks, catalog)
    titles = [ch["title"] for ch in chapters]
    tn = [norm(t) for t in titles]

    def has_chapter(c):
        nc = norm(c)
        return any(t == nc or t in nc or nc in t for t in tn)

    missing = [c for c in catalog if not has_chapter(c)]
    subheads = sum(ch["body"].count("\n## ") for ch in chapters)
    chars = sum(text_len_of(ch["body"]) for ch in chapters)
    imgs = sum(len(ch["images"]) for ch in chapters)
    old_count = len([f for f in os.listdir(ch_dir) if f.endswith(".md")]) if os.path.isdir(ch_dir) else 0

    print(f"书名目录 {len(catalog)} 项 | 章节标题行 {n_head} 条")
    print(f"重切结果: {len(chapters)} 章（原来 {old_count} 章）| 章内小标题 {subheads} 条 | 正文约 {chars} 字 | 插图 {imgs} 张")
    print(f"目录里找不到对应章节的条目 {len(missing)} 个: {missing[:6]}")
    seq = []
    for t in titles:
        nc = norm(t)
        idx = next((i for i, c in enumerate(catalog) if norm(c) == nc or nc in norm(c)), None)
        if idx is not None:
            seq.append(idx)
    print(f"对上目录的章节顺序与目录{'一致' if seq == sorted(seq) else '不一致'}（对上 {len(seq)} 个）")

    if dry_run:
        print("（--dry-run：未写入任何文件）")
        return True

    old_imgs = load_image_names(raw_dir)
    prev = os.path.join(root, "_chapters_prev")
    if os.path.isdir(prev):
        shutil.rmtree(prev)
    if os.path.isdir(ch_dir):
        os.rename(ch_dir, prev)
    os.makedirs(ch_dir, exist_ok=True)
    for fn in os.listdir(raw_dir):
        if fn.startswith("chap_") and fn.endswith(".json"):
            os.remove(os.path.join(raw_dir, fn))

    for i, ch in enumerate(chapters, start=1):
        with open(os.path.join(ch_dir, "%04d.md" % i), "w", encoding="utf-8") as f:
            f.write(ch["body"])
        with open(os.path.join(raw_dir, "chap_%04d.json" % i), "w", encoding="utf-8") as f:
            json.dump({"title": ch["title"], "images": ch["images"], "text_len": text_len_of(ch["body"])},
                      f, ensure_ascii=False)

    renamed = rename_images(img_dir, old_imgs, chapters)

    sf = os.path.join(root, "_state.json")
    state = {}
    if os.path.exists(sf):
        with open(sf, encoding="utf-8") as f:
            state = json.load(f)
    state["saved_chapter_count"] = len(chapters)
    state["last_title"] = titles[-1] if titles else ""
    with open(sf, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

    print(f"✅ 已重写 {len(chapters)} 章，插图改名 {renamed} 个；上一版章节留在 {prev}（确认无误后可删除）")
    return True


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    if not args:
        print("用法: python resegment_from_raw.py <book_id> [--dry-run]")
        sys.exit(1)
    ok = main(args[0], "--dry-run" in sys.argv)
    sys.exit(0 if ok else 1)
