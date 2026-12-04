#!/usr/bin/env python3
"""md2doc - 将 Markdown 文档转换为带排版样式的 HTML（index.html + start.html）。

零依赖，仅使用 Python 标准库。支持的 Markdown 子集：
  # / ## / ### 标题、段落、**加粗**、`行内代码`、[链接](url)、
  有序/无序列表（支持一级嵌套）、管道表格、> 引用块、``` 代码围栏、--- 分隔线。

渲染规则：
  - 第一个 # 作为文档标题，其后的段落作为导语；
  - 每个 ## 生成一个编号章节（01、02…），### 为章节内小节；
  - > 引用块渲染为提示条，支持类型标注：> [default] 主题色（默认，可省略标注）、
    > [error] 红色（重点阅读）、> [warn] 橙色（需要注意）、> [info] 深灰（正常阅读）；
    若引用块内含 → 开头的行，渲染为流程框；
  - ```flow 围栏渲染为流程框（首行非 → 行作为流程标题）；未声明 flow 的普通
    围栏一律渲染为预格式化代码块；
  - ```prompt 围栏不渲染原文，输出带 <!-- prompt:<hash>:start/end --> 注释
    标记的块（id 为 prompt 文本的内容 hash），由 agent 生成内容后填充；
    重新生成时先按 hash 精确匹配（插入/删除/移动其他块不影响），落单的新旧块
    再按顺序配对：文本一致视为未变更（兼容旧的数字 id）、不一致保留旧图案并
    加变更横幅、无配对则输出占位槽；每个块的处理状态打印到 stdout
    （见 SKILL.md 工作流程）；
  - 自动生成右侧吸顶目录（scrollspy）与 start.html 入口页；
  - 页面左上角提供「文档目录」悬浮按钮，点击展开左侧悬浮 sidebar（默认收起，
    悬浮显示不挤压正文），列出所有已生成文档；目录数据按文件结构生成
    nav.js（每次转换覆盖），手动排序另存 nav.manual.js（不覆盖、存在时优先生效）；
  - 支持 blue / green / orange / purple 四种主题色（--theme）与浅色 / 深色
    两种模式（--mode 指定默认模式），页面右下角悬浮按钮可切换深浅模式、
    回到顶部，模式选择通过 localStorage 记忆；
  - `![alt](src)` 图片与 `[文字](路径)` 本地链接按 Markdown 标准语义解析
    （相对路径相对于当前 md 文件）：目录输入时输出镜像源目录结构，相对路径
    原样成立，.md 链接自动改写为 .html，非 md 资源原样复制；单文件输入时
    引用到的本地资源复制进输出目录；外部 URL 与 #锚点不处理；
  - 文末自动生成「引用文档」章节，列出本文链接到的其他文档（按目标去重，
    显示目标文档的 # 标题）；引用的本地文件不存在或超出根目录时 stdout 告警。
"""
import argparse
import datetime
import hashlib
import html
import json
import os
import re
import shutil
import sys
from pathlib import Path

# ---------------------------------------------------------------- 内联格式

def rewrite_url(url: str) -> str:
    """处理链接/图片地址（Markdown 标准语义：相对路径相对于当前 md 文件）。

    - 外部协议（http:、mailto: 等）、//、#锚点：原样返回；
    - 本地 .md 链接：路径部分不动，后缀改写为 .html，并把目标文档记入
      CTX.refs（按目标去重，供文末引用列表使用）；
    - 其他本地文件（图片等）：目录模式下原样返回（输出镜像源目录结构，
      相对路径天然成立）；单文件模式下记入 CTX.assets，转换后复制进输出目录；
    - 路径超出根目录或目标不存在：原样返回并记入 CTX.missing，转换后告警。
    """
    if re.match(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|//|#)", url):
        return url
    path, sep, frag = url.partition("#")
    if not path:
        return url
    joined = os.path.normpath(os.path.join(str(CTX.cur_dir), path)).replace(os.sep, "/")
    if joined == ".." or joined.startswith("../"):
        CTX.missing.setdefault(url, "路径超出文档根目录，未处理")
        return url
    src = CTX.root / joined
    suffix = sep + frag if sep else ""
    if path.lower().endswith(".md"):
        out = path[:-3] + ".html" + suffix
        if src.is_file():
            if src != CTX.cur_file:
                CTX.refs.setdefault(joined, (out, src))
        else:
            CTX.missing.setdefault(url, "链接的文档不存在")
        return out
    if src.is_file():
        if CTX.single_file:
            CTX.assets.add(joined)
    else:
        CTX.missing.setdefault(url, "引用的文件不存在")
    return url


def doc_title(path: Path) -> str:
    """读取文档第一个 # 标题，用于引用列表显示。"""
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^#\s+(.*)$", line.strip())
            if m:
                return re.sub(r"[*`]", "", m.group(1)).strip()
    except OSError:
        pass
    return ""


def inline(text: str) -> str:
    s = html.escape(text, quote=False)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)",
               lambda m: f'<img src="{rewrite_url(m.group(2))}" alt="{m.group(1)}">', s)
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)",
               lambda m: f'<a href="{rewrite_url(m.group(2))}">{m.group(1)}</a>', s)
    return s

# ---------------------------------------------------------------- 块级解析

