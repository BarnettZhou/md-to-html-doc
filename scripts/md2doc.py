#!/usr/bin/env python3
"""md2doc - 将 Markdown 文档转换为带排版样式的 HTML（index.html + start.html）。

零依赖，仅使用 Python 标准库。支持的 Markdown 子集：
  # / ## / ### 标题、段落、**加粗**、`行内代码`、[链接](url)、
  有序/无序列表（支持一级嵌套）、管道表格、> 引用块、``` 代码围栏、--- 分隔线。

渲染规则：
  - 第一个 # 作为文档标题，其后的段落作为导语；
  - 每个 ## 生成一个编号章节（01、02…），### 为章节内小节；
  - > 引用块渲染为提示条，支持类型标注：> [default] 蓝色（默认，可省略标注）、
    > [error] 红色（重点阅读）、> [warn] 橙色（需要注意）、> [info] 深灰（正常阅读）；
    若引用块内含 → 开头的行，渲染为流程框；
  - ```flow 围栏渲染为流程框（首行非 → 行作为流程标题）；未声明 flow 的普通
    围栏一律渲染为预格式化代码块；
  - ```prompt 围栏不渲染原文，输出带 <!-- prompt:N:start/end --> 注释标记的块，
    由 agent 生成内容后填充；重新生成时按序号与旧文件比对：prompt 未变更则
    保留已生成内容，已变更则保留旧内容并加变更横幅，新增则输出占位槽；
    每个 prompt 块的处理状态打印到 stdout（见 SKILL.md 工作流程）；
  - 自动生成右侧吸顶目录（scrollspy）与 start.html 入口页。
"""
import argparse
import datetime
import html
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------- 内联格式

