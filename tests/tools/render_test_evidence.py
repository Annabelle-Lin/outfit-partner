# -*- coding: utf-8 -*-
"""生成自动化测试证据包。

流程：
1. 以子进程方式执行全量 pytest，输出：
   - reports/pytest_output.txt   终端输出留档
   - reports/pytest_report.html  pytest-html 自包含报告
   - reports/htmlcov/            覆盖率 HTML
   - reports/coverage.json       覆盖率原始数据
   - reports/junit.xml           机器可读的用例结果
2. 解析 JUnit / coverage.json / agent_trace.json，生成三张自包含证据页：
   - reports/evidence/index.html        总览（用例统计 + 测试套件矩阵）
   - reports/evidence/modules.html      关键模块覆盖率矩阵
   - reports/evidence/agent_trace.html  Agent 工具调用时间线
3. 调用本机 Edge 无头模式，把证据页与 pytest/覆盖率报告截图为 PNG。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tools\\render_test_evidence.py
    .venv\\Scripts\\python.exe tools\\render_test_evidence.py --skip-run
"""
from __future__ import annotations

import argparse
import html
import json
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

EDGE_CANDIDATES = [
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
]

# ---------------------------------------------------------------------------
# 人工维护的映射：测试套件 / 关键模块
# ---------------------------------------------------------------------------
SUITES = [
    {
        "file": "tests/automated/test_engine_rules.py", "layer": "L1",
        "title": "规则推荐引擎",
        "module": "app/agent/engine.py",
        "focus": "26℃穿衣法、硬过滤 F001–F023、Top3 多样性、可解释理由、加/换/改色",
    },
    {
        "file": "tests/automated/test_layering_gate.py", "layer": "L1/L2",
        "title": "分层灰度门控",
        "module": "app/agent/engine.py",
        "focus": "ENGINE_LAYERING 开关、低温叠穿、F023 同层防呆、高温等价性",
    },
    {
        "file": "tests/automated/test_climate.py", "layer": "L1",
        "title": "地域气候修正",
        "module": "app/agent/climate.py",
        "focus": "体感温差、南北差异、极端低温告警阈值",
    },
    {
        "file": "tests/automated/test_garment_profile.py", "layer": "L1",
        "title": "衣物画像与品类归一",
        "module": "app/agent/garment_profile.py",
        "focus": "API 品类 → 引擎品类、最小品类别名、保暖/正式度推断",
    },
    {
        "file": "tests/automated/test_kb.py", "layer": "L1",
        "title": "知识检索",
        "module": "app/agent/kb.py",
        "focus": "BM25、结合 RRF 的混合召回、同义词扩展、空结果契约",
    },
    {
        "file": "tests/automated/test_security_utils.py", "layer": "L1",
        "title": "鉴权与通用工具",
        "module": "app/security.py",
        "focus": "HMAC 签名 token、PBKDF2 口令、过期/篡改拒绝、时间工具",
    },
    {
        "file": "tests/automated/test_agent_orchestration.py", "layer": "L2 · Agent",
        "title": "Agent 编排链路",
        "module": "app/api/chat.py",
        "focus": "意图裁决与路由、工具调用、多轮排除、澄清槽位、降级兜底",
    },
    {
        "file": "tests/automated/test_api_integration.py", "layer": "L2/L3",
        "title": "接口集成",
        "module": "app/api/",
        "focus": "中间件鉴权、注册登录、衣物 CRUD、上传、反馈闭环、购前评估",
    },
]

KEY_MODULES = [
    ("app/agent/engine.py", "规则推荐引擎", "硬过滤 / 评分 / 多样性 / 修改动作"),
    ("app/agent/climate.py", "气候修正", "体感温差与冷暖偏差修正"),
    ("app/agent/garment_profile.py", "衣物画像", "品类归一化、保暖/正式度"),
    ("app/agent/kb.py", "知识检索", "BM25 + RRF 混合召回"),
    ("app/api/chat.py", "对话编排 Agent", "意图路由、工具调用、降级"),
    ("app/api/purchase.py", "购前评估", "R1–R9 结论与重复度"),
    ("app/api/feedback.py", "反馈闭环", "标签解析、偏好重算、撤销"),
    ("app/api/clothing.py", "衣橱接口", "CRUD 与品类枚举校验"),
    ("app/security.py", "鉴权与签名", "HMAC token、PBKDF2、越权拦截"),
    ("app/schemas.py", "接口契约", "Pydantic 请求/响应模型"),
]