def parse_blocks(md: str):
    lines = md.replace("\r\n", "\n").split("\n")
    blocks, i = [], 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("```"):
            lang = stripped[3:].strip().lower()
            j = i + 1
            buf = []
            while j < len(lines) and not lines[j].strip().startswith("```"):
                buf.append(lines[j])
                j += 1
            blocks.append(("code", ("\n".join(buf), lang)))
            i = j + 1
        elif stripped.startswith("|"):
            tbl = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                tbl.append(lines[i].strip())
                i += 1
            blocks.append(("table", tbl))
        elif stripped.startswith(">"):
            buf = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                buf.append(lines[i].strip().lstrip(">").strip())
                i += 1
            blocks.append(("quote", buf))
        elif re.match(r"^#{1,6}\s", stripped):
            m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
            blocks.append(("h" + str(len(m.group(1))), m.group(2).strip()))
            i += 1
        elif re.match(r"^(-{3,}|\*{3,})$", stripped):
            blocks.append(("hr", None))
            i += 1
        elif re.match(r"^([-*+]|\d+[.、])\s+", stripped):
            items = []  # (indent, ordered, text)
            while i < len(lines):
                m = re.match(r"^(\s*)([-*+]|\d+[.、])\s+(.*)$", lines[i])
                if not m:
                    break
                indent = len(m.group(1))
                ordered = not m.group(2).startswith(("-", "*", "+"))
                items.append((indent, ordered, m.group(3).strip()))
                i += 1
            blocks.append(("list", items))
        else:
            buf = [stripped]
            i += 1
            while i < len(lines) and lines[i].strip() and not re.match(
                r"^(#{1,6}\s|```|>|\||([-*+]|\d+[.、])\s+|-{3,}$)", lines[i].strip()
            ):
                buf.append(lines[i].strip())
                i += 1
            blocks.append(("p", " ".join(buf)))
    return blocks

# ---------------------------------------------------------------- 渲染

def render_list(items):
    """支持一级嵌套：indent > 0 的条目归入上一个顶级条目。"""
    out, i = [], 0
    while i < len(items):
        indent, ordered, text = items[i]
        tag = "ol" if ordered else "ul"
        sub = []
        j = i + 1
        while j < len(items) and items[j][0] > indent:
            sub.append(items[j])
            j += 1
        li = inline(text)
        if sub:
            li += render_list(sub)
        out.append((tag, li))
        i = j
    html_out, k = [], 0
    while k < len(out):
        tag = out[k][0]
        buf = []
        while k < len(out) and out[k][0] == tag:
            buf.append(out[k][1])
            k += 1
        html_out.append(f"<{tag}>" + "".join(f"<li>{b}</li>" for b in buf) + f"</{tag}>")
    return "".join(html_out)


def render_table(rows):
    def cells(row):
        return [c.strip() for c in row.strip().strip("|").split("|")]
    header = cells(rows[0])
    body = [cells(r) for r in rows[1:] if not re.match(r"^\|?[\s:|-]+\|?$", r)]
    th = "".join(f"<th>{inline(c)}</th>" for c in header)
    trs = "".join(
        "<tr>" + "".join(f"<td>{inline(c)}</td>" for c in r) + "</tr>" for r in body
    )
    return (f'<div class="tbl-wrap"><table><thead><tr>{th}</tr></thead>'
            f"<tbody>{trs}</tbody></table></div>")


def render_flow(lines, css_class="flow"):
    """→ 开头的行渲染为步骤；其前的行作为流程标题。"""
    title, steps, seen_step = [], [], False
    for l in lines:
        s = l.strip()
        if not s:
            continue
        if s.startswith("→") or s.startswith("->"):
            seen_step = True
            steps.append(re.sub(r"^(→|->)\s*", "", s))
        elif not seen_step:
            title.append(s)
        else:
            steps.append(s)
    parts = [f'<div class="{css_class}">']
    if title:
        parts.append(f'<div class="flow-title">{inline(" ".join(title))}</div>')
    for st in steps:
        parts.append(f'<div class="step"><span class="arrow">→</span><span>{inline(st)}</span></div>')
    parts.append("</div>")
    return "".join(parts)


