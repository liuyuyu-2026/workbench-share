# -*- coding: utf-8 -*-
"""
个人工作台 · 数据聚合脚本
把可选的「每日简报」「AI政策雷达」数据编译成 dashboard_data.js；
没有外部数据时生成空数据，保证 index.html 可独立构建。

设计要点：
- HTML 通过 <script src="dashboard_data.js"> 加载，file:// 双击打开也能读数据（无 CORS 问题）。
- 每次打开页面都会重新读取该文件 => 天然「打开即刷新」。

目录默认取本脚本所在目录；可用环境变量覆盖：
  WORKBENCH_BRIEF_DIR / WORKBENCH_POLICY_DIR
输出：ROOT/dashboard_data.js、ROOT/index.html
"""
import json
import os
import re
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
BRIEF_DIR = os.environ.get('WORKBENCH_BRIEF_DIR', os.path.join(ROOT, 'brief', 'data'))
POLICY_DIR = os.environ.get('WORKBENCH_POLICY_DIR', os.path.join(ROOT, 'policy'))
OUT_FILE = os.path.join(ROOT, 'dashboard_data.js')
TEMPLATE = os.path.join(ROOT, 'template.html')
INDEX = os.path.join(ROOT, 'index.html')
BOOKMARKS = os.path.join(ROOT, 'bookmarks.json')
INSIGHTS = os.path.join(ROOT, 'insights.json')

# 新闻分组展示顺序（按重要性）
# 「突发」已移除：改为置顶「最新速递」组（全类按发布时间倒序），避免某时段无突发导致空栏
CATEGORY_ORDER = ["政治", "世界", "商业科技", "科学", "社会民生", "文化", "体育"]
LATEST_GROUP = "最新速递"
LATEST_N = 8
AI_KEYWORDS = ["AI", "人工智能", "大模型", "算力", "智能体", "机器人", "芯片",
               "生成式", "AIGC", "算法", "智算", "数智", "数字化", "新能源", "自动驾驶"]

# 内置 AI 实用技巧（无外部数据源，静态精选，可按需增补）
AI_TIPS = [
    {"tag": "提示词", "title": "给 AI 一个角色 + 任务 + 约束",
     "content": "把提示词拆成三段：角色（你是资深的X专家）、任务（帮我完成Y）、约束（输出用表格/不超过300字/语气正式）。三段式比一句话提问效果好得多。"},
    {"tag": "提示词", "title": "让 AI 先追问再动手",
     "content": "复杂需求末尾加一句「在给出答案前，先列出你需要确认的关键问题」。AI 会先澄清模糊点，避免答非所问，尤其适合方案、写作类任务。"},
    {"tag": "工作流", "title": "用 AI 做「结构化摘要」而非概括",
     "content": "别只说「总结一下」，改成「按 背景/结论/待办 三段整理，每条不超过一行」。结构化输出可直接进笔记或汇报，省去二次整理。"},
    {"tag": "工作流", "title": "长文档先让它列目录再深读",
     "content": "处理长报告时，先让 AI 输出章节大纲，再指定「精读第3节并回答我的问题」。比一次性丢全文更准，也省 token。"},
    {"tag": "避坑", "title": "关键事实一定要交叉核验",
     "content": "AI 给出的日期、数字、法条、人名可能有幻觉。凡是要写进正式材料的事实，务必用原文或官网核对——尤其是政策文号和落款日期。"},
    {"tag": "效率", "title": "把重复提问沉淀成模板",
     "content": "同一类任务问过3次以上，就把提示词固化成模板（存到备忘录或本面板「个人灵感」）。下次只换变量，稳定又省时间。"},
]


