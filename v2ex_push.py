#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V2EX 热门 Top20 -> AI 总结 -> GitHub Pages -> 钉钉卡片

分两步执行（由定时任务 agent 在中间生成 AI 总结）：
  1) python3 v2ex_push.py collect
     抓取 https://global.v2ex.co/?tab=hot 前 20 个标题及对应主题正文/前几条回复，
     写入 pending.json。
  2) 由 AI 阅读 pending.json，写入 ai_summaries.json：
     {"overview": "本期整体速览", "summaries": ["第1条总结", ... 共20条]}
  3) python3 v2ex_push.py publish
     校验总结 -> 生成"本期独立快照页 history/时间.html"并同步更新首页
     -> 发布 GitHub Pages -> 等待快照页生效 -> 发送指向该快照的钉钉 actionCard。

可选参数：
  publish --skip-publish  只生成本地 index.html，不提交 GitHub、不发钉钉
  publish --skip-send     发布但不发钉钉（测试页面）
"""

import argparse
import base64
import hashlib
import hmac
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
PENDING_PATH = BASE_DIR / "pending.json"
AI_PATH = BASE_DIR / "ai_summaries.json"
HTML_PATH = BASE_DIR / "index.html"
CARD_PATH = BASE_DIR / "last_card.md"
LOG_PATH = BASE_DIR / "v2ex_push.log"

HOT_URL = "https://global.v2ex.co/?tab=hot"
SITE_BASE = "https://global.v2ex.co"
TOP_N = 20
CN_TZ = timezone(timedelta(hours=8))

UA = "Mozilla/5.0"

MARKDOWN_SPECIAL = r"[]()#*_~`>|\\"


def now_cn():
    return datetime.now(CN_TZ)


def log(line):
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"[{now_cn().strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")


def http_get(url, timeout=25, retries=2):
    last_err = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
                    "Cache-Control": "no-cache",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return raw.decode("utf-8", errors="ignore")
        except Exception as e:  # noqa: BLE001
            last_err = e
            if i < retries:
                time.sleep(1.2 * (i + 1))
    raise RuntimeError(f"GET 失败 {url}: {last_err}")


def clean_inline(s, max_len=None):
    s = re.sub(r"\s+", " ", (s or "")).strip()
    if max_len and len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def clean_multiline(s, max_len=None):
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in s.split("\n")]
    lines = [line for line in lines if line]
    out = "\n".join(lines)
    if max_len and len(out) > max_len:
        out = out[: max_len - 1].rstrip() + "…"
    return out


def md_escape(s):
    return "".join(("\\" + ch) if ch in MARKDOWN_SPECIAL else ch for ch in s)


# ---------------------------------------------------------------- collect

def parse_hot(html_text):
    soup = BeautifulSoup(html_text, "html.parser")
    items, seen = [], set()
    for cell in soup.select(".cell.item"):
        a = cell.select_one(".item_title a.topic-link") or cell.select_one("a.topic-link")
        if not a:
            continue
        m = re.search(r"/t/(\d+)", a.get("href", ""))
        if not m:
            continue
        tid = m.group(1)
        if tid in seen:
            continue
        seen.add(tid)
        title = clean_inline(a.get_text(" ", strip=True))
        if not title:
            continue

        node_el = cell.select_one("a.node")
        author_el = cell.select_one(".topic_info a[href^='/member/']")
        time_el = cell.select_one(".topic_info span[title]")
        info_text = clean_inline(cell.select_one(".topic_info").get_text(" ", strip=True)) if cell.select_one(".topic_info") else ""
        rm = re.search(r"(\d+)\s+repl(?:y|ies)", info_text, re.I)
        node = clean_inline(node_el.get_text(" ", strip=True)) if node_el else ""
        author = clean_inline(author_el.get_text(" ", strip=True)) if author_el else ""
        published = clean_inline(time_el.get("title", "")) if time_el else ""

        items.append({
            "rank": len(items) + 1,
            "id": tid,
            "title": title,
            "url": f"{SITE_BASE}/t/{tid}",
            "node": node,
            "author": author,
            "published": published,
            "replies": int(rm.group(1)) if rm else None,
            "content": "",
            "reply_excerpts": [],
        })
        if len(items) >= TOP_N:
            break
    return items


def parse_topic(html_text):
    soup = BeautifulSoup(html_text, "html.parser")
    content_el = soup.select_one(".topic_content") or soup.select_one(".markdown_body")
    content = clean_multiline(content_el.get_text("\n", strip=True), 2000) if content_el else ""
    replies = []
    for el in soup.select(".reply_content")[:4]:
        txt = clean_inline(el.get_text(" ", strip=True), 180)
        if txt:
            replies.append(txt)
    return content, replies


def fetch_detail(item):
    try:
        page = http_get(item["url"], timeout=25, retries=1)
        content, replies = parse_topic(page)
        item["content"] = content
        item["reply_excerpts"] = replies
        item.pop("detail_error", None)
    except Exception as e:  # noqa: BLE001
        item["detail_error"] = clean_inline(str(e), 180)
    return item


def do_collect():
    now = now_cn()
    hot_html = http_get(HOT_URL)
    items = parse_hot(hot_html)
    if len(items) < TOP_N:
        raise RuntimeError(f"热榜仅解析到 {len(items)} 条，不足 {TOP_N} 条")

    with ThreadPoolExecutor(max_workers=5) as ex:
        items = list(ex.map(fetch_detail, items))

    pending = {
        "generated_at": now.isoformat(),
        "date": now.strftime("%Y-%m-%d %H:%M"),
        "source": HOT_URL,
        "count": len(items),
        "items": items,
    }
    PENDING_PATH.write_text(json.dumps(pending, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = sum(1 for it in items if it.get("content"))
    fail = [it["rank"] for it in items if it.get("detail_error")]
    log(f"COLLECT count={len(items)} content_ok={ok} detail_fail={fail}")
    print(f"COLLECTED count={len(items)} content_ok={ok} detail_fail={fail}")
    for it in items:
        excerpt = clean_inline(it.get("content", ""), 70)
        print(f"{it['rank']}. [{it.get('node','')}] {it['title']} | 正文字数={len(it.get('content',''))}" + (f" | {excerpt}" if excerpt else " | （原帖无正文/抓取失败，仅标题）"))


# ---------------------------------------------------------------- AI 总结校验

def load_pending():
    if not PENDING_PATH.exists():
        raise RuntimeError("缺少 pending.json，请先运行 python3 v2ex_push.py collect")
    data = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
    items = data.get("items") or []
    if len(items) != TOP_N:
        raise RuntimeError(f"pending.json 应有 {TOP_N} 条，实际 {len(items)} 条")
    return data


def load_ai_output(items):
    if not AI_PATH.exists():
        raise RuntimeError("缺少 ai_summaries.json，请先由 AI 生成 20 条总结后写入该文件")
    data = json.loads(AI_PATH.read_text(encoding="utf-8"))
    overview = ""
    summaries = data
    if isinstance(data, dict):
        overview = clean_inline(str(data.get("overview") or ""), 180)
        summaries = data.get("summaries")
    if not isinstance(summaries, list):
        raise RuntimeError("ai_summaries.json 格式错误：summaries 应为长度 20 的数组")
    if len(summaries) < TOP_N:
        raise RuntimeError(f"ai_summaries.json 只有 {len(summaries)} 条总结，需要 {TOP_N} 条")

    clean = []
    for i, raw in enumerate(summaries[:TOP_N], 1):
        if isinstance(raw, dict):
            raw = raw.get("summary") or ""
        s = clean_inline(str(raw or ""), 150)
        if len(s) < 8:
            raise RuntimeError(f"第 {i} 条 AI 总结过短或为空")
        if s == clean_inline(items[i - 1]["title"]):
            raise RuntimeError(f"第 {i} 条 AI 总结只是重复标题，请补充真正的总结")
        clean.append(s)
    if not overview:
        overview = "本期精选 V2EX 热门讨论，按热度整理 Top 20 条，并附逐条 AI 内容总结。"
    return overview, clean


# ---------------------------------------------------------------- GitHub Pages

def github_config():
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    g = cfg.get("github") or {}
    if not g.get("repo") or not g.get("pages_url"):
        raise RuntimeError("config.json 缺少 github.repo / github.pages_url")
    return g


def gh_token():
    # 优先读取 gh CLI 的登录凭证（已验证可发布本仓库），不打印、不外传
    p = Path(os.path.expanduser("~/.config/gh/hosts.yml"))
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("oauth_token:"):
                tok = line.split(":", 1)[1].strip().strip('"').strip("'")
                if tok:
                    return tok
    env_tok = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    raise RuntimeError("未找到 GitHub 登录凭证")


def github_request(method, path, body=None, timeout=25):
    token = gh_token()
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        "https://api.github.com" + path,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "v2ex-hot-push",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(f"GitHub {method} {path} HTTP {e.code}: {detail}") from None


def publish_site(files, message):
    """用一个原子 commit 同时更新多个文件，避免首页与本期快照不同步。"""
    g = github_config()
    repo, branch = g["repo"], g.get("branch", "main")
    branch_path = urllib.parse.quote(branch, safe="")
    last_err = None
    for attempt in range(3):
        try:
            ref = github_request("GET", f"/repos/{repo}/git/ref/heads/{branch_path}")
            parent_sha = ref["object"]["sha"]
            parent = github_request("GET", f"/repos/{repo}/git/commits/{parent_sha}")
            base_tree = parent["tree"]["sha"]

            entries = []
            for path, content in files.items():
                blob = github_request("POST", f"/repos/{repo}/git/blobs", {
                    "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                    "encoding": "base64",
                })
                entries.append({
                    "path": path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob["sha"],
                })

            tree = github_request("POST", f"/repos/{repo}/git/trees", {
                "base_tree": base_tree,
                "tree": entries,
            })
            commit = github_request("POST", f"/repos/{repo}/git/commits", {
                "message": message,
                "tree": tree["sha"],
                "parents": [parent_sha],
            })
            github_request("PATCH", f"/repos/{repo}/git/refs/heads/{branch_path}", {
                "sha": commit["sha"],
                "force": False,
            })
            return commit["sha"][:7]
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise last_err or RuntimeError("GitHub 页面发布失败")


def wait_for_page(page_url, build_id, timeout=90):
    sep = "&" if "?" in page_url else "?"
    url = f"{page_url}{sep}v={build_id}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            page = http_get(url, timeout=15, retries=0)
            if f'name="v2ex-build-id" content="{build_id}"' in page:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3)
    return False


# ---------------------------------------------------------------- 页面 & 卡片

def build_page(pending, overview, summaries, build_id, now):
    ts = now.strftime("%Y-%m-%d %H:%M")
    cards = []
    for it, summary in zip(pending["items"], summaries):
        title = html.escape(it["title"], quote=False)
        url = html.escape(it["url"], quote=True)
        node = html.escape(it.get("node") or "V2EX", quote=False)
        meta_parts = []
        if it.get("author"):
            meta_parts.append("@" + it["author"])
        if it.get("published"):
            meta_parts.append(it["published"])
        if it.get("replies") is not None:
            meta_parts.append(f"{it['replies']} 回复")
        meta = html.escape(" · ".join(meta_parts), quote=False)
        summary_html = html.escape(summary, quote=False)
        content = it.get("content") or ""
        if content:
            excerpt = html.escape(content[:600] + ("…" if len(content) > 600 else ""), quote=False)
            detail = (
                f'<details class="origin"><summary>查看原帖摘录</summary>'
                f'<p>{excerpt}</p></details>'
            )
        else:
            detail = ""
        cards.append(f'''    <article class="item">
      <div class="rank">{it['rank']:02d}</div>
      <div class="body">
        <div class="topline"><span class="node">{node}</span></div>
        <h2><a href="{url}" target="_blank" rel="noopener">{title}</a></h2>
        <div class="meta">{meta}</div>
        <div class="summary"><span class="ai-badge">AI 总结</span><p>{summary_html}</p></div>
        {detail}
        <a class="source-link" href="{url}" target="_blank" rel="noopener">查看 V2EX 原帖 →</a>
      </div>
    </article>''')
    items_html = "\n".join(cards)
    overview_html = html.escape(overview, quote=False)
    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="v2ex-build-id" content="{build_id}">
<title>V2EX 热榜 Top{TOP_N} · {ts}</title>
<style>
  :root {{ color-scheme: light; --ink:#172033; --muted:#6b7688; --line:#e7eaf0; --brand:#1f6feb; --bg:#f3f5f8; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; background:linear-gradient(180deg,#eef3fb 0,#f5f6f8 300px,#f5f6f8 100%); color:var(--ink); font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Noto Sans CJK SC",sans-serif; }}
  .wrap {{ max-width:800px; margin:0 auto; padding:0 14px 36px; }}
  header {{ padding:28px 4px 18px; }}
  .kicker {{ display:inline-flex; align-items:center; gap:7px; font-size:12px; font-weight:700; letter-spacing:.08em; color:#0b57d0; background:#e7f0ff; padding:5px 10px; border-radius:999px; }}
  h1 {{ margin:10px 0 6px; font-size:28px; letter-spacing:-.02em; }}
  .sub {{ margin:0; font-size:13px; color:var(--muted); line-height:1.7; }}
  .overview {{ background:linear-gradient(135deg,#172554,#1d4ed8); color:#fff; border-radius:16px; padding:17px 18px; box-shadow:0 10px 28px rgba(29,78,216,.20); }}
  .overview .label {{ font-size:12px; font-weight:700; letter-spacing:.08em; opacity:.82; margin-bottom:6px; }}
  .overview p {{ margin:0; font-size:15px; line-height:1.75; }}
  .list-head {{ display:flex; align-items:center; justify-content:space-between; margin:24px 4px 4px; }}
  .list-head h2 {{ margin:0; font-size:17px; }}
  .list-head span {{ font-size:12px; color:var(--muted); }}
  .item {{ display:flex; gap:12px; background:#fff; border:1px solid var(--line); border-radius:15px; padding:15px; margin-top:12px; box-shadow:0 2px 8px rgba(23,32,51,.04); }}
  .rank {{ flex:none; width:36px; height:36px; border-radius:11px; background:#f0f4ff; color:#1d4ed8; font-weight:800; font-size:15px; display:flex; align-items:center; justify-content:center; }}
  .body {{ min-width:0; flex:1; }}
  .node {{ display:inline-block; font-size:11px; font-weight:700; color:#475569; background:#f1f5f9; padding:2px 8px; border-radius:999px; }}
  h2 {{ margin:7px 0 4px; font-size:16px; line-height:1.55; font-weight:700; }}
  h2 a {{ color:var(--ink); text-decoration:none; }}
  h2 a:hover {{ color:var(--brand); }}
  .meta {{ font-size:12px; color:#8a94a6; line-height:1.5; word-break:break-word; }}
  .summary {{ margin-top:10px; padding:10px 12px; background:#f7faff; border:1px solid #e5edff; border-radius:10px; }}
  .ai-badge {{ display:inline-block; font-size:10px; font-weight:800; color:#1d4ed8; letter-spacing:.05em; margin-bottom:4px; }}
  .summary p {{ margin:0; font-size:14px; line-height:1.72; color:#334155; }}
  .origin {{ margin-top:9px; font-size:12.5px; color:#64748b; }}
  .origin summary {{ cursor:pointer; user-select:none; }}
  .origin p {{ margin:7px 0 0; padding:8px 10px; background:#fafafa; border-radius:8px; white-space:pre-wrap; line-height:1.65; color:#5b6576; }}
  .source-link {{ display:inline-block; margin-top:9px; font-size:12.5px; color:var(--brand); text-decoration:none; }}
  footer {{ margin-top:22px; text-align:center; font-size:12px; color:#8a94a6; line-height:1.7; }}
  @media (max-width:520px) {{
    header {{ padding-top:22px; }}
    h1 {{ font-size:24px; }}
    .item {{ padding:13px; gap:9px; border-radius:13px; }}
    .rank {{ width:31px; height:31px; font-size:13px; border-radius:9px; }}
    h2 {{ font-size:15px; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="kicker">V2EX · HOT TOP {TOP_N}</div>
    <h1>V2EX 热榜 Top {TOP_N}</h1>
    <p class="sub">更新于 {ts}（北京时间） · 每天 09:00–18:00 每小时自动更新<br>数据来源：global.v2ex.co 热门榜 · 标题与内容由 AI 提炼</p>
  </header>

  <section class="overview">
    <div class="label">AI 本期速览</div>
    <p>{overview_html}</p>
  </section>

  <div class="list-head">
    <h2>热门讨论</h2>
    <span>共 {TOP_N} 条 · 点击标题查看原帖</span>
  </div>

  <main>
{items_html}
  </main>

  <footer>本页为 {ts}（北京时间）的独立快照，后续更新不会覆盖<br>由定时任务自动抓取、AI 总结并发布到 GitHub Pages · 构建 {build_id}</footer>
</div>
</body>
</html>
'''


def build_card_text(pending, now, page_url, n_head=5):
    ts = now.strftime("%m-%d %H:%M")
    lines = [f"### V2EX 热榜 Top{TOP_N} · {ts}", ""]
    for it in pending["items"][:n_head]:
        title = md_escape(clean_inline(it["title"], 70))
        lines.append(f"**{it['rank']}.** [{title}]({page_url})")
        lines.append("")
    lines.append("完整 20 条标题与 AI 总结已更新，点击任一标题或下方按钮查看。")
    return "\n".join(lines)


def dingtalk_config():
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    webhook, secret = cfg.get("webhook", ""), cfg.get("secret", "")
    if not webhook.startswith("https://oapi.dingtalk.com/robot/send?"):
        raise RuntimeError("钉钉 Webhook 格式不正确")
    if not secret.startswith("SEC"):
        raise RuntimeError("钉钉加签密钥格式不正确")
    return webhook, secret


def signed_url(webhook, secret):
    ts = str(int(time.time() * 1000))
    string_to_sign = f"{ts}\n{secret}"
    sign = base64.b64encode(
        hmac.new(secret.encode(), string_to_sign.encode(), digestmod=hashlib.sha256).digest()
    ).decode()
    sep = "&" if "?" in webhook else "?"
    return f"{webhook}{sep}timestamp={urllib.parse.quote_plus(ts)}&sign={urllib.parse.quote_plus(sign)}"


def send_dingtalk_card(title, text, btn_title, btn_url):
    webhook, secret = dingtalk_config()
    payload = json.dumps(
        {
            "msgtype": "actionCard",
            "actionCard": {
                "title": title,
                "text": text,
                "btnOrientation": "0",
                "singleTitle": btn_title,
                "singleURL": btn_url,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        signed_url(webhook, secret),
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if result.get("errcode") != 0:
        raise RuntimeError(f"钉钉返回 errcode={result.get('errcode')} errmsg={result.get('errmsg')}")
    return result


def do_publish(skip_publish=False, skip_send=False):
    pending = load_pending()
    overview, summaries = load_ai_output(pending["items"])
    now = now_cn()
    run_id = now.strftime("%Y%m%d-%H%M%S")
    build_id = run_id
    snapshot_path = f"history/{run_id}.html"
    g = github_config()
    snapshot_url = g["pages_url"].rstrip("/") + f"/{snapshot_path}"
    page_html = build_page(pending, overview, summaries, build_id, now)

    HTML_PATH.write_text(page_html, encoding="utf-8")
    snapshot_file = BASE_DIR / snapshot_path
    snapshot_file.parent.mkdir(parents=True, exist_ok=True)
    snapshot_file.write_text(page_html, encoding="utf-8")

    if skip_publish:
        log(f"PREVIEW build_id={build_id} bytes={len(page_html.encode('utf-8'))} snapshot={snapshot_path}")
        print(f"PREVIEW OK {HTML_PATH} build_id={build_id} snapshot={snapshot_url}")
        return

    commit = publish_site(
        {snapshot_path: page_html, "index.html": page_html},
        f"update V2EX hot page {now.strftime('%Y-%m-%d %H:%M')} [{run_id}]",
    )
    log(f"PAGE published commit={commit} build_id={build_id} snapshot={snapshot_path}")
    page_live = wait_for_page(snapshot_url, build_id, timeout=90)
    log(f"PAGE live_check build_id={build_id} url={snapshot_url} live={page_live}")

    if skip_send:
        print(f"PUBLISHED commit={commit} build_id={build_id} live={page_live} snapshot={snapshot_url} (skip send)")
        return

    # 卡片必须指向本期独立快照，后续更新首页不会改变该卡片看到的详情
    btn_url = snapshot_url
    card_text = build_card_text(pending, now, btn_url, 5)
    CARD_PATH.write_text(card_text, encoding="utf-8")
    title = f"V2EX 热榜 Top{TOP_N} · {now.strftime('%m-%d %H:%M')}"
    send_dingtalk_card(title, card_text, "查看本期完整榜单与 AI 总结", btn_url)
    line = f"OK build_id={build_id} commit={commit} live={page_live} card_url={btn_url}"
    log(line)
    print(line)


def main():
    ap = argparse.ArgumentParser(description="V2EX 热榜 Top20 AI 总结、GitHub Pages 发布与钉钉卡片推送")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("collect", help="抓取 V2EX 热榜 Top20 与正文，写入 pending.json")
    p_pub = sub.add_parser("publish", help="生成页面、发布 GitHub Pages 并发送钉钉卡片")
    p_pub.add_argument("--skip-publish", action="store_true", help="只生成本地 index.html 预览")
    p_pub.add_argument("--skip-send", action="store_true", help="不发送钉钉卡片")
    args = ap.parse_args()

    try:
        if args.cmd == "collect":
            do_collect()
        elif args.cmd == "publish":
            do_publish(skip_publish=args.skip_publish, skip_send=args.skip_send)
        else:
            ap.print_help()
            sys.exit(2)
    except Exception as e:  # noqa: BLE001
        log(f"ERROR {type(e).__name__}: {e}")
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()