def is_flow_lines(lines):
    nonempty = [l for l in lines if l.strip()]
    if not nonempty:
        return False
    arrows = [l for l in nonempty if l.strip().startswith(("→", "->"))]
    return len(arrows) >= max(1, len(nonempty) // 2)


def render_code(text, lang=""):
    if lang == "flow":
        return render_flow(text.split("\n"))
    if lang == "prompt":
        return render_prompt(text)
    return f"<pre>{html.escape(text)}</pre>"


def render_prompt(text):
    """prompt 块不渲染原文，输出带注释标记的块，由 agent 生成内容后填充。

    块 id 为 prompt 文本的内容 hash（对插入/删除/移动稳定）。块结构
    （标记与 meta 在 agent 替换内容时必须保留）：
      <!-- prompt:<hash>:start -->
      <div class="prompt-meta" hidden data-prompt="..."></div>
      ...占位槽 / 已生成内容 / 变更横幅+旧内容...
      <!-- prompt:<hash>:end -->
    新旧块匹配规则见 plan_prompts。
    """
    pid, desc, status, old_prompt, old_content = CTX.prompt_plan[CTX.prompt_idx]
    CTX.prompt_idx += 1
    meta = f'<div class="prompt-meta" hidden data-prompt="{html.escape(desc, quote=True)}"></div>'
    if status == "unchanged":
        inner = old_content
    elif status == "changed":
        inner = (
            f'<div class="prompt-stale">prompt 已变更，待 agent 按差异更新图案。'
            f"旧：{inline(old_prompt)} ｜ 新：{inline(desc)}</div>" + old_content
        )
    else:
        inner = f'<div class="prompt-slot">待生成（agent 补齐）：{inline(desc)}</div>'
    return (
        f"<!-- prompt:{pid}:start -->\n{meta}\n{inner}\n<!-- prompt:{pid}:end -->"
    )


def normalize_prompt(text):
    return " ".join(l.strip() for l in text.split("\n") if l.strip())


def prompt_id(desc):
    return hashlib.sha1(desc.encode("utf-8")).hexdigest()[:10]


def collect_prompt_descs(intro_blocks, sections):
    """按文档顺序收集所有 ```prompt 围栏的规范化文本。"""
    descs = []
    for kind, body in intro_blocks:
        if kind == "code" and body[1] == "prompt":
            descs.append(normalize_prompt(body[0]))
    for _, blks in sections:
        for kind, body in blks:
            if kind == "code" and body[1] == "prompt":
                descs.append(normalize_prompt(body[0]))
    return descs


def plan_prompts(new_descs, old_list):
    """匹配新旧 prompt 块，返回 [[pid, desc, status, old_prompt, old_content]]。

    先按内容 hash 精确匹配（块的插入/删除/移动不影响其他块）；未匹配的新块
    与未匹配的旧块按文档顺序配对：文本一致视为未变更（兼容旧的数字 id 标记），
    不一致视为已变更（保留旧图案并加变更横幅）；落单的新块为新增。
    """
    plan = [None] * len(new_descs)
    pool = {}
    for oid, p, c in old_list:
        pool.setdefault(re.sub(r"-\d+$", "", oid), []).append((oid, p, c))
    used = set()
    for i, d in enumerate(new_descs):
        h = prompt_id(d)
        if pool.get(h):
            oid, p, c = pool[h].pop(0)
            used.add(oid)
            plan[i] = [h, d, "unchanged", p, c]
    leftover = [(oid, p, c) for oid, p, c in old_list if oid not in used]
    j = 0
    for i, d in enumerate(new_descs):
        if plan[i] is not None:
            continue
        if j < len(leftover):
            _, p, c = leftover[j]
            j += 1
            plan[i] = [prompt_id(d), d, "unchanged" if p == d else "changed", p, c]
        else:
            plan[i] = [prompt_id(d), d, "new", "", ""]
    # 同文档内完全相同的 prompt 文本会算出相同 hash，追加序号保证标记唯一
    seen = {}
    for entry in plan:
        n = seen.get(entry[0], 0) + 1
        seen[entry[0]] = n
        if n > 1:
            entry[0] = f"{entry[0]}-{n}"
    return plan


PROMPT_STATUS_LABEL = {
    "new": "new（待 agent 生成）",
    "changed": "changed（保留旧图案，待 agent 更新）",
    "unchanged": "unchanged（保留已生成内容）",
}


class _RenderCtx:
    prompt_idx = 0
    prompt_plan = []
    root = Path(".")       # 文档根目录（目录输入=输入目录；单文件=md 所在目录）
    cur_dir = Path(".")    # 当前 md 所在目录（根相对）
    cur_file = None        # 当前 md 路径
    single_file = True
    nav_manual = False     # 输出目录存在 nav.manual.js 时各页追加加载（手动排序优先生效）
    refs = {}              # .md 引用：根相对路径 -> (改写后 url, 源文件路径)，有序去重
    missing = {}           # 原始 url -> 告警原因
    assets = set()         # 单文件模式待复制的本地资源（根相对路径）


CTX = _RenderCtx()

PROMPT_BLOCK_RE = re.compile(
    r"<!-- prompt:([0-9a-z-]+):start -->(.*?)<!-- prompt:\1:end -->", re.S
)
PROMPT_META_RE = re.compile(
    r'<div class="prompt-meta"[^>]*data-prompt="([^"]*)"[^>]*></div>'
)


def extract_old_prompts(html_text):
    """从已有 HTML 中按文档顺序提取 prompt 块：[(id, prompt 文本, 已生成内容)]。"""
    out = []
    for m in PROMPT_BLOCK_RE.finditer(html_text):
        inner = m.group(2)
        mm = PROMPT_META_RE.search(inner)
        prompt = html.unescape(mm.group(1)) if mm else ""
        content = PROMPT_META_RE.sub("", inner).strip()
        out.append((m.group(1), prompt, content))
    return out


def render_quote(lines):
    lines = list(lines)
    css = ""
    if lines:
        m = re.match(r"^\[(default|error|warn|info)\]\s*(.*)$", lines[0].strip())
        if m:
            tag, rest = m.group(1), m.group(2)
            css = "" if tag == "default" else " " + tag
            lines = ([rest] if rest else []) + lines[1:]
    if is_flow_lines(lines):
        return render_flow(lines)
    paras = [f"<div>{inline(l)}</div>" for l in lines if l.strip()]
    return f'<div class="note{css}">{"".join(paras)}</div>'


def render_blocks(blocks):
    return "".join(
        {
            "p": lambda b: f"<p>{inline(b)}</p>",
            "h3": lambda b: f"<h3>{inline(b)}</h3>",
            "h4": lambda b: f"<h4>{inline(b)}</h4>",
            "list": render_list,
            "table": render_table,
            "code": lambda b: render_code(b[0], b[1]),
            "quote": render_quote,
            "hr": lambda b: "<hr>",
            "raw": lambda b: b,
        }[kind](body)
        for kind, body in blocks
        if kind not in ("h1", "h2")
    )

# ---------------------------------------------------------------- 页面模板

CSS = """
:root{--bg:#f4f5f7;--card:#fff;--ink:#1f2329;--ink-2:#4e5566;--ink-3:#8a91a3;--line:#e8eaf0;--panel:#f8f9fc;--radius:12px;--shadow:0 1px 3px rgba(31,35,41,.05);
--note-bg:#f7faff;--error:#d93026;--error-bg:#fef1f0;--warn:#e8912d;--warn-bg:#fff7ec;--warn-ink:#8a5a12;--info:#8a91a3;--info-bg:#f2f3f5;--gold:#c9a63d;--gold-bg:#fffdf5;--gold-ink:#8a6d1f}
html[data-mode=dark]{--bg:#14161a;--card:#1d2026;--ink:#e8eaf0;--ink-2:#b4bac8;--ink-3:#7d8496;--line:#2c313a;--panel:#232730;--shadow:0 1px 3px rgba(0,0,0,.45);
--note-bg:#1a2333;--error:#f0736a;--error-bg:#33201f;--warn:#eda659;--warn-bg:#33281a;--warn-ink:#eda659;--info:#9aa1b3;--info-bg:#24282f;--gold:#d4b45c;--gold-bg:#2b2618;--gold-ink:#d4b45c}
:root{--accent:#2f6bff;--accent-soft:#eaf1ff;--accent-hover:#2258d6}
html[data-theme=green]{--accent:#0ea05e;--accent-soft:#e6f6ee;--accent-hover:#0b8a4f}
html[data-theme=orange]{--accent:#e8730c;--accent-soft:#fff1e3;--accent-hover:#c96407}
html[data-theme=purple]{--accent:#7c5cff;--accent-soft:#f0ecff;--accent-hover:#6446e8}
html[data-mode=dark][data-theme=blue]{--accent:#6b96ff;--accent-soft:#1c2a4d;--accent-hover:#8aaaff}
html[data-mode=dark][data-theme=green]{--accent:#4ecb8f;--accent-soft:#123527;--accent-hover:#6fd8a5}
html[data-mode=dark][data-theme=orange]{--accent:#f79a4e;--accent-soft:#3a2712;--accent-hover:#f8ab6b}
html[data-mode=dark][data-theme=purple]{--accent:#a48fff;--accent-soft:#28204d;--accent-hover:#b7a5ff}
*{margin:0;padding:0;box-sizing:border-box}
html{scroll-behavior:smooth}
body{background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei","Helvetica Neue",Arial,sans-serif;font-size:15px;line-height:1.8;-webkit-font-smoothing:antialiased}
.layout{max-width:1560px;margin:0 auto;padding:48px 32px 120px;display:grid;grid-template-columns:minmax(200px,1fr) minmax(0,920px) minmax(200px,1fr);column-gap:40px}
main{grid-column:2;min-width:0}
.badges{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:22px}
.badge{display:inline-block;padding:4px 14px;border-radius:6px;font-size:13px;line-height:1.6}
.badge.primary{background:var(--accent);color:#fff;font-weight:600}
.badge.plain{background:var(--card);color:var(--ink-2);border:1px solid var(--line)}
h1.doc-title{font-size:34px;font-weight:700;letter-spacing:1px;margin-bottom:18px}
.doc-intro{color:var(--ink-2);margin-bottom:18px}
.doc-intro p{max-width:760px}
.doc-intro strong{color:var(--ink)}
.doc-meta{color:var(--ink-3);font-size:13.5px;display:flex;gap:28px;flex-wrap:wrap;padding-bottom:28px;border-bottom:1px solid var(--line)}
section{margin-top:56px}
.sec-head{display:flex;align-items:center;gap:14px;margin-bottom:20px}
.sec-no{background:var(--accent-soft);color:var(--accent);font-weight:700;font-size:14px;padding:3px 10px;border-radius:6px;letter-spacing:1px}
.sec-head h2{font-size:24px;font-weight:700;letter-spacing:1px}
.card{background:var(--card);border-radius:var(--radius);padding:28px 32px;box-shadow:var(--shadow)}
.card h3{font-size:17px;font-weight:700;margin:26px 0 12px}
.card h3:first-child{margin-top:0}
.card h4{font-size:15px;font-weight:700;margin:18px 0 8px}
.card p{color:var(--ink-2);margin:10px 0}
.card p strong,.card li strong{color:var(--ink)}
.card ol,.card ul{padding-left:22px;color:var(--ink-2);margin:10px 0}
.card li{margin:6px 0}
.card li>ul,.card li>ol{margin:4px 0}
code{font-family:"SF Mono",Menlo,Consolas,monospace;font-size:.88em;background:var(--accent-soft);color:var(--accent);padding:2px 8px;border-radius:5px;white-space:nowrap}
pre{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px 18px;overflow-x:auto;font-family:"SF Mono",Menlo,Consolas,monospace;font-size:13px;line-height:1.7;margin:14px 0;white-space:pre-wrap}
.note{border-left:3px solid var(--accent);background:var(--note-bg);border-radius:0 8px 8px 0;padding:12px 18px;color:var(--ink-2);margin:14px 0}
.note strong{color:var(--ink)}
.note.error{border-left-color:var(--error);background:var(--error-bg)}
.note.warn{border-left-color:var(--warn);background:var(--warn-bg)}
.note.info{border-left-color:var(--info);background:var(--info-bg)}
.prompt-slot{border:1.5px dashed var(--gold);background:var(--gold-bg);color:var(--gold-ink);border-radius:10px;padding:14px 18px;margin:14px 0;font-size:13.5px}
.prompt-stale{border:1.5px dashed var(--warn);background:var(--warn-bg);color:var(--warn-ink);border-radius:10px;padding:10px 16px;margin:14px 0 12px;font-size:13px}
.flow{border:1.5px dashed var(--line);border-radius:10px;padding:18px 22px;margin:14px 0}
.flow .flow-title{font-weight:700;margin-bottom:10px}
.flow .step{display:flex;gap:10px;color:var(--ink-2);padding:3px 0}
.flow .step .arrow{color:var(--accent);font-weight:700;flex:none}
.card img{max-width:100%;border-radius:8px}
p>img:only-child{display:block;margin:14px 0}
ul.refs .ref-path{color:var(--ink-3);font-size:12.5px;margin-left:10px}
.tbl-wrap{overflow-x:auto;margin:14px 0;border:1px solid var(--line);border-radius:10px}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:11px 16px;border-bottom:1px solid var(--line);vertical-align:top}
th{background:var(--panel);color:var(--ink);font-weight:600;white-space:nowrap}
tr:last-child td{border-bottom:none}
td{color:var(--ink-2)}
td:first-child{white-space:nowrap;color:var(--ink)}
.toc{position:sticky;top:48px;align-self:start;grid-column:3;justify-self:start;width:200px;max-width:100%}
.toc-title{font-size:14px;color:var(--ink);font-weight:600;margin-bottom:14px}
.toc a{display:block;padding:7px 0 7px 16px;color:var(--ink-2);text-decoration:none;font-size:14px;border-left:2px solid var(--line);transition:color .15s,border-color .15s}
.toc a:hover{color:var(--accent)}
.toc a.active{color:var(--accent);border-left-color:var(--accent);font-weight:600}
hr{border:none;border-top:1px solid var(--line);margin:18px 0}
.fab-group{position:fixed;right:24px;bottom:24px;display:flex;flex-direction:column;gap:10px;z-index:50}
.fab{width:42px;height:42px;border-radius:50%;border:1px solid var(--line);background:var(--card);color:var(--ink-2);font-size:17px;cursor:pointer;display:flex;align-items:center;justify-content:center;box-shadow:var(--shadow);transition:color .15s,border-color .15s,opacity .2s,transform .2s}
.fab:hover{color:var(--accent);border-color:var(--accent)}
#toTop{opacity:0;pointer-events:none;transform:translateY(8px)}
#toTop.show{opacity:1;pointer-events:auto;transform:none}
.nav-toggle{position:fixed;left:18px;top:18px;z-index:61;width:42px;height:42px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--ink-2);font-size:17px;cursor:pointer;display:flex;align-items:center;justify-content:center;box-shadow:var(--shadow);transition:color .15s,border-color .15s,opacity .2s}
.nav-toggle:hover{color:var(--accent);border-color:var(--accent)}
.nav-toggle.hide{opacity:0;pointer-events:none}
.site-nav-mask{position:fixed;inset:0;background:rgba(15,18,25,.28);opacity:0;pointer-events:none;transition:opacity .25s;z-index:58}
.site-nav-mask.show{opacity:1;pointer-events:auto}
.site-nav{position:fixed;left:0;top:0;bottom:0;width:272px;max-width:85vw;background:var(--card);border-right:1px solid var(--line);z-index:59;transform:translateX(-105%);transition:transform .25s ease;display:flex;flex-direction:column}
.site-nav.open{transform:none;box-shadow:0 0 32px rgba(0,0,0,.14)}
.site-nav-head{padding:16px 20px 12px;font-size:14px;font-weight:600;color:var(--ink);border-bottom:1px solid var(--line)}
.site-nav-body{flex:1;overflow-y:auto;padding:10px 12px 24px}
.site-nav ul{list-style:none;padding-left:0;margin:0}
.site-nav ul ul{padding-left:14px;margin-left:8px;border-left:1px solid var(--line)}
.site-nav a{display:block;padding:6px 10px;border-radius:6px;color:var(--ink-2);text-decoration:none;font-size:13.5px;line-height:1.5}
.site-nav a:hover{background:var(--panel);color:var(--accent)}
.site-nav a.active{background:var(--accent-soft);color:var(--accent);font-weight:600}
.nav-dir-name{padding:6px 10px;font-size:12.5px;font-weight:600;color:var(--ink-3);cursor:pointer;user-select:none;letter-spacing:.5px}
.nav-dir-name::before{content:"▾";display:inline-block;margin-right:6px;font-size:10px;transition:transform .15s}
.nav-dir.collapsed>.nav-dir-name::before{transform:rotate(-90deg)}
.nav-dir.collapsed>ul{display:none}
@media (max-width:1180px){.layout{grid-template-columns:1fr;padding:32px 20px 80px}main{grid-column:auto;justify-self:center;width:100%;max-width:920px}.toc{display:none}h1.doc-title{font-size:27px}}
"""

SCROLLSPY_JS = """
const links=document.querySelectorAll('.toc a');
const sections=[...links].map(a=>document.querySelector(a.getAttribute('href')));
function onScroll(){let c=0;sections.forEach((s,i)=>{if(s.getBoundingClientRect().top<=120)c=i});
links.forEach((a,i)=>a.classList.toggle('active',i===c))}
document.addEventListener('scroll',onScroll,{passive:true});onScroll();
"""

# 尽早应用用户上次选择的深浅模式，避免页面闪烁（放在 <head> 中）
EARLY_MODE_JS = """
try{const m=localStorage.getItem('md2doc-mode');if(m)document.documentElement.dataset.mode=m}catch(e){}
"""

# 右下角悬浮按钮：深浅模式切换 + 回到顶部
FAB_HTML = """
<div class="fab-group">
  <button class="fab" id="toTop" title="回到顶部" aria-label="回到顶部">&#8593;</button>
  <button class="fab" id="modeToggle" title="切换深浅模式" aria-label="切换深浅模式"></button>
</div>
"""

WIDGET_JS = """
const docRoot=document.documentElement;
const modeBtn=document.getElementById('modeToggle');
function syncModeBtn(){const d=docRoot.dataset.mode==='dark';modeBtn.textContent=d?'\\u2600':'\\u263E';modeBtn.title=d?'切换为浅色模式':'切换为深色模式'}
modeBtn.addEventListener('click',()=>{const m=docRoot.dataset.mode==='dark'?'light':'dark';docRoot.dataset.mode=m;try{localStorage.setItem('md2doc-mode',m)}catch(e){}syncModeBtn()});
syncModeBtn();
const toTopBtn=document.getElementById('toTop');
toTopBtn.addEventListener('click',()=>window.scrollTo({top:0,behavior:'smooth'}));
function onFabScroll(){toTopBtn.classList.toggle('show',window.scrollY>400)}
document.addEventListener('scroll',onFabScroll,{passive:true});onFabScroll();
"""

# 左上角「文档目录」按钮 + 左侧悬浮 sidebar（默认收起，悬浮不挤压正文）
NAV_HTML = """
<button class="nav-toggle" id="navToggle" title="展开 / 收起文档目录" aria-label="展开 / 收起文档目录" aria-expanded="false">&#9776;</button>
<div class="site-nav-mask" id="navMask"></div>
<aside class="site-nav" id="siteNav" aria-label="文档目录">
  <div class="site-nav-head">文档目录</div>
  <div class="site-nav-body"></div>
</aside>
"""

# sidebar 运行时：从 window.MD2DOC_NAV（nav.js / nav.manual.js 提供）构建文档树，
# 链接基于 window.MD2DOC_BASE（各页注入的 ../ 前缀）解析，file:// 直开可用
NAV_JS = """
(function(){
var nav=window.MD2DOC_NAV||[];
var base=window.MD2DOC_BASE||'';
var toggle=document.getElementById('navToggle');
var aside=document.getElementById('siteNav');
var mask=document.getElementById('navMask');
if(!toggle||!aside||!mask)return;
function setOpen(o){aside.classList.toggle('open',o);mask.classList.toggle('show',o);toggle.classList.toggle('hide',o);toggle.setAttribute('aria-expanded',o?'true':'false')}
toggle.addEventListener('click',function(){setOpen(!aside.classList.contains('open'))});
mask.addEventListener('click',function(){setOpen(false)});
document.addEventListener('keydown',function(e){if(e.key==='Escape')setOpen(false)});
function buildList(items){
var ul=document.createElement('ul');
items.forEach(function(it){
var li=document.createElement('li');
if(it.type==='dir'){
li.className='nav-dir';
var dn=document.createElement('div');
dn.className='nav-dir-name';dn.textContent=it.name;
dn.addEventListener('click',function(){li.classList.toggle('collapsed')});
li.appendChild(dn);
li.appendChild(buildList(it.children||[]));
}else{
var a=document.createElement('a');
a.href=base+it.path;a.textContent=it.name;a.title=it.path;
try{if(new URL(a.href,location.href).href===location.href)a.classList.add('active')}catch(e){}
li.appendChild(a);
}
ul.appendChild(li);
});
return ul;
}
var body=aside.querySelector('.site-nav-body');
if(body)body.appendChild(buildList(nav));
})();
"""

NAV_JS_HEADER = (
    "// 文档目录数据：由 md2doc.py 依据文件结构自动生成，每次转换都会覆盖本文件。\n"
    "// 需要手动排序时：复制本文件为 nav.manual.js 并调整顺序；nav.manual.js 不会被覆盖，存在时优先生效。\n"
)


def nav_snippet(base: str, manual: bool) -> str:
    """注入各页的 sidebar 脚本：base 为到输出根目录的 ../ 前缀。"""
    tags = f"<script>window.MD2DOC_BASE={json.dumps(base)};</script>\n"
    tags += f'<script src="{base}nav.js"></script>\n'
    if manual:
        tags += f'<script src="{base}nav.manual.js"></script>\n'
    tags += f"<script>{NAV_JS}</script>"
    return tags


def build_nav_tree(entries):
    """按文件结构把 {根相对 md 路径: 文档标题} 组织为嵌套目录树（同层按名称排序）。"""
    root = {"dirs": {}, "docs": []}
    for rel, title in sorted(entries.items(), key=lambda kv: kv[0].as_posix()):
        node = root
        for part in rel.parent.parts:
            node = node["dirs"].setdefault(part, {"dirs": {}, "docs": []})
        node["docs"].append({
            "type": "doc",
            "name": title,
            "path": rel.with_suffix(".html").as_posix(),
        })

    def flatten(node):
        items = [
            {"type": "dir", "name": name, "children": flatten(child)}
            for name, child in node["dirs"].items()
        ]
        items.extend(node["docs"])
        items.sort(key=lambda it: it["name"].lower())
        return items

    return flatten(root)


def write_nav_js(out_dir: Path, tree):
    text = NAV_JS_HEADER + "window.MD2DOC_NAV = " + json.dumps(
        tree, ensure_ascii=False, indent=2
    ) + ";\n"
    (out_dir / "nav.js").write_text(text, encoding="utf-8")
    print(f"OK: {out_dir / 'nav.js'}")

START_CSS_EXTRA = """
body{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:40px 20px}
.entry{max-width:720px;width:100%}
.btn{display:inline-flex;align-items:center;gap:10px;background:var(--accent);color:#fff;font-size:16px;font-weight:600;padding:13px 34px;border-radius:8px;text-decoration:none;transition:background .15s}
.btn:hover{background:var(--accent-hover)}
"""


def badges_html(label, version, audience):
    out = [f'<span class="badge primary">{html.escape(label)}</span>']
    if version:
        out.append(f'<span class="badge plain">{html.escape(version)}</span>')
    if audience:
        out.append(f'<span class="badge plain">面向：{html.escape(audience)}</span>')
    return '<div class="badges">' + "".join(out) + "</div>"


def build_index(title, intro_blocks, sections, args, nav_base="", nav_manual=False):
    toc_parts = []
    for i, (t, _) in enumerate(sections):
        cls = ' class="active"' if i == 0 else ""
        toc_parts.append(f'<a href="#sec-{i+1}"{cls}>{i+1:02d} {html.escape(t)}</a>')
    toc = "".join(toc_parts)
    body_secs = ""
    for i, (t, blocks) in enumerate(sections):
        body_secs += (
            f'<section id="sec-{i+1}"><div class="sec-head">'
            f'<span class="sec-no">{i+1:02d}</span><h2>{html.escape(t)}</h2></div>'
            f'<div class="card">{render_blocks(blocks)}</div></section>'
        )
    meta = [f"<span>更新日期：{html.escape(args.date)}</span>"]
    if args.related:
        meta.append(f"<span>关联页面：{html.escape(args.related)}</span>")
    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="{args.theme}" data-mode="{args.mode}">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(title)} · {html.escape(args.label)}</title>
