# -*- coding: utf-8 -*-
"""对话回答排版回归门禁（2026-12-01 建立）。

背景：知识问答曾出现「一屏碎行 + 行内加粗被误判成小标题 + 参考来源巨长
 + 气泡里残留『回复完成』」。本脚本把这类问题固化成两层断言：

  L1 Python：模型出口的 normalize_answer_text 清洗结构噪声；
  L2 Node  ：直接抽出 index.html 里标记包裹的 _fmtAssistant 执行，验排版结果。

L2 用真实前端函数源码，不做等价重写；formatter 被改写但行为退化会立刻红灯。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_answer_format.py
"""
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.agent.llm import normalize_answer_text  # noqa: E402

PASS, FAIL = [], []


def ck(name: str, cond: bool, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   {str(detail)[:120]}" if detail else ""))


print("=" * 72)
print("L1  后端回答文本清洗")
print("=" * 72)

raw = """小个子选大衣，核心就三件事：
**长度、版型、腰线**。

| 温度带 | 外层 | 内层 |
|---|---|---|
| 8~15℃ | 风衣 | 打底 |

**① 长度卡在膝盖上下最稳**
大衣下摆落在膝盖上方 5cm。
。
参考来源
1. 领域三｜服装材料与面料特性知识库 / 3.5 面料适配表
"""
clean = normalize_answer_text(raw)
ck("表格行被移除", "|" not in clean, clean[:100])
ck("参考来源尾段被移除", "参考来源" not in clean and "面料适配表" not in clean)
ck("同行冒号来源也被移除",
   normalize_answer_text("结论清楚。\n参考来源：1. 某知识库 / 长标题") == "结论清楚。")
ck("孤立标点行被移除", all(x.strip() not in ("。", "：", "、") for x in clean.splitlines()))
ck("保留行内加粗", "**长度、版型、腰线**" in clean)
ck("保留语义正文", "长度卡在膝盖上下最稳" in clean and "视觉" not in clean)
ck("空输入安全", normalize_answer_text(None) == "" and normalize_answer_text("  ") == "")
ck("落单 ** 被修复", normalize_answer_text("开头 **没闭合").count("**") == 0)
ck("超长回答截断", len(normalize_answer_text("这是一段很长的话。" * 200)) <= 1201)
ck("代码围栏不进正文", "```" not in normalize_answer_text("答：```json\n{}\n```完"))

index_path = ROOT / "frontend" / "index.html"
html = index_path.read_text(encoding="utf-8")
chat_py = (ROOT / "app" / "api" / "chat.py").read_text(encoding="utf-8")
ck("完成态不残留过程提示", "status.textContent = '回复完成'" not in html)
ck("done 事件回传清洗后正文", '"content": content' in chat_py)
ck("同步路径应用清洗", "content = normalize_answer_text(answer[\"answer\"])" in chat_py)

print()
print("=" * 72)
print("L2  前端 _fmtAssistant 排版（直接执行线上源码）")
print("=" * 72)

m = re.search(
    r"// ==== ANSWER_FORMATTER_BEGIN ====([\s\S]*?)// ==== ANSWER_FORMATTER_END ====", html)
ck("formatter 标记存在", bool(m))
if not m:
    print("FAIL  无法抽取前端 formatter，L2 跳过")
    sys.exit(1)

js_source = m.group(1)
cases = {
    "inline_bold": "小个子选大衣，核心就三件事：\n**长度、版型、腰线**。\n",
    "hard_wrap": (
        "你衣橱里的\n**黑色长款大衣**\n（38）偏长，穿的时候建议敞开。\n"
        "**藏青色西装外套**\n（15）和\n**卡其色风衣**\n（13）更友好。\n"
    ),
    "section_head": "**① 长度卡在膝盖上下最稳**\n大衣下摆落在膝盖上方 5cm。\n",
    "numbered_list": "1. 长度选膝上\n2. 版型选 H 型\n",
    "circled_item": "① 长度选膝上\n② 版型选 H 型\n",
    "ref_tail": "正文本身很清楚。\n参考来源\n1. 某知识库 / 某长标题\n",
    "ref_inline": "正文本身很清楚。\n参考来源：1. 某知识库 / 某长标题\n",
    "table_rows": "| 温度 | 外层 |\n|---|---|\n| 8~15℃ | 风衣 |\n",
    "xss": "<script>alert(1)</script>\n",
    "citation": "按温度带来选 [1][12]。\n",
    "lone_punct": "先说结论。\n。\n：\n",
    "empty": "   ",
}

harness = js_source + "\nconst CASES = " + json.dumps(list(cases.items()), ensure_ascii=False) + ";\n"
harness += (
    "for (const [name, input] of CASES) {\n"
    "  console.log(name + '\\t' + _fmtAssistant(input));\n"
    "}\n"
)

with tempfile.TemporaryDirectory() as td:
    js_path = os.path.join(td, "formatter_probe.js")
    with io.open(js_path, "w", encoding="utf-8") as f:
        f.write(harness)
    try:
        proc = subprocess.run(
            ["node", js_path], capture_output=True, text=True, encoding="utf-8", timeout=30)
    except FileNotFoundError:
        ck("Node 可用", False, "未安装 Node，无法验证前端 formatter")
        proc = None

if proc is not None:
    ck("Node 执行 formatter 无报错", proc.returncode == 0, proc.stderr[:200])
    got = {}
    for line in proc.stdout.splitlines():
        if "\t" in line:
            k, v = line.split("\t", 1)
            got[k] = v

    inline = got.get("inline_bold", "")
    ck("行内加粗不生成小标题", "ans-head" not in inline and "<strong>" in inline, inline)
    ck("行内加粗与上文合并成一段", inline.count("ans-p") == 1, inline)

    wrap = got.get("hard_wrap", "")
    ck("软换行合并成同一段", wrap.count("ans-p") == 1 and "（38）偏长" in wrap, wrap)
    ck("单独成行的关键词仍是加粗", wrap.count("<strong>") == 3, wrap)

    head = got.get("section_head", "")
    ck("带序号的小标题仍识别", "ans-head" in head and "①" in head, head)

    numbered = got.get("numbered_list", "")
    ck("数字列表用列表项渲染", numbered.count("ans-item") == 2
       and "ans-num" in numbered, numbered)

    circled = got.get("circled_item", "")
    ck("圈号列表用列表项渲染", circled.count("ans-item") == 2, circled)

    tail = got.get("ref_tail", "")
    ck("正文里的参考来源尾段被丢弃", "参考来源" not in tail and "ans-p" in tail, tail)

    tail_inline = got.get("ref_inline", "")
    ck("同行冒号来源也被丢弃", "参考来源" not in tail_inline
       and tail_inline == '<div class="ans-p">正文本身很清楚。</div>', tail_inline)

    table = got.get("table_rows", "")
    ck("表格行不进正文", "|" not in table, table)

    xss = got.get("xss", "")
    ck("HTML 被转义", "<script>" not in xss and "&lt;script&gt;" in xss, xss)

    citation = got.get("citation", "")
    ck("引用标注转上标", 'class="ans-ref">1</sup>' in citation
       and 'class="ans-ref">12</sup>' in citation, citation)

    punct = got.get("lone_punct", "")
    ck("孤立标点不单独成块", ">\";" not in punct and "。：" not in punct, punct)

    ck("空输入返回空串", got.get("empty") == "", got.get("empty"))

print()
print("=" * 72)
print(f"结果：PASS={len(PASS)}  FAIL={len(FAIL)}")
print("=" * 72)
if FAIL:
    print("\n以下排版回归未通过：")
    for f in FAIL:
        print("  - " + f)
    sys.exit(1)
print("\n排版回归全绿，可以进入功能验收。")
