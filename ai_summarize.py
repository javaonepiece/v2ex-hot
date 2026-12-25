#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
读取 pending.json（v2ex_push.py collect 的产物），调用大模型完成：
  1) 中文标题；2) 过滤重复/同质/无实质内容的帖子（保留 8–20 条）；
  3) 每条 100–300 字、2–4 行的详细要点总结；4) ≤120 字的整体速览。
结果写入 ai_summaries.json，供 `python3 v2ex_push.py publish` 校验并发布。

模型配置（环境变量，均可选）：
  - 默认使用 GitHub Models（GitHub Actions 内置 GITHUB_TOKEN，需 workflow 声明 `models: read`）：
      base_url = https://models.github.ai/inference ，model = openai/gpt-4o-mini
  - 如果设置了 LLM_API_KEY，则改用该密钥对应的 OpenAI 兼容接口：
      LLM_BASE_URL 默认 https://api.deepseek.com/v1 ，LLM_MODEL 默认 deepseek-chat
  - LLM_BASE_URL / LLM_MODEL 可覆盖各自的默认值。

用法：
  python3 ai_summarize.py                 # 调模型生成并校验，写入 ai_summaries.json
  python3 ai_summarize.py --check <file>  # 只校验已有 ai_summaries.json（不调模型）
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PENDING_PATH = BASE_DIR / "pending.json"
AI_PATH = BASE_DIR / "ai_summaries.json"

TOP_N = 20
MIN_ITEMS, MAX_ITEMS = 8, 20
SUMMARY_MIN, SUMMARY_MAX = 100, 300
SUMMARY_MAX_LINE = 220
SUMMARY_MAX_LINES = 4
SUMMARY_MIN_LINES = 2
TITLE_MAX = 80
OVERVIEW_MAX = 120
MAX_ATTEMPTS = 4

SYSTEM_PROMPT = (
    "你是一名中文科技社区编辑，负责把 V2EX 热门榜整理成给中文读者直接阅读的每日速览。"
    "读者基本不会点开原帖，只看你写的总结就要能掌握帖子全貌。"
    "你只输出一个合法的 JSON 对象，不输出 Markdown 代码块或任何额外文字。"
)


def build_user_prompt(pending):
    items = []
    for it in pending.get("items", []):
        items.append({
            "rank": it.get("rank"),
            "title": it.get("title"),
            "node": it.get("node"),
            "published": it.get("published"),
            "replies": it.get("replies"),
            "content": (it.get("content") or "")[:2200],
            "reply_excerpts": (it.get("reply_excerpts") or [])[:4],
        })
    data_json = json.dumps(items, ensure_ascii=False, indent=1)
    when = pending.get("date") or pending.get("generated_at") or ""
    return f"""下面是 V2EX 热门榜（{when}）前 20 条帖子的抓取数据（JSON 数组）：每条包含 rank、原标题、节点、发布时间、回复数、原帖正文 content、回帖摘录 reply_excerpts。请据此完成本期速览。

【输出格式】只输出一个 JSON 对象，不要 Markdown 代码块、不要解释，结构严格为：
{{"overview":"本期整体速览","items":[{{"rank":1,"title":"中文标题","summary":"第1行要点\\n第2行要点\\n第3行要点"}}]}}

【overview】不超过 120 个字符：概括本期最热的几个话题和榜面特点（有明显新上榜/掉榜话题可提），不要空话套话。

【items 规则】
1. rank 直接沿用输入里的 rank，按升序排列；被过滤的帖子不写入 items；去重后保留 8–20 条。
2. 去重与过滤：同一事件、同一话题的重复发帖，或高度重合的讨论，只保留信息最全的一条；推广/广告/引流帖、正文极少且无实质信息的水帖（如只有一句宣泄、纯提问无背景）、同质化的泛情感提问帖应过滤。
3. title：自然准确的中文标题，概括核心信息，40 字以内。原帖标题已是中文的保留或润色；纯外文标题必须译为中文；产品名、型号、英文专名可保留（如 Claude Pro、GPT、DeepSeek、wechat-mcp）。不要敷衍照抄标题。
4. summary：每条 100–300 个字符（按字符数计，不含换行符），必须分 2–4 行，每行一个要点，行与行用 \\n 分隔；每行不超过 200 字；不要写「1.」「-」「•」之类的序号或项目符号。
5. 总结必须严格基于「content（原帖正文）」和「reply_excerpts（回帖摘录）」，禁止臆测、编造数字、型号、时间或经历。需要覆盖：
   - 楼主背景与诉求（是谁、为什么发帖、想解决什么）；
   - 具体问题或事件经过；
   - 关键数字、型号、时间、金额；
   - 楼主已经尝试过的做法（如有）；
   - 回帖的主要观点分歧与实用建议（如有；没有回帖就不写）。
   原帖没有正文或只有一两句时，必须写明「原帖正文极少/无正文，仅能结合标题与回帖判断」，不得只重复标题。
6. 禁止空话套话：不要写「引发热议」「值得关注」「网友们纷纷」「讨论热烈」之类，直接给事实和信息。
7. 语言客观中立、口语自然、信息密度高；个体纠纷、负面指控只提炼事实，不渲染；不要抄录优惠码、邀请链接、联系方式。
8. 如果某条 content 与 reply_excerpts 都为空（抓取失败），在总结里注明「原帖正文与回帖未能获取，仅能从标题判断」。

【输入数据】
{data_json}
"""


