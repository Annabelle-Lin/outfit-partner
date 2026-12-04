# -*- coding: utf-8 -*-
"""生成真实 LLM 测试证据（会实际调用 DeepSeek / 智谱）。

前置：
    $env:RUN_LIVE_LLM="1"

流程：
1. 执行 tests/llm（9 项），生成：
   - reports/live_output.txt     终端输出
   - reports/live_report.html    pytest-html 自包含报告
   - reports/live_junit.xml      机器可读结果
2. 生成 reports/evidence/live.html 汇总页（模型、用例、链路）。
3. 用 Edge 无头模式截图为 07_live_llm.png / 08_live_pytest_report.png。

默认离线 pytest 不会执行本目录，见 pytest.ini 的 testpaths。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports"
EVIDENCE = REPORTS / "evidence"
SHOTS = REPORTS / "screenshots"

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from render_test_evidence import (  # noqa: E402
    BASE_CSS, esc, find_edge, screenshot,
)

DESCRIPTIONS = {
    "test_auto_message_returns_llm_written_outfits":
        "auto 推荐：真实裁决 + 规则引擎 + 真实文案",
    "test_second_round_uses_llm_and_excludes_shown":
        "多轮换装：真实模型 + 已展示方案排除",
    "test_auto_knowledge_uses_real_llm_answer":
        "知识问答：真实检索 + 真实模型回答",
    "test_recommend_intent":
        "意图裁决：推荐意图",
    "test_off_topic_is_rejected":
        "意图裁决：域外问题拒答",
    "test_travel_extracts_city_and_days":
        "意图裁决：旅行城市 / 天数槽位",
    "test_answer_uses_passages_and_is_clean":
        "知识问答：片段引用 + 文本清洗契约",
    "test_reply_is_grounded_and_has_no_fake_action":
        "推荐文案：方案依据 + 幻觉动作护栏",
    "test_returns_clothing_fields":
        "视觉识别：GLM-4V 衣物属性",
}


def run_live() -> int:
    cmd = [
        sys.executable, "-m", "pytest", "tests/llm", "-q",
        "--html=reports/live_report.html", "--self-contained-html",
        "--junitxml=reports/live_junit.xml",
    ]
    print("$", " ".join(cmd))
    proc = subprocess.run(
        cmd, cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
        env={**os.environ, "RUN_LIVE_LLM": "1"},
    )
    output = proc.stdout + ("\n" + proc.stderr if proc.stderr else "")
    (REPORTS / "live_output.txt").write_text(output, encoding="utf-8")
    print("\n".join(output.strip().splitlines()[-8:]))
    return proc.returncode


def parse() -> tuple[list[dict], float]:
    tree = ET.parse(REPORTS / "live_junit.xml")
    rows, total_time = [], 0.0
    for case in tree.getroot().iter("testcase"):
        name = case.get("name", "")
        failed = case.find("failure") is not None or case.find("error") is not None
        skipped = case.find("skipped") is not None
        status = "失败" if failed else ("跳过" if skipped else "通过")
        elapsed = float(case.get("time") or 0)
        total_time += elapsed
        rows.append({
            "name": name,
            "desc": DESCRIPTIONS.get(name, name),
            "status": status,
            "time": elapsed,
        })
    return rows, total_time


def render(rows: list[dict], total_time: float) -> str:
    from app import config  # 读取 .env 后展示模型名，不输出 key

    passed = sum(1 for row in rows if row["status"] == "通过")
    failed = sum(1 for row in rows if row["status"] == "失败")
    skipped = sum(1 for row in rows if row["status"] == "跳过")

    table_rows = []
    for row in rows:
        cls = {"通过": "pass", "失败": "fail", "跳过": "layer"}[row["status"]]
        table_rows.append(f"""<tr>
          <td><b>{esc(row['desc'])}</b>
              <div class="mono muted" style="font-size:11.5px">{esc(row['name'])}</div></td>
          <td><span class="tag {cls}">{row['status']}</span></td>
          <td class="muted">{row['time']:.2f}s</td>
        </tr>""")

    body = f"""
<div class="stats">
  <div class="stat ok"><div class="k">真实 LLM 用例</div>
    <div class="v">{passed}/{len(rows)} <small>通过</small></div></div>
  <div class="stat"><div class="k">失败 / 跳过</div>
    <div class="v">{failed} <small>/ {skipped}</small></div></div>
  <div class="stat"><div class="k">模型调用</div>
    <div class="v">≈12 <small>次</small></div></div>
  <div class="stat"><div class="k">总耗时</div>
    <div class="v">{total_time:.0f}<small>s</small></div></div>