TOOL_META = {
    "llm.classify": ("意图裁决", "#6366f1", "DeepSeek 结构化输出：域 / 意图 / 槽位"),
    "llm.reply": ("文案生成", "#0ea5e9", "把规则引擎结果转成自然语言"),
    "llm.ask": ("知识问答", "#8b5cf6", "基于检索片段生成答案"),
    "kb.search": ("知识检索", "#14b8a6", "BM25 + RRF 混合召回"),
    "weather.fetch": ("天气接口", "#f59e0b", "Open-Meteo 实时天气"),
}


# ---------------------------------------------------------------------------
# pytest
# ---------------------------------------------------------------------------
def run_pytest() -> int:
    cmd = [
        sys.executable, "-m", "pytest", "-q",
        "--cov=app", "--cov-report=term-missing",
        "--cov-report=html:reports/htmlcov",
        "--cov-report=json:reports/coverage.json",
        "--html=reports/pytest_report.html", "--self-contained-html",
        "--junitxml=reports/junit.xml",
    ]
    print("$", " ".join(cmd))
    proc = subprocess.run(
        cmd, cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    output = proc.stdout + ("\n" + proc.stderr if proc.stderr else "")
    (REPORTS / "pytest_output.txt").write_text(output, encoding="utf-8")
    lines = output.strip().splitlines()
    print("\n".join(lines[-18:]))
    return proc.returncode


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def parse_junit() -> tuple[dict, dict]:
    """返回 (总计, 每个测试文件的统计)。"""
    tree = ET.parse(REPORTS / "junit.xml")
    root = tree.getroot()
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0, "time": 0.0}
    by_file: dict[str, dict] = {}
    for case in root.iter("testcase"):
        file = case.get("file") or ""
        if not file:
            # pytest 的 JUnit 不带 file 属性，classname 形如
            # tests.automated.test_engine_rules.TestWarmthNeed；取到 test_ 模块段为止
            cls = case.get("classname", "")
            parts = cls.split(".")
            idx = next((i for i, p in enumerate(parts)
                        if p.startswith("test_")), None)
            file = ("/".join(parts[:idx + 1]) if idx is not None
                    else "/".join(parts[:-1])) + ".py"
        stats = by_file.setdefault(
            file, {"tests": 0, "failed": 0, "skipped": 0, "time": 0.0})
        stats["tests"] += 1
        stats["time"] += float(case.get("time") or 0)
        if case.find("failure") is not None or case.find("error") is not None:
            stats["failed"] += 1
            totals["failures"] += 1
        elif case.find("skipped") is not None:
            stats["skipped"] += 1
            totals["skipped"] += 1
        totals["tests"] += 1
        totals["time"] += float(case.get("time") or 0)
    return totals, by_file


def parse_coverage() -> tuple[float, dict[str, float]]:
    data = json.loads((REPORTS / "coverage.json").read_text(encoding="utf-8"))
    totals = data.get("totals", {})
    total_pct = totals.get("percent_covered_display")
    if total_pct is None:
        total_pct = f"{totals.get('percent_covered', 0):.0f}"
    per_file: dict[str, float] = {}
    for path, info in data.get("files", {}).items():
        summary = info.get("summary", {})
        value = summary.get("percent_covered_display")
        per_file[path.replace("\\", "/")] = (
            float(value) if value is not None
            else round(summary.get("percent_covered", 0.0), 1)
        )
    return float(total_pct), per_file


def read_trace() -> list[dict]:
    path = REPORTS / "agent_trace.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------
def esc(value) -> str:
    return html.escape(str(value))


def cov_style(pct: float) -> str:
    if pct >= 80:
        return "var(--good)"
    if pct >= 55:
        return "var(--warn)"
    return "var(--bad)"