<style>{CSS}</style>
<script>{EARLY_MODE_JS}</script>
</head>
<body>
{NAV_HTML}
<div class="layout">
  <main>
    {badges_html(args.label, args.version, args.audience)}
    <h1 class="doc-title">{html.escape(title)}</h1>
    <div class="doc-intro">{render_blocks(intro_blocks)}</div>
    <div class="doc-meta">{"".join(meta)}</div>
    {body_secs}
  </main>
  <nav class="toc"><div class="toc-title">目录</div>{toc}</nav>
</div>
{FAB_HTML}
{nav_snippet(nav_base, nav_manual)}
<script>{SCROLLSPY_JS}{WIDGET_JS}</script>
</body>
</html>
"""


def build_start(title, intro_text, sections, args, nav_base="", nav_manual=False):
    overview = "".join(f"<li>{html.escape(t)}</li>" for t, _ in sections)
    meta = [f"<span>更新日期：{html.escape(args.date)}</span>"]
    if args.related:
        meta.append(f"<span>关联页面：{html.escape(args.related)}</span>")
    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="{args.theme}" data-mode="{args.mode}">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(title)} · 入口</title>
<style>{CSS}{START_CSS_EXTRA}</style>
<script>{EARLY_MODE_JS}</script>
</head>
<body>
{NAV_HTML}
<div class="entry">
  {badges_html(args.label, args.version, args.audience)}
  <h1 class="doc-title">{html.escape(title)}</h1>
  <p class="doc-intro">{inline(intro_text)}</p>
  <div class="doc-meta">{"".join(meta)}</div>
  <div class="card" style="margin:28px 0"><div class="toc-title">内容概览</div><ol>{overview}</ol></div>
  <a class="btn" href="./index.html">进入文档 →</a>
</div>
{FAB_HTML}
{nav_snippet(nav_base, nav_manual)}
<script>{WIDGET_JS}</script>
</body>
</html>
"""

