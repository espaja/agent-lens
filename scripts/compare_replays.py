"""Compare two local replay databases against a separate reference and regex rubric.

Reference JSON is a list of {title, points, note?}. Rubric JSON has one list
per topic and one pattern per point. Ampersands separate required regexes.
"""
import argparse
from html import escape
import json
from pathlib import Path
import re
import sqlite3


def read_runs(path):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        return db.execute("""
            SELECT id, topic, sources, messages, seed, output, finish FROM inputs
            JOIN runs ON id=case_id ORDER BY id,seed
        """).fetchall()


def match(pattern, value):
    return all(re.search(term, value, re.I) for term in pattern.split("&"))


def compare(reference, checks, arms):
    totals = [0, 0]
    stable = [0, 0]
    parts = []
    if len(reference) != len(checks) or not reference:
        raise ValueError("Reference and rubric must have matching topics")
    if not arms[0] or [r[:3] + r[4:5] for r in arms[0]] != [r[:3] + r[4:5] for r in arms[1]]:
        raise ValueError("Different evidence snapshots, topics or seeds")
    seeds = sorted({row[4] for row in arms[0]})
    if len(arms[0]) != len(seeds) * len(reference):
        raise ValueError("Incomplete runs")
    for i, (card, rubric) in enumerate(zip(reference, checks), 1):
        pair = [[r for r in arm if r[0] == i] for arm in arms]
        if any([r[4] for r in group] != seeds for group in pair):
            raise ValueError("Incomplete seed set")
        if len(card["points"]) != len(rubric) or not rubric:
            raise ValueError("Missing point checks")
        parts.append(f'<section id="c{i}"><small>0{i}　/　{escape(card.get("date",""))}</small>'
                     f'<h2>{escape(card["title"])}</h2><p>{escape(card.get("note",""))}</p>'
                     '<div class="row"><b>人工回放 · 展开查看匹配条件</b><b>直接</b><b>提取后</b></div>')
        for point, pattern in zip(card["points"], rubric):
            parts.append(f'<div class="row"><details><summary>{escape(point)}</summary>'
                         f'<code>{escape(pattern)}</code></details>')
            for idx, group in enumerate(pair):
                hits = [match(pattern, row[5]) for row in group]
                totals[idx] += sum(hits)
                stable[idx] += all(hits)
                dots = "".join("●" if hit else "·" for hit in hits)
                parts.append(f'<span aria-label="{sum(hits)}/{len(hits)}">{dots}</span>')
            parts.append('</div>')
        observations = [line for line in json.loads(pair[1][0][3])[1]["content"].splitlines()
                        if "用户选择 " in line or "s full flood · " in line]
        if observations:
            parts.append('<article><b>改写前 · 程序提取的原始记录</b><pre>' +
                         escape("\n".join(observations)) + '</pre></article>')
        for k, seed in enumerate(seeds):
            parts.append(f'<details {"open" if not k else ""}><summary>第 {k+1} 轮 · seed {seed}</summary><div class="pair">')
            for label, group in zip(("直接生成", "先提取证据"), pair):
                r = group[k]
                warning = " · 截断" if r[6] != "stop" else ""
                parts.append(f'<article><b>{label}{warning}</b><pre>{escape(r[5])}</pre></article>')
            parts.append('</div></details>')
        parts.append('<details><summary>核对输入和来源指纹</summary>')
        for label, group in zip(("直接生成", "先提取证据"), pair):
            parts.append(f'<b>{label}</b><pre>{escape(json.loads(group[0][3])[1]["content"])}</pre>')
        parts.append('<pre>' + escape(json.dumps(json.loads(pair[0][0][2]), ensure_ascii=False, indent=2)) +
                     '</pre></details></section>')
    count = sum(map(len, checks))
    nav = "".join(f'<a href="#c{i}">{i} {escape(c["topic"])}</a>' for i,c in enumerate(reference,1))
    stats = "".join(f'<article><small>{name}</small><h2>{stable[j]} / {count} 条每轮命中</h2>'
                    f'累计命中 {totals[j]} / {count * len(seeds)}</article>'
                    for j, name in enumerate(("直接生成", "先提取证据")))
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>事项总结 · 本地回放</title><style>
*{{box-sizing:border-box}}body{{background:#f4f5f1;color:#192f30;font:15px/1.65 system-ui;margin:0 auto;max-width:1040px;padding:4vw;overflow-wrap:anywhere}}
small,span,a{{color:#086759}}h1,h2{{line-height:1.3;margin:12px 0}}nav{{display:flex;gap:10px;flex-wrap:wrap}}a{{padding:5px 10px;border:1px solid #b8cbc3;border-radius:6px;text-decoration:none}}
section{{background:white;padding:clamp(14px,3vw,32px);margin:22px 0;border-radius:14px}}
.row{{display:grid;grid-template-columns:minmax(0,1fr) 56px 56px;gap:6px;padding:10px 0;border-bottom:1px solid #dee6df}}
span{{font:16px monospace;letter-spacing:2px}}summary{{cursor:pointer}}section>details{{margin-top:14px}}
.pair{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:12px 0}}
article{{padding:16px;background:#e7eee9;border-radius:10px}}pre,code{{white-space:pre-wrap;font:14px/1.7 system-ui;overflow-wrap:anywhere}}
@media(max-width:680px){{.pair{{grid-template-columns:100%}}.row{{font-size:14px;grid-template-columns:minmax(0,1fr) 42px 44px}}span{{letter-spacing:0}}}}
</style><small>AGENT LENS　/　LOCAL REPLAY</small><h1>{escape(reference[0].get('heading','事项总结对照'))}</h1>
<p>{escape(reference[0].get("intro",""))}</p><div class="pair">{stats}</div>
<p>每格按轮次排列。● 表示同一份输出包含全部指定词组，· 表示缺少至少一组。此指标只检查文字线索，无法判断否定、归属或事实正确性。&amp; 表示同时满足，| 表示任选其一。下方原文可逐轮核对。</p>
<nav>{nav}</nav>{''.join(parts)}</html>"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("reference", "checks", "direct", "selected", "html"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    report = compare(json.loads(args.reference.read_text()), json.loads(args.checks.read_text()),
                     [read_runs(args.direct), read_runs(args.selected)])
    with args.html.open("x") as out:
        out.write(report)


if __name__ == "__main__":
    main()