BASE_CSS = """
:root{
  --ink:#111827; --muted:#6b7280; --line:#e5e7eb; --bg:#f6f7fb;
  --card:#ffffff; --accent:#4f46e5; --accent2:#0d9488;
  --good:#16a34a; --warn:#d97706; --bad:#dc2626;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font-family:"Segoe UI","Microsoft YaHei","PingFang SC",sans-serif;
  font-size:14px;line-height:1.55;-webkit-font-smoothing:antialiased}
.wrap{max-width:1180px;margin:0 auto;padding:34px 40px 48px}
.top{display:flex;align-items:center;justify-content:space-between;gap:16px;
  padding-bottom:18px;border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:12px}
.logo{width:40px;height:40px;border-radius:12px;
  background:linear-gradient(135deg,#4f46e5,#0d9488);color:#fff;
  display:grid;place-items:center;font-weight:700;font-size:17px}
.brand b{display:block;font-size:16px;letter-spacing:.2px}
.brand span{color:var(--muted);font-size:12px}
nav a{color:var(--muted);text-decoration:none;font-size:13px;margin-left:18px;
  padding-bottom:4px}
nav a.active{color:var(--accent);font-weight:600;border-bottom:2px solid var(--accent)}
h1{font-size:30px;margin:26px 0 4px;letter-spacing:-.4px}
.sub{color:var(--muted);margin:0 0 24px}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:26px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:14px;
  padding:16px 18px;box-shadow:0 1px 2px rgba(17,24,39,.04)}
.stat .k{font-size:12px;color:var(--muted);letter-spacing:.4px}
.stat .v{font-size:28px;font-weight:700;margin-top:2px;letter-spacing:-.6px}
.stat .v small{font-size:13px;font-weight:500;color:var(--muted);letter-spacing:0}
.stat.ok .v{color:var(--good)}
.stat.bad .v{color:var(--bad)}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;
  padding:22px 24px;margin-bottom:20px;box-shadow:0 1px 2px rgba(17,24,39,.04)}
.card h2{font-size:17px;margin:0 0 4px}
.card .hint{color:var(--muted);font-size:12.5px;margin:0 0 16px}
table{width:100%;border-collapse:collapse}
th{font-size:11.5px;color:var(--muted);text-align:left;font-weight:600;
  letter-spacing:.5px;padding:8px 10px;border-bottom:1px solid var(--line);
  text-transform:uppercase;white-space:nowrap}
td{padding:10px;border-bottom:1px solid #f1f2f6;vertical-align:top}
tr:last-child td{border-bottom:0}
code,.mono{font-family:Consolas,"Cascadia Mono",monospace;font-size:12.5px}
.muted{color:var(--muted)}
.tag{display:inline-block;padding:1px 8px;border-radius:999px;font-size:11.5px;
  font-weight:600;white-space:nowrap}
.pass{background:#ecfdf5;color:#047857}
.fail{background:#fef2f2;color:#b91c1c}
.layer{background:#eef2ff;color:#4338ca}
.tests{font-variant-numeric:tabular-nums;font-weight:600}
.bar{height:8px;border-radius:999px;background:#eef0f4;overflow:hidden;min-width:110px}
.bar i{display:block;height:100%;border-radius:999px}
.cov{display:flex;align-items:center;gap:10px;white-space:nowrap}
.cov b{font-variant-numeric:tabular-nums;min-width:38px;text-align:right}
.cmd{background:#0f172a;color:#e2e8f0;border-radius:12px;padding:16px 18px;
  font-family:Consolas,"Cascadia Mono",monospace;font-size:12.5px;line-height:1.7;
  overflow:hidden}
.cmd .c{color:#94a3b8}
.note{background:#eef2ff;border:1px solid #c7d2fe;color:#3730a3;border-radius:12px;
  padding:12px 16px;font-size:12.5px}
.tool{display:inline-block;padding:2px 9px;border-radius:6px;color:#fff;
  font-size:11.5px;font-weight:600;font-family:Consolas,monospace}
.group{border:1px solid var(--line);border-radius:12px;margin-bottom:12px;overflow:hidden}
.group-h{background:#fafbfd;padding:10px 14px;border-bottom:1px solid var(--line);
  font-family:Consolas,monospace;font-size:12px;color:#334155;word-break:break-all}
.group-b{padding:6px 14px}
.event{display:flex;align-items:center;gap:12px;padding:8px 0;
  border-bottom:1px dashed #eef0f4}
.event:last-child{border-bottom:0}
.event .idx{color:#cbd5e1;font-family:Consolas,monospace;font-size:11px;width:20px}
.event .detail{color:#475569;font-size:12.5px}
.legend{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin-bottom:18px}
.legend div{background:#fafbfd;border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.legend b{display:block;font-size:12.5px}
.legend span{color:var(--muted);font-size:11.5px}
.flow{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:6px 0 18px}
.flow .step{background:#f5f3ff;border:1px solid #ddd6fe;color:#5b21b6;
  border-radius:9px;padding:7px 12px;font-size:12.5px;font-weight:600}
.flow .arrow{color:#c4b5fd;font-weight:700}
footer{color:var(--muted);font-size:11.5px;margin-top:26px;text-align:center}
"""