# ---------------------------------------------------------------- 模型调用

def llm_config():
    api_key = (os.environ.get("LLM_API_KEY") or "").strip()
    base = (os.environ.get("LLM_BASE_URL") or "").strip()
    model = (os.environ.get("LLM_MODEL") or "").strip()
    if api_key:
        base = base or "https://api.deepseek.com/v1"
        model = model or "deepseek-chat"
    else:
        api_key = (os.environ.get("GITHUB_TOKEN") or "").strip()
        base = base or "https://models.github.ai/inference"
        model = model or "openai/gpt-4o-mini"
        if not api_key:
            raise RuntimeError("缺少模型密钥：请设置 LLM_API_KEY，或在 GitHub Actions 中提供 GITHUB_TOKEN 并声明 models: read 权限")
    endpoint = base if base.rstrip("/").endswith("/chat/completions") else base.rstrip("/") + "/chat/completions"
    try:
        max_tokens = int((os.environ.get("LLM_MAX_TOKENS") or "6000").strip())
    except ValueError:
        max_tokens = 6000
    return {"endpoint": endpoint, "api_key": api_key, "model": model, "max_tokens": max_tokens}


def _post_json(url, payload, api_key, timeout):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "v2ex-hot-ai-summarize",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        raw = resp.read().decode("utf-8", "ignore")
    try:
        return json.loads(raw)
    except ValueError:
        raise RuntimeError(f"模型接口返回的不是 JSON（HTTP {status}，{len(raw)} 字节）：{raw[:200]!r}") from None


def call_llm(messages, cfg, timeout=300):
    """调用 OpenAI 兼容的 chat/completions 接口，返回助手文本。失败会抛出 RuntimeError（不含密钥）。"""
    last_err = None
    for variant in ({"response_format": {"type": "json_object"}}, {}):
        payload = {
            "model": cfg["model"],
            "messages": messages,
            "temperature": 0.4,
            "max_tokens": cfg["max_tokens"],
            "stream": False,
        }
        payload.update(variant)
        for attempt in range(3):
            try:
                obj = _post_json(cfg["endpoint"], payload, cfg["api_key"], timeout)
                choices = obj.get("choices") or []
                if not choices:
                    raise RuntimeError(f"模型响应缺少 choices：{str(obj)[:200]}")
                msg = choices[0].get("message") or {}
                content = (msg.get("content") or "").strip()
                if not content:
                    raise RuntimeError("模型返回了空内容")
                return content
            except urllib.error.HTTPError as e:
                body = ""
                try:
                    body = e.read().decode("utf-8", "ignore")[:400]
                except Exception:  # noqa: BLE001
                    pass
                last_err = f"模型接口 HTTP {e.code}: {body}"
                if e.code == 400 and "response_format" in payload:
                    # 该模型可能不支持 response_format，去掉该参数再试
                    break
                if e.code in (429, 500, 502, 503, 504):
                    time.sleep(4 * (attempt + 1))
                    continue
                raise RuntimeError(last_err) from None
            except Exception as e:  # noqa: BLE001
                last_err = f"模型接口调用失败：{type(e).__name__}: {e}"
                if "不是 JSON" in str(e):
                    raise RuntimeError(last_err) from None
                time.sleep(3 * (attempt + 1))
                continue
        else:
            continue
    raise RuntimeError(last_err or "模型接口调用失败")


