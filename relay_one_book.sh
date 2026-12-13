#!/bin/zsh
# 单书接力链：抓取 → 后处理 → 导出 → 核对 → （可选）归档
#
# 抓取已完成的书会跳过抓取，直接走后面的步骤。交付核对不通过就不归档，退出码 1。
#
# 用法:
#   ./relay_one_book.sh <微信读书链接或书籍ID>
#
# 环境变量:
#   WEREAD_ARCHIVE_DIR  额外存一份的目录（例如外置盘）。设置了才归档；没设置就只留在 output/。
#                       归档时逐个文件核对大小，目录不存在但设置了的挂载点未挂载时，脚本以失败退出。
#   EGO_BROWSER_BIN     ego-browser 可执行文件路径，默认 ~/.local/bin/ego-browser
#   WEREAD_OUTPUT_DIR   抓取数据的输出根目录，默认是仓库下的 output/
#
# 退出码: 0 完成；1 抓取未完成 / 后处理或导出失败 / 核对未通过 / 归档失败；2 用法错误
BOOK=$1
if [ -z "$BOOK" ]; then
  echo "用法: $0 <微信读书链接或书籍ID>"
  exit 2
fi
REPO=${0:A:h}
cd "$REPO" || exit 1
PY=.venv/bin/python
if [ ! -x "$PY" ]; then
  echo "❌ 没找到虚拟环境里的 Python（$REPO/$PY）。请先按 README 创建：python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  exit 1
fi

# 从链接或 ID 里取出书籍 ID，用于定位 output/<book_id>_v2
BOOK_ID=$($PY -c "import sys;sys.path.insert(0,'.');from crawl_weread import extract_book_id;print(extract_book_id(sys.argv[1]))" "$BOOK")
if [ -z "$BOOK_ID" ]; then
  echo "❌ 未能解析出书籍 ID：$BOOK"
  exit 2
fi

echo "[$(date '+%H:%M:%S')] 启动抓取 ($BOOK_ID)..."
$PY crawl_weread_ego.py "$BOOK"
CRAWL_RC=$?
echo "[$(date '+%H:%M:%S')] 抓取进程退出 rc=$CRAWL_RC"

COMPLETED=$($PY -c "import json;print(json.load(open('output/${BOOK_ID}_v2/_state.json')).get('completed'))" 2>/dev/null)
if [ "$COMPLETED" != "True" ]; then
  echo "⚠️ 未完成（抓取 rc=$CRAWL_RC，completed=${COMPLETED:-<无状态文件>}），保留断点数据等待续跑（勿删 output/${BOOK_ID}_v2）"
  exit 1
fi

echo "=== 后处理 ==="
$PY postprocess_ego.py "$BOOK_ID" || { echo "❌ 后处理失败，停止"; exit 1; }
echo "=== 导出 PDF / EPUB / MD ==="
# export_book_ego.py 是上游 export_book.py 的修正版入口（PDF 小标题渲染、「第 N 条」徽章、加粗行粘连、文本层汉字编码）
$PY export_book_ego.py "$BOOK_ID" || { echo "❌ 导出失败，停止"; exit 1; }

echo "=== 交付核对 ==="
$PY verify_book.py "$BOOK_ID"
VERIFY_RC=$?
if [ $VERIFY_RC -ne 0 ]; then
  echo "❌ 核对未通过：产物保留在 output/，没有归档。"
  exit 1
fi

TITLE=$($PY -c "import json,re;print(re.sub(r'[<>:\"/\\\\|?*]','_',json.load(open('output/${BOOK_ID}_v2/meta.json')).get('title') or '${BOOK_ID}'))")
FILES=("output/${TITLE}（双字体精排）.pdf" "output/${TITLE}（双字体精排）.epub" "output/${TITLE}_纯Markdown笔记版.md" "output/${TITLE}_全书合并_HTML排版版.md")

# 归档（可选）
if [ -z "$WEREAD_ARCHIVE_DIR" ]; then
  echo "[$(date '+%H:%M:%S')] 完成。产物在 output/（没有设置 WEREAD_ARCHIVE_DIR，不另外归档）"
  exit 0
fi
ARCHIVE="$WEREAD_ARCHIVE_DIR"
if [ ! -d "$ARCHIVE:h" ]; then
  echo "❌ 归档目录所在的卷未挂载：$ARCHIVE:h"
  echo "   产物在 output/。挂载后重新运行即可补上：$0 $BOOK"
  echo "$(date '+%Y-%m-%d %H:%M:%S')  $BOOK_ID  《$TITLE》" >> output/_待归档.txt
  exit 1
fi
mkdir -p "$ARCHIVE" || { echo "❌ 无法创建归档目录 $ARCHIVE"; exit 1; }
OK=0; BAD=0
for F in "${FILES[@]}"; do
  BASE=${F:t}
  if [ ! -f "$F" ]; then echo "   ⚠️ 本地没有产物：$BASE"; BAD=$((BAD+1)); continue; fi
  if cp -f "$F" "$ARCHIVE/$BASE" && [ "$(stat -f %z "$F")" = "$(stat -f %z "$ARCHIVE/$BASE")" ]; then
    OK=$((OK+1))
  else
    echo "   ❌ 复制后大小不一致：$BASE"; BAD=$((BAD+1))
  fi
done
echo "📦 已存入 $ARCHIVE ：${OK}/4 个文件核对一致"
if [ $BAD -ne 0 ]; then
  echo "❌ 有 $BAD 个文件没有正确存入归档目录，这本书不算完成。"
  exit 1
fi
echo "[$(date '+%H:%M:%S')] 完成。output/ 与 $ARCHIVE 各存一份。"