def page(title: str, subtitle: str, body: str, active: str) -> str:
    def nav(key: str, href: str, label: str) -> str:
        cls = ' class="active"' if key == active else ""
        return f'<a{cls} href="{href}">{label}</a>'

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>{esc(title)}</title><style>{BASE_CSS}</style></head>
<body><div class="wrap">
<header class="top">
  <div class="brand"><div class="logo">遂</div>
    <div><b>衣橱穿搭 Agent · 质量证据</b><span>关键模块 + Agent 编排链路 · 自动化测试</span></div>
  </div>
  <nav>{nav('index', 'index.html', '测试总览')}
       {nav('modules', 'modules.html', '模块覆盖')}
       {nav('trace', 'agent_trace.html', '工具调用')}</nav>
</header>
<h1>{esc(title)}</h1>
<p class="sub">{subtitle}</p>
{body}
<footer>生成于 {datetime.now().strftime('%Y-%m-%d %H:%M')} · pytest 8.4.2 · Python 3.11 · 由 tools/render_test_evidence.py 自动产出</footer>
</div></body></html>"""


def render_index(totals: dict, by_file: dict, cov_total: float,
                 trace: list[dict], passed: int) -> str:
    failed = totals["failures"]
    outcome = "全部通过" if failed == 0 else f"{failed} 项失败"
    suites_rows = []
    for suite in SUITES:
        stats = by_file.get(suite["file"], {"tests": 0, "failed": 0, "time": 0.0})
        status = ('<span class="tag fail">失败</span>' if stats["failed"]
                  else '<span class="tag pass">通过</span>')
        suites_rows.append(f"""<tr>
  <td><span class="tag layer">{esc(suite['layer'])}</span></td>
  <td><b>{esc(suite['title'])}</b><div class="muted" style="font-size:12px">{esc(suite['focus'])}</div></td>
  <td class="mono muted">{esc(suite['module'])}</td>
  <td class="tests">{stats['tests']}</td>
  <td>{status}</td>
  <td class="muted">{stats['time']:.1f}s</td>
</tr>""")

    body = f"""
<div class="stats">
  <div class="stat ok"><div class="k">用例总数 / 通过</div>
    <div class="v">{totals['tests']} <small>{esc(outcome)}</small></div></div>
  <div class="stat"><div class="k">失败 / 跳过</div>
    <div class="v">{failed} <small>/ {totals['skipped']}</small></div></div>
  <div class="stat"><div class="k">全仓行覆盖率</div>
    <div class="v">{cov_total:.0f}<small>%</small></div></div>
  <div class="stat"><div class="k">Agent 工具调用记录</div>
    <div class="v">{len(trace)} <small>次</small></div></div>
</div>

<div class="card">
  <h2>测试套件矩阵</h2>
  <p class="hint">L1 纯规则/函数单测 · L2 Agent 编排（TestClient + 假工具） · L3 接口集成（中间件 + 持久化）</p>
  <table>
    <thead><tr><th>层级</th><th>测试套件</th><th>覆盖目标</th><th>用例</th><th>结果</th><th>耗时</th></tr></thead>
    <tbody>{''.join(suites_rows)}</tbody>
  </table>
</div>

<div class="card">
  <h2>一键复现</h2>
  <p class="hint">首次使用先安装开发依赖；测试进程内会清空 LLM / 天气 key，外部调用全部由测试替身接管。</p>
  <div class="cmd">
    <span class="c"># 项目根目录，Python 3.11</span><br>
    .venv\\Scripts\\python.exe -m pip install -r requirements-dev.txt<br>
    <span class="c"># 全量用例 + HTML 报告 + 覆盖率 + 截图</span><br>
    .venv\\Scripts\\python.exe tools\\render_test_evidence.py
  </div>
</div>

<div class="card">
  <h2>隔离与确定性</h2>
  <div class="note">
    conftest 在导入 app 之前将 DEEPSEEK_API_KEY / ZHIPU_API_KEY / QWEATHER_KEY 置空，
    DATABASE_URL 指向临时 SQLite；LLM、天气、知识库检索通过 fixture 替换为可记录的假实现。
    用例可离线、可重复执行，工具调用序列会写入 reports/agent_trace.json 供回溯。
  </div>