def load_bookmarks():
    """读取本地收藏；文件不存在或损坏时返回空数组。"""
    if not os.path.exists(BOOKMARKS):
        return []
    try:
        with open(BOOKMARKS, encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("items", []) if isinstance(d, dict) else []
        return [x for x in items if isinstance(x, dict) and x.get("link")] if isinstance(items, list) else []
    except Exception:
        return []


def load_insights():
    """读取本地新闻启发；文件不存在或损坏时返回空数组。"""
    if not os.path.exists(INSIGHTS):
        return []
    try:
        with open(INSIGHTS, encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("items", []) if isinstance(d, dict) else []
        return [x for x in items if isinstance(x, dict) and x.get("link")] if isinstance(items, list) else []
    except Exception:
        return []


def latest_brief():
    if not os.path.isdir(BRIEF_DIR):
        return None, None
    files = [f for f in os.listdir(BRIEF_DIR) if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", f)]
    if not files:
        return None, None
    files.sort()
    path = os.path.join(BRIEF_DIR, files[-1])
    with open(path, encoding="utf-8") as f:
        return files[-1][:-5], json.load(f)


def build_news(brief):
    items = brief.get("items", [])
    groups = []

    # 置顶「最新速递」：取全部新闻按发布时间倒序的最新 N 条，不看原分类
    latest_items = sorted(items, key=lambda x: x.get("published", ""), reverse=True)[:LATEST_N]
    groups.append({
        "category": LATEST_GROUP,
        "count": len(latest_items),
        "items": [{
            "title": x.get("title", ""),
            "source": x.get("source", ""),
            "summary": x.get("summary", ""),
            "link": x.get("link", ""),
            "published": x.get("published", ""),
        } for x in latest_items],
    })
    # 速递组优先占位：其余分组剔除已在此出现的 link，保证一条新闻只展示一次
    latest_links = {x.get("link", "") for x in latest_items}

    for cat in CATEGORY_ORDER:
        cat_items = [x for x in items if x.get("category") == cat
                     and x.get("link", "") not in latest_links]
        if not cat_items:
            continue
        # 组内按发布时间倒序
        cat_items.sort(key=lambda x: x.get("published", ""), reverse=True)
        groups.append({
            "category": cat,
            "count": len(cat_items),
            "items": [{
                "title": x.get("title", ""),
                "source": x.get("source", ""),
                "summary": x.get("summary", ""),
                "link": x.get("link", ""),
                "published": x.get("published", ""),
            } for x in cat_items],
        })
    # 其他未归类
    known = set(CATEGORY_ORDER)
    other = [x for x in items if x.get("category") not in known
             and x.get("link", "") not in latest_links]
    if other:
        groups.append({"category": "其他", "count": len(other), "items": [{
            "title": x.get("title", ""), "source": x.get("source", ""),
            "summary": x.get("summary", ""), "link": x.get("link", ""),
            "published": x.get("published", ""),
        } for x in other]})
    return {"total": len(items), "groups": groups}


def build_ai_news(brief):
    items = brief.get("items", [])
    hits = []
    for x in items:
        text = x.get("title", "") + x.get("summary", "")
        if any(k.lower() in text.lower() for k in AI_KEYWORDS):
            hits.append({
                "title": x.get("title", ""), "source": x.get("source", ""),
                "summary": x.get("summary", ""), "link": x.get("link", ""),
                "published": x.get("published", ""),
            })
    hits.sort(key=lambda x: x.get("published", ""), reverse=True)
    return hits[:12]


def build_policy():
    p_path = os.path.join(POLICY_DIR, "policies.json")
    s_path = os.path.join(POLICY_DIR, "scored.json")
    result = {"latest": [], "threads": [], "summary": ""}
    if os.path.exists(p_path):
        with open(p_path, encoding="utf-8") as f:
            pol = json.load(f).get("policies", [])
        pol.sort(key=lambda x: x.get("date", ""), reverse=True)
        result["latest"] = [{
            "id": x.get("id", ""), "title": x.get("title", ""),
            "source": x.get("source", ""), "level": x.get("level", ""),
            "date": x.get("date", ""), "url": x.get("url", ""),
        } for x in pol[:5]]
    # 四大脉络：优先从 scored.json 的 insights 无法直接取，改从简报 summary.md 解析
    return result


def build_threads_from_summary(date_str):
    """从每日简报 summary.md 解析「国家关注领域与推进脉络」的四条主线。"""
    if not date_str:
        return [], ""
    path = os.path.join(os.path.dirname(BRIEF_DIR), "output", f"{date_str}-summary.md")
    if not os.path.exists(path):
        return [], ""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"## 二、国家关注领域与推进脉络\s*\n(.*?)\n## 三、", text, re.S)
    if not m:
        return [], ""
    block = m.group(1)
    threads = []
    for mm in re.finditer(r"### (.+?)（(\d+) 项）\s*\n(.+?)(?=\n)", block):
        threads.append({"name": mm.group(1).strip(), "count": int(mm.group(2)),
                        "desc": mm.group(3).strip()})
    # 总述：取 m 内第一段非空非 ### 行
    overview = ""
    for line in block.splitlines():
        line = line.strip()
        if line and not line.startswith("###") and not line.startswith("-") and not line.startswith("|") and not line.startswith("2026"):
            overview = re.sub(r"\*\*", "", line)
            break
    return threads, overview


def main():
    date_str, brief = latest_brief()
    bookmarks = load_bookmarks()
    bookmarked_links = list(dict.fromkeys(x["link"] for x in bookmarks))
    insights = load_insights()
    insight_links = list(dict.fromkeys(x["link"] for x in insights))
    if brief is None:
        payload = {"generatedAt": datetime.now().isoformat(timespec="seconds"),
                   "error": "未找到每日简报数据", "news": {"total": 0, "groups": []},
                   "aiNews": [], "aiTips": AI_TIPS, "policy": {"latest": [], "threads": [], "summary": ""},
                   "bookmarks": bookmarks, "bookmarkedLinks": bookmarked_links,
                   "insights": insights, "insightLinks": insight_links}
    else:
        policy = build_policy()
        threads, overview = build_threads_from_summary(date_str)
        policy["threads"] = threads
        policy["summary"] = overview
        payload = {
            "generatedAt": brief.get("generated_at", datetime.now().isoformat(timespec="seconds")),
            "newsDate": date_str,
            "news": build_news(brief),
            "aiNews": build_ai_news(brief),
            "aiTips": AI_TIPS,
            "policy": policy,
            "bookmarks": bookmarks,
            "bookmarkedLinks": bookmarked_links,
            "insights": insights,
            "insightLinks": insight_links,
        }

    js = "window.DASHBOARD_DATA = " + json.dumps(payload, ensure_ascii=False, indent=2) + ";\n"
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        f.write(js)

    # 注入数据到模板，生成自包含 index.html（双击即可打开，无外部依赖）
    if os.path.exists(TEMPLATE):
        with open(TEMPLATE, encoding="utf-8") as f:
            tpl = f.read()
        data_literal = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
        html = tpl.replace("__DATA_JSON__", data_literal)
        with open(INDEX, "w", encoding="utf-8") as f:
            f.write(html)

    print(f"[OK] 已生成 {OUT_FILE}")
    if os.path.exists(TEMPLATE):
        print(f"[OK] 已生成 {INDEX}")
    print(f"     简报日期: {date_str}")
    print(f"     新闻分组: {len(payload['news']['groups'])} 组 / {payload['news']['total']} 条")
    print(f"     AI新闻: {len(payload['aiNews'])} 条 / AI技巧: {len(payload['aiTips'])} 条")
    print(f"     政策速览: {len(payload['policy']['latest'])} 条 / 脉络: {len(payload['policy']['threads'])} 条")
    print(f"     我的收藏: {len(bookmarks)} 条")
    print(f"     我的启发: {len(insights)} 条")


if __name__ == "__main__":
    main()