# ---------------------------------------------------------------- 主流程

def convert_file(md_path: Path, out_html: Path, root: Path, args, single_file: bool):
    """转换单个 Markdown 文件，返回 (title, intro_text, sections)。"""
    md = md_path.read_text(encoding="utf-8")
    blocks = parse_blocks(md)

    title, intro_blocks, sections = (args.title if single_file else None), [], []
    cur = None  # 当前 section 的 [title, blocks]
    for kind, body in blocks:
        if kind == "h1" and title is None:
            title = re.sub(r"[*`]", "", body)
        elif kind == "h2":
            cur = [re.sub(r"[*`]", "", body), []]
            sections.append(cur)
        elif cur is None:
            intro_blocks.append((kind, body))
        else:
            cur[1].append((kind, body))
    title = title or md_path.stem

    # 导语中的段落合并为纯文本供 start.html 使用
    intro_text = " ".join(b for k, b in intro_blocks if k == "p")
    intro_text = re.sub(r"[*`]", "", intro_text)

    CTX.prompt_idx = 0
    CTX.refs = {}
    CTX.missing = {}
    CTX.assets = set()
    CTX.single_file = single_file
    CTX.root = root
    CTX.cur_dir = md_path.parent.relative_to(root)
    CTX.cur_file = md_path
    old_prompts = (
        extract_old_prompts(out_html.read_text(encoding="utf-8"))
        if out_html.exists()
        else []
    )
    CTX.prompt_plan = plan_prompts(
        collect_prompt_descs(intro_blocks, sections), old_prompts
    )

    # 预渲染一遍，收集正文中的 .md 引用（按目标去重）与本地资源
    render_blocks(intro_blocks)
    for _, blks in sections:
        render_blocks(blks)
    if CTX.refs:
        lis = "".join(
            f'<li><a href="{html.escape(url, quote=True)}">'
            f"{html.escape(doc_title(src) or joined)}</a>"
            f'<span class="ref-path">{html.escape(joined)}</span></li>'
            for joined, (url, src) in CTX.refs.items()
        )
        sections.append(["引用文档", [("raw", f'<ul class="refs">{lis}</ul>')]])

    CTX.prompt_idx = 0  # 预渲染已消耗一遍 plan，正式渲染重新计数
    nav_base = "" if single_file else "../" * len(CTX.cur_dir.parts)
    out_html.write_text(
        build_index(title, intro_blocks, sections, args, nav_base, CTX.nav_manual),
        encoding="utf-8",
    )

    # 单文件模式：把引用到的本地资源复制进输出目录（镜像相对结构）
    for a in sorted(CTX.assets):
        dest = out_html.parent / a
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / a, dest)

    print(f"OK: {out_html}")
    for i, (pid, desc, status, _, _) in enumerate(CTX.prompt_plan):
        print(f"prompt #{i+1} ({pid}) [{PROMPT_STATUS_LABEL[status]}]: {desc}")
    for url, reason in CTX.missing.items():
        print(f"warn [{md_path.name}]: {reason}: {url}")
    return title, intro_text, sections