</div>
"""
    return page("自动化测试证据", f"共 {totals['tests']} 项用例{outcome} · 覆盖规则引擎、气候、知识检索、接口与 Agent 编排", body, "index")


def render_modules(per_file: dict, by_file: dict) -> str:
    rows = []
    for path, name, role in KEY_MODULES:
        pct = per_file.get(path)
        pct = 0.0 if pct is None else pct
        color = cov_style(pct)
        rows.append(f"""<tr>
  <td><b>{esc(name)}</b><div class="mono muted" style="font-size:11.5px">{esc(path)}</div></td>
  <td class="muted">{esc(role)}</td>
  <td>
    <div class="cov"><div class="bar" style="width:150px"><i style="width:{pct:.0f}%;background:{color}"></i></div>
    <b style="color:{color}">{pct:.0f}%</b></div>
  </td>
</tr>""")

    body = f"""
<div class="card">
  <h2>关键模块覆盖率</h2>
  <p class="hint">覆盖率口径为行覆盖（pytest-cov）。外部适配层（llm.py / weather.py）以「调用契约 + 降级路径」为验证重点，不以行覆盖为目标。</p>
  <table>
    <thead><tr><th>模块</th><th>职责</th><th>覆盖率</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
</div>

<div class="card">
  <h2>按风险的测试投入</h2>
  <table>
    <thead><tr><th>风险面</th><th>验证手段</th><th>关键断言</th></tr></thead>
    <tbody>
      <tr><td><b>推荐结果正确性</b></td><td>L1 规则引擎用例 + 分层门控对照</td>
          <td>硬过滤命中、评分有序、Top3 核心唯一、开关关闭时结果逐字节一致</td></tr>
      <tr><td><b>Agent 行为可控</b></td><td>L2 全 HTTP 链路 + 假工具记录</td>
          <td>意图路由、工具调用参数、多轮方案排除、澄清回填、模型失败降级</td></tr>
      <tr><td><b>越权与数据隔离</b></td><td>L3 鉴权中间件 + 资源归属</td>
          <td>无 token 401、query/body/会话三类越权 403、owner 隔离</td></tr>
      <tr><td><b>业务闭环</b></td><td>L3 衣物 CRUD / 上传 / 反馈 / 购前评估</td>
          <td>枚举校验、静态资源可访问、偏好重算与撤销、R1–R9 结论契约</td></tr>
    </tbody>
  </table>
</div>
"""
    return page("模块覆盖矩阵", "推荐引擎与 Agent 编排是测试重心；接口层验证契约与越权边界", body, "modules")


def detail_text(event: dict) -> str:
    tool = event.get("tool")
    if tool == "llm.classify":
        return f"用户输入「{event.get('text', '')}」"
    if tool == "llm.reply":
        return (f"为 {event.get('outfits')} 套方案生成文案 · "
                f"天气 {event.get('weather_temp')}℃")
    if tool == "kb.search":
        return (f"query「{event.get('query', '')}」 · "
                f"top_k={event.get('top_k')}")
    if tool == "llm.ask":
        return f"引用 {event.get('passages')} 条知识片段"
    if tool == "weather.fetch":
        return f"城市 {event.get('city', '')}"
    rest = {k: v for k, v in event.items() if k not in ("test", "tool")}
    return " · ".join(f"{k}={v}" for k, v in rest.items())


def render_trace(trace: list[dict]) -> str:
    counts: dict[str, int] = {}
    groups: dict[str, list[dict]] = {}
    for event in trace:
        counts[event["tool"]] = counts.get(event["tool"], 0) + 1
        groups.setdefault(event["test"], []).append(event)

    legend = []
    for tool, (name, color, desc) in TOOL_META.items():
        legend.append(f"""<div><b><span class="tool" style="background:{color}">{esc(tool)}</span>
        {esc(name)}</b><span>{esc(desc)} · {counts.get(tool, 0)} 次</span></div>""")

    group_html = []
    for test_id, events in groups.items():
        short = test_id.replace("tests/automated/test_agent_orchestration.py::", "")
        rows = []
        for idx, event in enumerate(events, 1):
            name, color, _ = TOOL_META.get(
                event["tool"], (event["tool"], "#64748b", ""))
            rows.append(f"""<div class="event">
              <span class="idx">{idx:02d}</span>
              <span class="tool" style="background:{color}">{esc(event['tool'])}</span>
              <span class="detail">{esc(detail_text(event))}</span>
            </div>""")
        group_html.append(f"""<div class="group">
          <div class="group-h">{esc(short)}</div>
          <div class="group-b">{''.join(rows)}</div>
        </div>""")

    body = f"""
