# 📚 WeRead Book Exporter (`weread-book-exporter`)

[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue.svg)](https://www.python.org/)
[![Playwright](https://img.shields.io/badge/Engine-Playwright-2EAD33.svg)](https://playwright.dev/)
[![ego lite](https://img.shields.io/badge/Engine-ego%20lite-6E7BFF.svg)](https://lite.ego.app/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

将微信读书 Web 端已购或会员书籍**无损抓取全书全文**，并一键导出为 **精排 PDF**、**标准 EPUB** 以及 **纯 Markdown 笔记（适配 Obsidian / Notion）**。

自动保留原书的**目录结构、标题层级、引文/重点段落样式与高清插图**，提供舒适的大字号双字体排版，方便个人深度学习、全文检索与知识库归档。

<p align="center">
  <img src="assets/preview.png" alt="WeRead Book Exporter 排版预览" width="100%">
</p>

---

## ✨ 核心特性

### 1. 100% 全书完整抓取（攻克网页端翻页漏字问题）
许多传统的微信读书抓取脚本在默认的上下滚动模式下运行，受限于网页端超长虚拟滚动容器的分片机制，翻页时极易跳过章节下半部分内容。
- **自动双栏翻页模式**：自动检测并切换至水平双栏模式，逐页完整遍历全书；
- **精准页面重组**：在底层捕获 Canvas 绘制指令与分栏坐标，精准还原每一页的文本流与段落顺序，杜绝跨页丢字、重复或错乱。

### 2. 原生级层次还原与断句修复
- **多级样式识别**：根据画布渲染的字号与字重，自动区分**章节标题、独立引文/核心段落、加粗小标题与普通正文**；
- **智能断句拼接**：自动修复因页面折行、翻页或插图穿插导致的句子中断，生成连贯自然的自然段；
- **插图自动下载**：自动提取并下载原书全部高清配图，按阅读顺序内嵌至对应位置。

### 3. 一键导出三大常用格式
| 导出格式 | 适用场景 | 特性说明 |
| :--- | :--- | :--- |
| **精排 PDF (`.pdf`)** | iPad 批注、电脑阅读、打印 | **苹方正文 + 楷体引文**大字号排版，内置封面、可点击目录页、PDF 侧边栏书签大纲 (Outline) 与页码 |
| **标准 EPUB (`.epub`)** | Apple Books / Kindle / 阅读器 | 内嵌多字体排版样式、完整目录导航树与原书高清插图 |
| **Markdown (`.md`)** | Obsidian / Notion / 个人知识库 | 提供**纯 Markdown 版**（引文自动转为 `>` 引用块）与**带样式标签版**，方便检索与做笔记 |

### 4. 温和抓取与防频控机制
- **随机波动翻页**：翻页间隔延长至 8～20 秒动态随机等待，告别机械固定的秒级请求；
- **分段长停顿保护**：每抓取 10～20 页自动触发 1～2 分钟长停顿，大幅降低服务端接口压力，确保大体量长篇书籍能够稳定平滑跑完全程。

---

## 🚀 快速开始 · 方式一：Playwright 驱动（弹出窗口，扫码一次）

### 1. 安装依赖（国内极速安装，仅需几秒）

```bash
# 克隆仓库
git clone https://github.com/WANGXIN-567/weread-book-exporter.git
cd weread-book-exporter

# 使用国内高速镜像安装依赖（推荐腾讯云或阿里云，稳定不报 403）
pip install -r requirements.txt -i https://mirrors.cloud.tencent.com/pypi/simple/
# 备用阿里云镜像：
# pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
```

> ⚡ **免下载 200MB 浏览器**：代码内置了智能浏览器检测，会自动直接调用电脑自带的 **Microsoft Edge** 或 **Google Chrome**；如果系统未安装上述浏览器，可执行 `playwright install chromium` 补充下载。

### 2. 一键抓取并导出全格式电子书（核心推荐）

直接复制微信读书网页版的完整链接（支持任意已购/会员书籍）：

```bash
# 直接粘贴整条网页链接（或书籍 ID 均可）：
python main.py https://weread.qq.com/web/reader/3b132980813ab94eeg013129
```

> **提示**：
> - 首次运行时会自动弹出浏览器窗口，使用微信扫码登录一次即可。
> - 脚本会自动完成「全书章节遍历 ➔ 原版高清封面下载 ➔ 插图下载 ➔ 精排 PDF 渲染 ➔ 双字体 EPUB 导出 ➔ Markdown 笔记生成」全流程！
> - 所有文件最终保存在 `output/` 目录下。

*(高级用法：如需分步运行，也可单独执行 `python crawl_weread.py <链接或ID>` 与 `python export_book.py <链接或ID>`)*

---

## 🤖 方式二：使用 ego lite 浏览器抓取（免弹窗 · 免扫码 · 后台静默）

[ego lite](https://lite.ego.app/) 是一款面向 AI Agent 的 Chromium 浏览器。本仓库提供 **Playwright 流程的修正版驱动 `crawl_weread_ego.py`**，直接复用 ego lite 里已登录的微信读书会话，全程不弹窗、不扫码、不抢占你的鼠标和标签页，适合后台批量导出。

> **推荐用方式二。** 上游原版的 `crawl_weread.py` / `export_book.py` 是按纯中文书写的，实测有几类问题，方式二的脚本都已修正（见下文「相对上游的修正」）。

### 1. 前置条件

- 安装并打开 [ego lite](https://lite.ego.app/)（首次启动会自动把 `ego-browser` CLI 装到 `~/.local/bin/ego-browser`）；
- **在 ego lite 中登录一次微信读书**（登录过期时脚本会把浏览器控制权交还给你，登录后重跑即可续传）；
- 本仓库依赖照常安装（`pip install -r requirements.txt`；PDF 导出需要本机装有 Chrome 或 Edge，无需 Playwright 自带的 Chromium）。

### 2. 一条命令跑完：抓取 → 后处理 → 导出 → 核对

```bash
chmod +x relay_one_book.sh
./relay_one_book.sh https://weread.qq.com/web/reader/<book_id>

# 想额外存一份到别的目录（例如外置盘），设置环境变量：
WEREAD_ARCHIVE_DIR="/Volumes/你的盘/电子书" ./relay_one_book.sh <book_id>
```

脚本会依次执行并逐关检查：**抓取** → 章节按官方目录重排、合并扉页碎片 → **导出** PDF / EPUB / Markdown → **交付核对**（`verify_book.py`）。核对不通过就不会归档，脚本以退出码 1 结束。抓取已完成的书再跑一次会跳过抓取，只重复后面的步骤，适合改了规则后重新导出。

产物在 `output/` 下：`<书名>（双字体精排）.pdf`、`.epub`、`<书名>_纯Markdown笔记版.md`、`<书名>_全书合并_HTML排版版.md`。

也可以分步执行：

```bash
python crawl_weread_ego.py https://weread.qq.com/web/reader/<book_id>   # ① 全书抓取
python postprocess_ego.py <book_id>                                     # ② 后处理
python export_book_ego.py <book_id>                                     # ③ 导出（注意是 _ego 版）
python verify_book.py <book_id>                                         # ④ 交付核对
```

### 3. 相对上游的修正

**抓取（`crawl_weread_ego.py`）**

| 上游的问题 | 表现 | 修正 |
| :--- | :--- | :--- |
| 把「两个字母以上的英文块」当成渲染器的测量串丢掉 | 英文单词缺字母：Reddit→Redd、Perplexity→Perplexy、https→hps | 只丢弃真正的探测串，保留有同行邻居的字母块 |
| 不还原英文单词之间的空格（画布逐字绘制、不画空格） | Google AI Mode→GoogleAIMode、One Medical→OneMedical | 按字符坐标间隙还原行内空格、折行处的空格、中文与英文之间的全角空格 |
| 大字号的章内小标题被当成新章节 | 75 项目录被切成 343 章，正文顺序错乱 | 带编号的标题，只有编号样式出现在官方目录里才算新章节 |
| 章标题在书页上分两行显示时只取到后一行 | 「第一章 如何打造人脉力」丢了「第一章」 | 两行拼起来等于目录条目才合并 |
| 小标题被画布用正文字号再画一遍（页面上不可见） | 每个小标题下面多一行重复文字 | 丢弃紧跟在标题后的不可见重绘 |
| 引文块里相邻的行直接拼接 | 推荐人的名字和头衔粘成一行 | 按行距区分续行与另起一行 |

**导出（`export_book_ego.py`，上游 `export_book.py` 的修正版入口）**

- PDF 里约一成常用汉字（一、人、自、用、长…）被写成部首编码，搜不到也复制不对 → 改回对应汉字；
- 数字开头的引文块被加上「第 N 条」徽章（本意是给法条用的）→ 只在原文确实写了「第N条」时才加；
- 加粗的小标题、图题、表格单元与后文粘连并整行变粗 → 按行宽拆开；
- PDF 不认识 Markdown 小标题，`## 标题` 被原样输出 → 渲染成小标题样式。

### 4. 其它工具

| 脚本 | 用途 |
| :--- | :--- |
| `verify_book.py <book_id>` | 交付核对：章节数、章节顺序与目录、章标题完整性、PDF 文本层与渲染、EPUB 结构、英文还原的证据。退出码 1 表示有阻断项 |
| `resegment_from_raw.py <book_id> [--dry-run]` | 改了章节切分规则后，用逐页原始数据离线重新切分，不必重抓 |
| `crawl_weread_ego.py <book> --max-pages N` | 只抓前 N 页（冒烟测试用），配合环境变量 `WEREAD_OUTPUT_DIR` 把输出指到临时目录 |
| `export_book_ego.py --fix-unicode <pdf路径>` | 只修正一份已有 PDF 的文本层 |

### 5. 实现要点（适配 ego-browser 的经验）

| 微信读书网页 / ego-browser 的行为 | 应对 |
| :--- | :--- |
| 点击处理器绑在子元素上，容器合成 `el.click()` 无效 | `evaluate` 读取元素矩形 → **坐标级 `mouse.click`** |
| 右侧工具栏悬停才显示 | 先 `mouse.move` 唤出，再取坐标点击 |
| 合成 `ArrowRight` 键盘事件不翻页 | 改点页脚 **`.renderTarget_pager_button_right`** 按钮 |
| Canvas 挂钩需在页面脚本前注入 | `cdp("Page.addScriptToEvaluateOnNewDocument")` + **幂等护栏**防重复挂钩 |
| `page.evaluate()` 传字符串时按表达式求值，`"() => x"` 返回函数对象 | 传真实的 JS 函数 |
| ego lite 禁止脚本读取 cookie | 登录态以页面顶栏有没有「登录」链接为准 |
| 任务空间交还给用户后，未获同意不得再操作 | 不重试、不另开空间绕过，等用户发话后 `takeOverTaskSpace` 接回 |

> 抓取数据在 `output/<book_id>_v2/`，与 Playwright 版共用同一套落盘结构，两套驱动可交替使用；中断后重跑自动续传。

### 6. 已知局限

- 自动核对只覆盖已知的几类缺陷，不能替代人工检查。建议新书导出后翻一下 PDF 的章标题页、序言页、图表页。
- 原书电子版自身的排版问题（例如把单词从中间断开）会如实保留，不做猜测性修正。
- 微信读书目录里的层级标题（只出现在目录、书页上没有独立页面的「第N章」）不会有对应的章节；只有标题、没有正文的章会保留为一个空白章扉页。

---

## 🛠️ 工作流程

```mermaid
flowchart LR
    A["微信读书网页版\n(自动切换双栏翻页)"] --> B["底层文本与插图捕获\n逐页提取字号/字重/坐标"]
    B --> C["段落重组与清洗\n合并跨行断句 & 去重"]
    C --> D["多格式导出引擎\nPDF / EPUB / Markdown"]
```

---

## ⚠️ 免责声明 (Disclaimer)

1. 本工具仅用于个人学习、读书笔记整理与前端渲染技术研究。
2. 请支持正版阅读，仅对您个人合法拥有阅读权限的书籍使用本工具，导出的文件请勿用于任何商业用途或公开传播。
3. 本仓库仅包含通用转换脚本，不包含任何受版权保护的书籍内容或个人登录信息。

---

如果这个工具对你的阅读与笔记整理有帮助，欢迎点亮一颗 **Star ⭐** 支持！
