#!/usr/bin/env python3
"""把 README.md 渲染成一个自包含的 README.html（项目根目录）。

为什么要有这个脚本（而不是手写一份 HTML）：
  README 有 800+ 行，手写的 HTML 副本一定会跟 markdown 漂移。这里只做「渲染 + 套模板」，
  README 改了重跑一次即可，标题层级、代码块、表格全部来自原文。

依赖：markdown-it-py（项目 venv 里已有）；没有则退回系统 `markdown` 包。

用法：
    .venv/bin/python scripts/build_readme_html.py
    # 产物：<repo>/README.html
"""

from __future__ import annotations

import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "README.md"
OUT = ROOT / "README.html"


# ---------------------------------------------------------------- markdown
def render_markdown(text: str) -> str:
    try:
        from markdown_it import MarkdownIt

        md = MarkdownIt("commonmark", {"html": True, "linkify": False})
        for rule in ("table", "strikethrough"):
            try:
                md.enable(rule)
            except Exception:  # noqa: BLE001 - 规则不存在就算了
                pass
        return md.render(text)
    except ImportError:
        import markdown  # type: ignore

        return markdown.markdown(
            text, extensions=["tables", "fenced_code", "sane_lists"]
        )


def slug(text: str) -> str:
    """标题 → 锚点 id：保留中英文数字，其余折成 -。"""
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "-", text.strip().lower())
    return s.strip("-") or "section"


def build_toc(body: str) -> tuple[str, str]:
    """给 h2 加 id，同时产出侧边栏目录。"""
    items: list[str] = []

    def add_id(match: re.Match[str]) -> str:
        level, attrs, text = match.group(1), match.group(2), match.group(3)
        plain = re.sub(r"<[^>]+>", "", text)
        anchor = slug(plain)
        if level == "2":
            items.append(
                f'<li><a href="#{anchor}"><span class="toc-dot"></span>{html.escape(plain)}</a></li>'
            )
        return f'<h{level}{attrs} id="{anchor}">{text}</h{level}>'

    body = re.sub(r"<h([1-3])([^>]*)>(.*?)</h\1>", add_id, body, flags=re.S)
    return body, "\n".join(items)