<div class="card">
  <h2>一次 auto 消息的编排路径</h2>
  <div class="flow">
    <span class="step">用户消息</span><span class="arrow">→</span>
    <span class="step">llm.classify 意图裁决</span><span class="arrow">→</span>
    <span class="step">意图路由</span><span class="arrow">→</span>
    <span class="step">规则引擎 / kb.search / 拒答</span><span class="arrow">→</span>
    <span class="step">llm.reply 文案</span><span class="arrow">→</span>
    <span class="step">会话持久化</span>
  </div>
  <p class="hint">以下序列由测试替身在运行期自动记录，证明 Agent 在正确时机调用了正确工具，且参数来自本轮上下文。</p>
  <div class="legend">{''.join(legend)}</div>
  {''.join(group_html)}
</div>
"""
    return page("Agent 工具调用时间线",
                f"共捕获 {len(trace)} 次工具调用，覆盖 {len(groups)} 个编排用例", body, "trace")


# ---------------------------------------------------------------------------
# 截图
# ---------------------------------------------------------------------------
def find_edge() -> Path | None:
    for candidate in EDGE_CANDIDATES:
        if candidate.exists():
            return candidate
    return None


def screenshot(edge: Path, source: Path, target: Path, size: str) -> bool:
    cmd = [
        str(edge), "--headless=new", "--disable-gpu", "--hide-scrollbars",
        "--no-first-run", "--disable-extensions", "--virtual-time-budget=3000",
        f"--screenshot={target}", f"--window-size={size}",
        source.resolve().as_uri(),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=90)
    ok = target.exists() and target.stat().st_size > 0
    print(f"  {'OK ' if ok else 'ERR'} {target.name} ({size})")
    if not ok and proc.stderr:
        print(proc.stderr.strip()[-300:])
    return ok


def coverage_detail_page() -> Path | None:
    """coverage.py 生成的详情页文件名带哈希前缀，例如
    z_0c415ad07a753cdf_engine_py.html，需要按后缀查找。"""
    matches = sorted((REPORTS / "htmlcov").glob("*_engine_py.html"))
    return matches[0] if matches else None


def render_screenshots(edge: Path) -> list[Path]:
    engine_page = coverage_detail_page()
    jobs = [
        (EVIDENCE / "index.html", SHOTS / "01_test_summary.png", "1440,1350"),
        (EVIDENCE / "modules.html", SHOTS / "02_module_matrix.png", "1440,1500"),
        (EVIDENCE / "agent_trace.html", SHOTS / "03_agent_tool_trace.png", "1440,1430"),
        (REPORTS / "pytest_report.html", SHOTS / "04_pytest_html_report.png", "1440,1100"),
        (REPORTS / "htmlcov" / "index.html", SHOTS / "05_coverage_overview.png", "1440,1050"),
        (engine_page, SHOTS / "06_engine_coverage_detail.png", "1440,1100"),
    ]
    done = []
    print("screenshots:")
    for source, target, size in jobs:
        if source is not None and source.exists() and screenshot(edge, source, target, size):
            done.append(target)
    return done


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-run", action="store_true",
                        help="复用已有 junit/coverage/trace，仅重新生成页面与截图")
    parser.add_argument("--no-shots", action="store_true", help="只生成页面不截图")
    args = parser.parse_args()

    REPORTS.mkdir(exist_ok=True)
    EVIDENCE.mkdir(exist_ok=True)
    SHOTS.mkdir(exist_ok=True)

    if not args.skip_run:
        code = run_pytest()
        if code != 0:
            print(f"pytest 退出码 {code}，仍继续生成报告以保留失败现场。")

    totals, by_file = parse_junit()
    cov_total, per_file = parse_coverage()
    trace = read_trace()
    passed = totals["tests"] - totals["failures"] - totals["skipped"]

    (EVIDENCE / "index.html").write_text(
        render_index(totals, by_file, cov_total, trace, passed), encoding="utf-8")
    (EVIDENCE / "modules.html").write_text(
        render_modules(per_file, by_file), encoding="utf-8")
    (EVIDENCE / "agent_trace.html").write_text(
        render_trace(trace), encoding="utf-8")
    print(f"pages: {EVIDENCE}")

    if not args.no_shots:
        edge = find_edge()
        if edge is None:
            print("未找到 Microsoft Edge，跳过截图。")
        else:
            shots = render_screenshots(edge)
            print(f"screenshots: {len(shots)} 张 -> {SHOTS}")

    print(f"\n结果：{totals['tests']} 项用例，失败 {totals['failures']}，"
          f"跳过 {totals['skipped']}，总覆盖率 {cov_total:.0f}%，"
          f"工具调用 {len(trace)} 次。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