def main():
    ap = argparse.ArgumentParser(description="Markdown → 带样式 HTML 文档（index.html + start.html）")
    ap.add_argument("input", help="输入 Markdown 文件，或包含多篇文档的目录（目录模式递归转换并镜像目录结构）")
    ap.add_argument("-o", "--output", default="output", help="输出目录（默认 output/）")
    ap.add_argument("--title", help="文档标题（默认取第一个 # 标题；仅单文件模式生效）")
    ap.add_argument("--label", default="需求说明", help="左上角主标签（默认：需求说明）")
    ap.add_argument("--version", default="v1.0", help="版本标签（默认 v1.0，传空串去掉）")
    ap.add_argument("--audience", default="", help="面向读者，如「CRM 研发 / 小程序研发」")
    ap.add_argument("--related", default="", help="关联页面说明")
    ap.add_argument("--date", default=datetime.date.today().isoformat(), help="更新日期（默认今天）")
    ap.add_argument("--theme", default="blue", choices=["blue", "green", "orange", "purple"],
                    help="主题色：blue 蓝（默认）/ green 浅绿 / orange 浅橙 / purple 浅紫")
    ap.add_argument("--mode", default="light", choices=["light", "dark"],
                    help="默认显示模式：light 浅色（默认）/ dark 深色；页面右下角可切换")
    ap.add_argument("--no-start", action="store_true", help="只生成 index.html")
    args = ap.parse_args()

    in_path = Path(args.input)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    CTX.nav_manual = (out / "nav.manual.js").exists()

    if not in_path.is_dir():
        root = in_path.parent
        title, intro_text, sections = convert_file(
            in_path, out / "index.html", root, args, single_file=True
        )
        write_nav_js(out, [{"type": "doc", "name": title, "path": "index.html"}])
        if not args.no_start:
            (out / "start.html").write_text(
                build_start(title, intro_text, sections, args, "", CTX.nav_manual),
                encoding="utf-8",
            )
        if CTX.nav_manual:
            print("提示：检测到 nav.manual.js，侧边目录以手动排序为准（nav.js 仅作最新结构参考）")
        return 0

    # 目录模式：递归转换所有 md，静态资源镜像复制，相对路径在输出中原样成立
    root = in_path
    out_res = out.resolve()

    def in_output(p: Path) -> bool:
        try:
            p.resolve().relative_to(out_res)
            return True
        except ValueError:
            return False

    def visible(rel: Path) -> bool:
        return not any(part.startswith(".") for part in rel.parts)

    md_files = sorted(
        p for p in root.rglob("*.md")
        if p.is_file() and visible(p.relative_to(root)) and not in_output(p)
    )
    if not md_files:
        print(f"错误：{root} 下未找到 Markdown 文件", file=sys.stderr)
        return 1

    for f in sorted(root.rglob("*")):
        if not f.is_file() or f.suffix.lower() == ".md" or in_output(f):
            continue
        rel = f.relative_to(root)
        if not visible(rel):
            continue
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dest)

    start_data = None
    nav_entries = {}
    for mdf in md_files:
        rel = mdf.relative_to(root)
        out_html = out / rel.parent / (rel.stem + ".html")
        out_html.parent.mkdir(parents=True, exist_ok=True)
        data = convert_file(mdf, out_html, root, args, single_file=False)
        nav_entries[rel] = data[0]
        if rel == Path("index.md"):
            start_data = data
    write_nav_js(out, build_nav_tree(nav_entries))
    if start_data and not args.no_start:
        CTX.cur_dir = Path(".")
        (out / "start.html").write_text(
            build_start(start_data[0], start_data[1], start_data[2], args, "", CTX.nav_manual),
            encoding="utf-8",
        )
        print(f"OK: {out / 'start.html'}")
    if CTX.nav_manual:
        print("提示：检测到 nav.manual.js，侧边目录以手动排序为准（nav.js 仅作最新结构参考）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