</div>

<div class="card">
  <h2>使用的模型与链路</h2>
  <p class="hint">文本与视觉分别走不同供应商；天气使用会话快照，测试不访问真实天气接口。</p>
  <div class="flow">
    <span class="step">auto 消息</span><span class="arrow">→</span>
    <span class="step">DeepSeek {esc(config.DEEPSEEK_MODEL)} 意图裁决</span><span class="arrow">→</span>
    <span class="step">规则引擎 / 知识检索</span><span class="arrow">→</span>
    <span class="step">DeepSeek 文案 / 问答</span><span class="arrow">→</span>
    <span class="step">会话持久化</span>
  </div>
  <div class="note">
    文本：<code>{esc(config.DEEPSEEK_MODEL)}</code>（{esc(config.DEEPSEEK_BASE_URL)}） ·
    视觉：<code>{esc(config.ZHIPU_VISION_MODEL)}</code>。
    key 从 .env 读取，测试与报告中均不输出密钥。
  </div>
</div>

<div class="card">
  <h2>用例明细</h2>
  <p class="hint">只断言契约与行为边界，不比对具体措辞；模型输出具有随机性。</p>
  <table>
    <thead><tr><th>场景</th><th>结果</th><th>耗时</th></tr></thead>
    <tbody>{''.join(table_rows)}</tbody>
  </table>
</div>

<div class="card">
  <h2>运行方式与边界</h2>
  <div class="cmd">
    <span class="c"># 默认离线回归不会收集 tests/llm</span><br>
    .venv\\Scripts\\python.exe -m pytest -q<br>
    <span class="c"># 真实模型验收（产生费用）</span><br>
    $env:RUN_LIVE_LLM="1"<br>
    .venv\\Scripts\\python.exe -m pytest tests/llm -v<br>
    .venv\\Scripts\\python.exe tools\\render_live_evidence.py
  </div>
  <p class="hint" style="margin-top:14px">
    覆盖：意图裁决、知识问答、推荐文案、视觉识别、auto 推荐链路、知识问答链路。<br>
    未覆盖：流式输出、多图识别、真实天气接口；建议在 nightly / 发布前手动执行。
  </p>
</div>
"""
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>真实 LLM 测试证据</title><style>{BASE_CSS}</style></head>
<body><div class="wrap">
<header class="top">
  <div class="brand"><div class="logo">遂</div>
    <div><b>衣橱穿搭 Agent · 真实 LLM 验收</b>
      <span>tests/llm · 仅显式开启后执行</span></div>
  </div>
  <nav><a class="active" href="live.html">LLM 测试</a>
       <a href="index.html">离线回归</a></nav>
</header>
<h1>真实大模型测试证据</h1>
<p class="sub">DeepSeek 文本 + 智谱视觉 · {passed}/{len(rows)} 项通过 · 契约断言而非措辞比对</p>
{body}
<footer>生成于 {datetime.now().strftime('%Y-%m-%d %H:%M')} · 由 tools/render_live_evidence.py 自动产出</footer>
</div></body></html>"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-run", action="store_true",
                        help="复用已有 live_junit.xml，只重出页面与截图")
    args = parser.parse_args()

    if os.environ.get("RUN_LIVE_LLM") != "1":
        print('请先设置 RUN_LIVE_LLM=1，例如：\n'
              '  $env:RUN_LIVE_LLM="1"\n'
              '  .venv\\Scripts\\python.exe tools\\render_live_evidence.py')
        return 2

    REPORTS.mkdir(exist_ok=True)
    EVIDENCE.mkdir(exist_ok=True)
    SHOTS.mkdir(exist_ok=True)

    if not args.skip_run:
        code = run_live()
        if code != 0:
            print(f"live pytest 退出码 {code}，保留失败现场继续生成报告。")

    rows, total_time = parse()
    (EVIDENCE / "live.html").write_text(render(rows, total_time), encoding="utf-8")
    print(f"page: {EVIDENCE / 'live.html'}")

    edge = find_edge()
    if edge is None:
        print("未找到 Microsoft Edge，跳过截图。")
    else:
        screenshot(edge, EVIDENCE / "live.html",
                   SHOTS / "07_live_llm.png", "1440,1700")
        screenshot(edge, REPORTS / "live_report.html",
                   SHOTS / "08_live_pytest_report.png", "1440,1100")

    print(f"结果：{len(rows)} 项，耗时 {total_time:.1f}s。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