def inline(text: str) -> str:
    s = html.escape(text, quote=False)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', s)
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

    块结构（标记与 meta 在 agent 替换内容时必须保留）：
      <!-- prompt:N:start -->
      <div class="prompt-meta" hidden data-prompt="..."></div>
      ...占位槽 / 已生成内容 / 变更横幅+旧内容...
      <!-- prompt:N:end -->
    重新生成时按 N 与旧文件比对：prompt 未变更则保留旧内容；
    已变更则保留旧内容并加变更横幅；新增则输出占位槽。
    """
    CTX.prompt_idx += 1
    idx = CTX.prompt_idx
    desc = " ".join(l.strip() for l in text.split("\n") if l.strip())
    meta = f'<div class="prompt-meta" hidden data-prompt="{html.escape(desc, quote=True)}"></div>'
    old = CTX.old_prompts.get(idx)
    if old and old[0] == desc:
        inner, status = old[1], "unchanged（保留已生成内容）"
    elif old:
        banner = (
            f'<div class="prompt-stale">prompt 已变更，待 agent 按差异更新图案。'
            f"旧：{inline(old[0])} ｜ 新：{inline(desc)}</div>"
        )
        inner, status = banner + old[1], "changed（保留旧图案，待 agent 更新）"
    else:
        inner = f'<div class="prompt-slot">待生成（agent 补齐）：{inline(desc)}</div>'
        status = "new（待 agent 生成）"
    CTX.prompt_status.append((idx, desc, status))
    return (
        f"<!-- prompt:{idx}:start -->\n{meta}\n{inner}\n<!-- prompt:{idx}:end -->"
    )


class _RenderCtx:
    prompt_idx = 0
    old_prompts = {}
    prompt_status = []


CTX = _RenderCtx()

PROMPT_BLOCK_RE = re.compile(
    r"<!-- prompt:(\d+):start -->(.*?)<!-- prompt:\1:end -->", re.S
)
PROMPT_META_RE = re.compile(
    r'<div class="prompt-meta"[^>]*data-prompt="([^"]*)"[^>]*></div>'
)


def extract_old_prompts(html_text):
    """从已有 index.html 中提取 prompt 块：序号 → (prompt 文本, 已生成内容)。"""
    out = {}
    for m in PROMPT_BLOCK_RE.finditer(html_text):
        inner = m.group(2)
        mm = PROMPT_META_RE.search(inner)
        prompt = html.unescape(mm.group(1)) if mm else ""
        content = PROMPT_META_RE.sub("", inner).strip()
        out[int(m.group(1))] = (prompt, content)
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
        }[kind](body)
        for kind, body in blocks
        if kind not in ("h1", "h2")
    )

# ---------------------------------------------------------------- 页面模板

CSS = """
:root{--bg:#f4f5f7;--card:#fff;--ink:#1f2329;--ink-2:#4e5566;--ink-3:#8a91a3;--blue:#2f6bff;--blue-soft:#eaf1ff;--line:#e8eaf0;--radius:12px}
*{margin:0;padding:0;box-sizing:border-box}
html{scroll-behavior:smooth}
body{background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei","Helvetica Neue",Arial,sans-serif;font-size:15px;line-height:1.8;-webkit-font-smoothing:antialiased}
.layout{max-width:1560px;margin:0 auto;padding:48px 32px 120px;display:grid;grid-template-columns:minmax(200px,1fr) minmax(0,920px) minmax(200px,1fr);column-gap:40px}
main{grid-column:2;min-width:0}
.badges{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:22px}
.badge{display:inline-block;padding:4px 14px;border-radius:6px;font-size:13px;line-height:1.6}
.badge.primary{background:var(--blue);color:#fff;font-weight:600}
.badge.plain{background:#fff;color:var(--ink-2);border:1px solid var(--line)}
h1.doc-title{font-size:34px;font-weight:700;letter-spacing:1px;margin-bottom:18px}
.doc-intro{color:var(--ink-2);max-width:760px;margin-bottom:18px}
.doc-intro strong{color:var(--ink)}
.doc-meta{color:var(--ink-3);font-size:13.5px;display:flex;gap:28px;flex-wrap:wrap;padding-bottom:28px;border-bottom:1px solid var(--line)}
section{margin-top:56px}
.sec-head{display:flex;align-items:center;gap:14px;margin-bottom:20px}
.sec-no{background:var(--blue-soft);color:var(--blue);font-weight:700;font-size:14px;padding:3px 10px;border-radius:6px;letter-spacing:1px}
.sec-head h2{font-size:24px;font-weight:700;letter-spacing:1px}
.card{background:var(--card);border-radius:var(--radius);padding:28px 32px;box-shadow:0 1px 3px rgba(31,35,41,.05)}
.card h3{font-size:17px;font-weight:700;margin:26px 0 12px}
.card h3:first-child{margin-top:0}
.card h4{font-size:15px;font-weight:700;margin:18px 0 8px}
.card p{color:var(--ink-2);margin:10px 0}
.card p strong,.card li strong{color:var(--ink)}
.card ol,.card ul{padding-left:22px;color:var(--ink-2);margin:10px 0}
.card li{margin:6px 0}
.card li>ul,.card li>ol{margin:4px 0}
code{font-family:"SF Mono",Menlo,Consolas,monospace;font-size:.88em;background:var(--blue-soft);color:var(--blue);padding:2px 8px;border-radius:5px;white-space:nowrap}
pre{background:#f8f9fc;border:1px solid var(--line);border-radius:8px;padding:14px 18px;overflow-x:auto;font-family:"SF Mono",Menlo,Consolas,monospace;font-size:13px;line-height:1.7;margin:14px 0;white-space:pre-wrap}
.note{border-left:3px solid var(--blue);background:#f7faff;border-radius:0 8px 8px 0;padding:12px 18px;color:var(--ink-2);margin:14px 0}
.note strong{color:var(--ink)}
.note.error{border-left-color:#d93026;background:#fef1f0}
.note.warn{border-left-color:#e8912d;background:#fff7ec}
.note.info{border-left-color:#8a91a3;background:#f2f3f5}
.prompt-slot{border:1.5px dashed #c9a63d;background:#fffdf5;color:#8a6d1f;border-radius:10px;padding:14px 18px;margin:14px 0;font-size:13.5px}
.prompt-stale{border:1.5px dashed #e8912d;background:#fff7ec;color:#8a5a12;border-radius:10px;padding:10px 16px;margin:14px 0 12px;font-size:13px}
.flow{border:1.5px dashed #d4d9e4;border-radius:10px;padding:18px 22px;margin:14px 0}
.flow .flow-title{font-weight:700;margin-bottom:10px}
.flow .step{display:flex;gap:10px;color:var(--ink-2);padding:3px 0}
.flow .step .arrow{color:var(--blue);font-weight:700;flex:none}
.tbl-wrap{overflow-x:auto;margin:14px 0;border:1px solid var(--line);border-radius:10px}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:11px 16px;border-bottom:1px solid var(--line);vertical-align:top}
th{background:#f8f9fc;color:var(--ink);font-weight:600;white-space:nowrap}
tr:last-child td{border-bottom:none}
td{color:var(--ink-2)}
td:first-child{white-space:nowrap;color:var(--ink)}
.toc{position:sticky;top:48px;align-self:start;grid-column:3;justify-self:start;width:200px;max-width:100%}
.toc-title{font-size:14px;color:var(--ink);font-weight:600;margin-bottom:14px}
.toc a{display:block;padding:7px 0 7px 16px;color:var(--ink-2);text-decoration:none;font-size:14px;border-left:2px solid var(--line);transition:color .15s,border-color .15s}
.toc a:hover{color:var(--blue)}
.toc a.active{color:var(--blue);border-left-color:var(--blue);font-weight:600}
hr{border:none;border-top:1px solid var(--line);margin:18px 0}
@media (max-width:1180px){.layout{grid-template-columns:1fr;padding:32px 20px 80px}main{grid-column:auto;justify-self:center;width:100%;max-width:920px}.toc{display:none}h1.doc-title{font-size:27px}}
"""

SCROLLSPY_JS = """
const links=document.querySelectorAll('.toc a');
const sections=[...links].map(a=>document.querySelector(a.getAttribute('href')));
function onScroll(){let c=0;sections.forEach((s,i)=>{if(s.getBoundingClientRect().top<=120)c=i});
links.forEach((a,i)=>a.classList.toggle('active',i===c))}
document.addEventListener('scroll',onScroll,{passive:true});onScroll();
"""

START_CSS_EXTRA = """
body{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:40px 20px}
.entry{max-width:720px;width:100%}
.btn{display:inline-flex;align-items:center;gap:10px;background:var(--blue);color:#fff;font-size:16px;font-weight:600;padding:13px 34px;border-radius:8px;text-decoration:none;transition:background .15s}
.btn:hover{background:#2258d6}
"""


def badges_html(label, version, audience):
    out = [f'<span class="badge primary">{html.escape(label)}</span>']
    if version:
        out.append(f'<span class="badge plain">{html.escape(version)}</span>')
    if audience:
        out.append(f'<span class="badge plain">面向：{html.escape(audience)}</span>')
    return '<div class="badges">' + "".join(out) + "</div>"


def build_index(title, intro_blocks, sections, args):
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
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(title)} · {html.escape(args.label)}</title>
<style>{CSS}</style>
</head>
<body>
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
<script>{SCROLLSPY_JS}</script>
</body>
</html>
"""


def build_start(title, intro_text, sections, args):
    overview = "".join(f"<li>{html.escape(t)}</li>" for t, _ in sections)
    meta = [f"<span>更新日期：{html.escape(args.date)}</span>"]
    if args.related:
        meta.append(f"<span>关联页面：{html.escape(args.related)}</span>")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(title)} · 入口</title>
<style>{CSS}{START_CSS_EXTRA}</style>
</head>
<body>
<div class="entry">
  {badges_html(args.label, args.version, args.audience)}
  <h1 class="doc-title">{html.escape(title)}</h1>
  <p class="doc-intro">{inline(intro_text)}</p>
  <div class="doc-meta">{"".join(meta)}</div>
  <div class="card" style="margin:28px 0"><div class="toc-title">内容概览</div><ol>{overview}</ol></div>
  <a class="btn" href="./index.html">进入文档 →</a>
</div>
</body>
</html>
"""

# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(description="Markdown → 带样式 HTML 文档（index.html + start.html）")
    ap.add_argument("input", help="输入 Markdown 文件路径")
    ap.add_argument("-o", "--output", default="output", help="输出目录（默认 output/）")
    ap.add_argument("--title", help="文档标题（默认取第一个 # 标题）")
    ap.add_argument("--label", default="需求说明", help="左上角主标签（默认：需求说明）")
    ap.add_argument("--version", default="v1.0", help="版本标签（默认 v1.0，传空串去掉）")
    ap.add_argument("--audience", default="", help="面向读者，如「CRM 研发 / 小程序研发」")
    ap.add_argument("--related", default="", help="关联页面说明")
    ap.add_argument("--date", default=datetime.date.today().isoformat(), help="更新日期（默认今天）")
    ap.add_argument("--no-start", action="store_true", help="只生成 index.html")
    args = ap.parse_args()

    md = Path(args.input).read_text(encoding="utf-8")
    blocks = parse_blocks(md)

    title, intro_blocks, sections = args.title, [], []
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
    title = title or Path(args.input).stem

    # 导语中的段落合并为纯文本供 start.html 使用
    intro_text = " ".join(b for k, b in intro_blocks if k == "p")
    intro_text = re.sub(r"[*`]", "", intro_text)

    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    index_path = out / "index.html"

    # 重新生成场景：读取旧 index.html 中的 prompt 块用于比对保留
    CTX.prompt_idx = 0
    CTX.prompt_status = []
    CTX.old_prompts = (
        extract_old_prompts(index_path.read_text(encoding="utf-8"))
        if index_path.exists()
        else {}
    )

    (index_path).write_text(
        build_index(title, intro_blocks, sections, args), encoding="utf-8"
    )
    if not args.no_start:
        (out / "start.html").write_text(
            build_start(title, intro_text, sections, args), encoding="utf-8"
        )
    print(f"OK: {index_path}" + ("" if args.no_start else f", {out/'start.html'}"))
    for idx, desc, status in CTX.prompt_status:
        print(f"prompt #{idx} [{status}]: {desc}")


if __name__ == "__main__":
    sys.exit(main())