# ---------------------------------------------------------------- 模板
CSS = """
:root{
  --bg:#f6f8fb; --panel:#ffffff; --ink:#16202f; --muted:#5b6b82;
  --line:#e3e8f0; --accent:#2f6bff; --accent-soft:#eaf0ff;
  --code-bg:#0f172a; --code-ink:#e6edf7; --ok:#12a150; --warn:#b45309;
  --radius:14px; --maxw:1180px;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{
  margin:0;background:var(--bg);color:var(--ink);
  font:16px/1.75 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased;
}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}

/* ---------- hero ---------- */
.hero{
  background:radial-gradient(1200px 400px at 20% -10%,#1d3a7a 0%,transparent 60%),
             linear-gradient(135deg,#0b1220 0%,#111c33 55%,#0d1729 100%);
  color:#eaf1ff;padding:56px 28px 44px;
}
.hero-in{max-width:var(--maxw);margin:0 auto;display:flex;gap:36px;align-items:flex-start;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:14px}
.bars{display:flex;gap:4px;align-items:flex-end;height:34px}
.bars i{display:block;width:7px;border-radius:3px;background:linear-gradient(180deg,#6ea8ff,#2f6bff)}
.bars i:nth-child(1){height:18px;opacity:.75}
.bars i:nth-child(2){height:34px}
.bars i:nth-child(3){height:25px;opacity:.9}
.hero h1{margin:0;font-size:30px;letter-spacing:-.4px}
.hero .ver{
  font:600 12px/1 ui-monospace,SFMono-Regular,Menlo,monospace;
  background:rgba(110,168,255,.16);color:#9fc2ff;border:1px solid rgba(110,168,255,.35);
  padding:5px 9px;border-radius:999px;margin-left:4px;vertical-align:middle;
}
.hero p.lead{margin:14px 0 0;color:#a9bcd8;max-width:640px}
.stats{display:flex;gap:14px;flex-wrap:wrap;margin-top:26px}
.stat{
  background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.1);
  border-radius:12px;padding:12px 16px;min-width:132px;
}
.stat b{display:block;font-size:20px;letter-spacing:-.3px}
.stat span{font-size:12px;color:#93a7c4}

/* ---------- layout ---------- */
.shell{max-width:var(--maxw);margin:0 auto;display:grid;grid-template-columns:262px 1fr;gap:34px;padding:34px 28px 80px}
@media (max-width:920px){.shell{grid-template-columns:1fr;padding:22px 16px 60px}.sidebar{position:static!important;max-height:none!important}}

.sidebar{position:sticky;top:22px;align-self:start;max-height:calc(100vh - 44px);overflow:auto}
.sidebar h2{
  font-size:11px;letter-spacing:.14em;text-transform:uppercase;color:var(--muted);
  margin:0 0 10px;font-weight:700;
}
.sidebar ul{list-style:none;margin:0;padding:0;border-left:2px solid var(--line)}
.sidebar li a{
  display:flex;gap:8px;align-items:center;padding:6px 12px;font-size:13.5px;color:#42536b;
  border-left:2px solid transparent;margin-left:-2px;line-height:1.45;
}
.sidebar li a:hover{color:var(--accent);background:var(--accent-soft);text-decoration:none}
.sidebar li a.active{color:var(--accent);border-left-color:var(--accent);background:var(--accent-soft);font-weight:600}
.toc-dot{width:5px;height:5px;border-radius:50%;background:#c3cfe2;flex:none}

.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:30px 34px}
@media (max-width:640px){.card{padding:20px 18px;border-radius:12px}}

/* ---------- typography ---------- */
.card h1{font-size:26px;margin:.2em 0 .6em;letter-spacing:-.3px}
.card h2{
  font-size:21px;margin:2.1em 0 .7em;padding-bottom:.42em;border-bottom:1px solid var(--line);
  letter-spacing:-.2px;scroll-margin-top:20px;
}
.card h2:first-of-type{margin-top:.8em}
.card h3{font-size:16.5px;margin:1.7em 0 .5em;scroll-margin-top:20px}
.card p{margin:.75em 0}
.card ul,.card ol{padding-left:1.35em;margin:.7em 0}
.card li{margin:.3em 0}
.card blockquote{
  margin:1.1em 0;padding:12px 16px;border-left:3px solid var(--accent);
  background:var(--accent-soft);border-radius:0 10px 10px 0;color:#2b3d57;
}
.card blockquote p{margin:.25em 0}
.card hr{border:0;border-top:1px solid var(--line);margin:2.2em 0}

/* ---------- code ---------- */
code{
  font:13.5px/1.55 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  background:#eef2f9;color:#1f3350;padding:.15em .42em;border-radius:6px;
  border:1px solid #e2e8f2;word-break:break-word;
}
pre{
  background:var(--code-bg);color:var(--code-ink);border-radius:12px;
  padding:16px 18px;overflow:auto;margin:1.1em 0;border:1px solid #1c2942;
  box-shadow:0 6px 20px rgba(15,23,42,.14);
}
pre code{background:none;border:0;color:inherit;padding:0;font-size:13px;white-space:pre}

/* ---------- table ---------- */
table{border-collapse:collapse;width:100%;margin:1.2em 0;font-size:14px;display:block;overflow:auto}
th,td{border:1px solid var(--line);padding:9px 12px;text-align:left;vertical-align:top}
th{background:#f2f6fd;font-weight:600;white-space:nowrap}
tbody tr:nth-child(even){background:#fbfcfe}

/* ---------- 数据模型图 ---------- */
.model{margin:8px 0 26px;padding:22px;border:1px dashed #cfdbee;border-radius:12px;background:linear-gradient(180deg,#fbfdff,#f4f8ff)}
.model .row{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin:6px 0}
.node{padding:10px 16px;border-radius:10px;background:#fff;border:1px solid #cfdbee;font-weight:600;font-size:14px;box-shadow:0 1px 2px rgba(16,32,64,.04)}
.node.t{border-color:#9db9ff;background:#eef4ff;color:#1d4ed8}
.node.e{border-color:#b7e4c7;background:#eefbf3;color:#12784a}
.node.s{border-color:#f3d5a5;background:#fff8ec;color:#8a5a12}
.arrow{color:#93a7c4;font-size:18px}
.model small{display:block;color:var(--muted);margin-top:10px;font-size:12.5px}

/* ---------- misc ---------- */
.top{position:fixed;right:22px;bottom:22px;width:42px;height:42px;border-radius:50%;
  background:#fff;border:1px solid var(--line);box-shadow:0 6px 18px rgba(16,32,64,.12);
  display:grid;place-items:center;color:var(--accent);cursor:pointer;font-size:16px}
footer{max-width:var(--maxw);margin:0 auto;padding:0 28px 40px;color:var(--muted);font-size:12.5px}
@media print{.sidebar,.top{display:none}.shell{grid-template-columns:1fr;padding:0}.card{border:0}body{background:#fff}}
"""