# ---------------------------------------------------------------- 解析与校验

def _clean_inline(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _split_lines(raw):
    if isinstance(raw, list):
        parts = [str(x or "").strip() for x in raw]
    else:
        parts = [x.strip() for x in str(raw or "").replace("\r", "").split("\n")]
    parts = [re.sub(r"[ \t]+", " ", x).strip() for x in parts]
    return [x for x in parts if x]


def extract_json(text):
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.I)
    t = re.sub(r"\s*```$", "", t)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("响应中没有 JSON 对象")
    return json.loads(t[i : j + 1])


def validate_and_clean(data, pending_items):
    """按任务规则校验并规整模型输出。返回 (clean, errors, filtered_count)。"""
    errors = []
    by_rank = {it["rank"]: it for it in pending_items}
    if not isinstance(data, dict):
        return None, ["输出顶层必须是 JSON 对象"], 0

    overview = _clean_inline(data.get("overview"))
    if not overview:
        errors.append("缺少 overview")
    elif len(overview) > OVERVIEW_MAX:
        errors.append(f"overview 超过 {OVERVIEW_MAX} 字（当前 {len(overview)} 字），请压缩到 {OVERVIEW_MAX} 字以内")

    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        return None, errors + ["缺少 items 数组"], 0

    clean_items, used = [], set()
    for idx, raw in enumerate(raw_items, 1):
        if not isinstance(raw, dict):
            errors.append(f"items 第 {idx} 项不是对象")
            continue
        rank = raw.get("rank")
        if isinstance(rank, str) and rank.strip().isdigit():
            rank = int(rank.strip())
        if not isinstance(rank, int) or isinstance(rank, bool) or rank not in by_rank:
            errors.append(f"items 第 {idx} 项的 rank 非法：{raw.get('rank')!r}")
            continue
        if rank in used:
            errors.append(f"rank {rank} 重复出现")
            continue
        used.add(rank)
        src = by_rank[rank]
        orig_title = src["title"]
        title = _clean_inline(raw.get("title"))
        if not title:
            errors.append(f"rank {rank} 缺少 title")
            continue
        if len(title) > TITLE_MAX:
            errors.append(f"rank {rank} 的 title 超过 {TITLE_MAX} 字（{len(title)} 字）")
        has_cn = bool(re.search(r"[\u4e00-\u9fff]", title))
        if re.search(r"[A-Za-z]{4,}", title) and not has_cn:
            errors.append(f"rank {rank} 的 title 没有翻译成中文：{title}")
        if not has_cn and re.search(r"[A-Za-z]{4,}", orig_title):
            errors.append(f"rank {rank} 的原标题含外文，title 必须是中文译文：{title}")

        lines = _split_lines(raw.get("summary"))
        total = sum(len(x) for x in lines)
        if not (SUMMARY_MIN_LINES <= len(lines) <= SUMMARY_MAX_LINES):
            errors.append(f"rank {rank} 的 summary 需要分 {SUMMARY_MIN_LINES}–{SUMMARY_MAX_LINES} 行，当前 {len(lines)} 行")
        if total < SUMMARY_MIN:
            errors.append(f"rank {rank} 的 summary 过短（{total} 字），要求 {SUMMARY_MIN}–{SUMMARY_MAX} 字")
        elif total > SUMMARY_MAX:
            errors.append(f"rank {rank} 的 summary 过长（{total} 字），请压缩到 {SUMMARY_MIN}–{SUMMARY_MAX} 字")
        long_lines = [len(x) for x in lines if len(x) > SUMMARY_MAX_LINE]
        if long_lines:
            errors.append(f"rank {rank} 的 summary 单行超过 {SUMMARY_MAX_LINE} 字（{long_lines}），请拆分为更多行")
        joined = "".join(lines).casefold()
        if joined and (joined == title.casefold() or joined == orig_title.casefold()):
            errors.append(f"rank {rank} 的 summary 只是重复标题")
        clean_items.append({"rank": rank, "title": title, "summary": "\n".join(lines)})

    if not (MIN_ITEMS <= len(clean_items) <= MAX_ITEMS):
        errors.append(f"去重后条目数应为 {MIN_ITEMS}–{MAX_ITEMS} 条，当前 {len(clean_items)} 条")
    clean_items.sort(key=lambda x: x["rank"])
    return {"overview": overview, "items": clean_items}, errors, TOP_N - len(clean_items)