JS = """
(function(){
  const links = Array.from(document.querySelectorAll('.sidebar a'));
  const heads = links.map(a => document.getElementById(a.getAttribute('href').slice(1))).filter(Boolean);
  const setActive = () => {
    let cur = heads[0];
    for (const h of heads) { if (h.getBoundingClientRect().top <= 120) cur = h; }
    links.forEach(a => a.classList.toggle('active', cur && a.getAttribute('href') === '#' + cur.id));
  };
  document.addEventListener('scroll', setActive, {passive:true});
  setActive();
  const btn = document.querySelector('.top');
  btn.addEventListener('click', () => window.scrollTo({top:0, behavior:'smooth'}));
})();
"""

HERO = """
<header class="hero">
  <div class="hero-in">
    <div style="flex:1;min-width:280px">
      <div class="brand">
        <div class="bars"><i></i><i></i><i></i></div>
        <h1>ops-agent <span class="ver">v0.1.2</span></h1>
      </div>
      <p class="lead">
        AI 运维排查平台：连上客户的服务器，按白名单执行只读命令、收集证据、生成可追溯的报告。
        两种形态——运维电脑上单机装一套，或客户内网 Docker 部署一套。
      </p>
      <div class="stats">
        <div class="stat"><b>17</b><span>张表（含向量表）</span></div>
        <div class="stat"><b>2</b><span>种部署形态</span></div>
        <div class="stat"><b>3</b><span>层安全：白名单 / 审批 / 脱敏</span></div>
        <div class="stat"><b>1478</b><span>条测试通过</span></div>
      </div>
    </div>
  </div>
</header>
"""

MODEL = """
<div class="model">
  <div class="row">
    <span class="node t">租户</span><span class="arrow">→</span>
    <span class="node e">环境</span><span class="arrow">→</span>
    <span class="node s">服务器</span>
  </div>
  <div class="row" style="font-size:13px;color:#42536b">
    <span>客户公司 · 顶栏切换，整个空间跟着换</span>
    <span style="color:#c3cfe2">|</span>
    <span>生产 / 测试 / CRM / ERP · 用户自己建，系统不代建</span>
    <span style="color:#c3cfe2">|</span>
    <span>必须先有环境才能加机器</span>
  </div>
  <small>一次排查只能选同一环境里的机器；老库升级不造默认环境，历史机器归「未分组」等你归位。</small>
</div>
"""


def main() -> int:
    if not SRC.is_file():
        print(f"找不到 {SRC}", file=sys.stderr)
        return 1
    text = SRC.read_text(encoding="utf-8")
    body = render_markdown(text)
    body, toc = build_toc(body)

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ops-agent · 项目说明</title>
<style>{CSS}</style>
</head>
<body>
{HERO}
<div class="shell">
  <nav class="sidebar">
    <h2>目录</h2>
    <ul>
{toc}
    </ul>
  </nav>
  <main class="card">
{MODEL}
{body}
  </main>
</div>
<div class="top" title="回到顶部">↑</div>
<footer>由 scripts/build_readme_html.py 从 README.md 生成 · 改了 README 请重跑一次</footer>
<script>{JS}</script>
</body>
</html>
"""
    OUT.write_text(doc, encoding="utf-8")
    print(f"已生成 {OUT}  ({len(doc):,} 字符, 目录 {toc.count('<li>')} 项)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