def format_errors(errors, limit=25):
    shown = errors[:limit]
    more = "" if len(errors) <= limit else f"\n……还有 {len(errors) - limit} 条问题"
    return "\n".join(f"- {e}" for e in shown) + more


def generate(pending):
    pending_items = pending.get("items") or []
    if len(pending_items) != TOP_N:
        raise RuntimeError(f"pending.json 应有 {TOP_N} 条，实际 {len(pending_items)} 条")
    cfg = llm_config()
    print(f"MODEL endpoint={cfg['endpoint']} model={cfg['model']}")
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": build_user_prompt(pending)},
    ]
    last_errors = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"ATTEMPT {attempt}/{MAX_ATTEMPTS} ...", flush=True)
        text = call_llm(messages, cfg)
        try:
            data = extract_json(text)
        except Exception as e:  # noqa: BLE001
            last_errors = [f"输出不是合法 JSON：{e}。请严格只输出一个 JSON 对象，字符串里的换行写成 \\n"]
            messages = messages + [
                {"role": "assistant", "content": text[:6000]},
                {"role": "user", "content": "上面的输出无法解析为 JSON：\n" + format_errors(last_errors) + "\n请重新输出完整的合法 JSON（只输出 JSON 本身）。"},
            ]
            continue
        clean, errors, filtered = validate_and_clean(data, pending_items)
        if not errors and clean:
            print(f"VALID items={len(clean['items'])} filtered={filtered} overview_len={len(clean['overview'])}")
            return clean
        last_errors = errors
        print(f"INVALID attempt={attempt} errors={len(errors)}: {errors[:3]}", flush=True)
        messages = messages + [
            {"role": "assistant", "content": text[:6000]},
            {"role": "user", "content": "上面的输出有以下问题，请逐一修正后重新输出完整的 JSON（仍然只输出 JSON 对象本身，不要解释）：\n" + format_errors(errors)},
        ]
    raise RuntimeError("模型输出经多次修正仍未通过校验：" + format_errors(last_errors, 8))


def main():
    ap = argparse.ArgumentParser(description="调用大模型生成 V2EX 热榜中文标题与详细总结 -> ai_summaries.json")
    ap.add_argument("--check", metavar="FILE", help="只校验已有的 ai_summaries.json，不调用模型")
    args = ap.parse_args()

    try:
        pending = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
        pending_items = pending.get("items") or []
        if len(pending_items) != TOP_N:
            raise RuntimeError(f"pending.json 应有 {TOP_N} 条，实际 {len(pending_items)} 条")
        if args.check:
            data = json.loads(Path(args.check).read_text(encoding="utf-8"))
            clean, errors, filtered = validate_and_clean(data, pending_items)
            if errors:
                print("CHECK FAILED:\n" + format_errors(errors, 40), file=sys.stderr)
                sys.exit(1)
            print(f"CHECK OK items={len(clean['items'])} filtered={filtered} overview_len={len(clean['overview'])}")
            return
        clean = generate(pending)
        AI_PATH.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        overview = clean["overview"]
        print(f"AI_SUMMARY_OK items={len(clean['items'])} filtered={TOP_N - len(clean['items'])} overview_len={len(overview)}")
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()