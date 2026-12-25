# V2EX 热榜 Top20

每天 08:00–20:00 的整点，抓取 [V2EX 热门](https://global.v2ex.co/?tab=hot) 前 20 条非推广节点的标题与正文，由 AI 译为中文标题、过滤重复/同质帖子并写出详细要点总结（读者不看原帖也能掌握要点），更新到 GitHub Pages；每天 09:00–18:00 的班次同时发送钉钉卡片消息。

- 展示页面：https://javaonepiece.github.io/v2ex-hot/
- 每次执行都会生成独立历史快照：`history/YYYYMMDD-HHMMSS.html`，首页只展示最新一期
- 重复/同质话题会被过滤，去重后保留 8–20 条；每条总结 100–300 字、分 2–4 行要点
- 钉钉卡片展示前 5 条中文标题，点击任一标题或按钮跳转到**本期独立快照页**，不同时间段的卡片看到各自时间段的详情
- 每期同时登记进仓库根目录 `feed.json`，供新闻合集 https://javaonepiece.github.io/news-hub/ 读取
- 调度：**GitHub Actions**（`.github/workflows/v2ex-hourly.yml`），cron `0 0-12 * * *`（UTC，即北京时间每天 08:00–20:00 每个整点，共 13 次/天）

## GitHub Actions 自动执行

工作流 `v2ex-hourly.yml` 每次运行依次执行三步：

```bash
python3 v2ex_push.py collect     # 抓取榜单与正文 -> pending.json
python3 ai_summarize.py          # 调用大模型生成中文标题、去重、详细总结 -> ai_summaries.json
python3 v2ex_push.py publish     # 生成快照页与首页并提交、登记 feed.json，09–18 点发钉钉卡片
```

仓库需配置：

| 名称 | 类型 | 说明 |
| --- | --- | --- |
| `DINGTALK_WEBHOOK` | Secret | 钉钉机器人 Webhook（脚本自动加签） |
| `DINGTALK_SECRET` | Secret | 钉钉机器人加签密钥 |
| `LLM_API_KEY` | Secret（可选） | 配置后改用该密钥的 OpenAI 兼容接口，不配则默认用 GitHub Models（内置 `GITHUB_TOKEN`，`models: read` 权限） |
| `LLM_BASE_URL` / `LLM_MODEL` | Variable（可选） | 覆盖模型接口地址 / 模型名。默认 GitHub Models：`openai/gpt-4o-mini`；用 `LLM_API_KEY` 时默认 `https://api.deepseek.com/v1` + `deepseek-chat` |
| `PAGES_URL` | Variable（可选） | 自定义域名时使用，默认 `https://<owner>.github.io/<repo>` |

- 工作流支持 `workflow_dispatch` 手动触发；勾选 `dry_run` 时只抓取并生成 AI 总结做本地预览，不提交、不发钉钉。
- `GITHUB_TOKEN` 已具备 `contents: write`，`v2ex_push.py publish` 直接通过 GitHub API 提交 `history/…html`、`index.html` 与 `feed.json`（单次原子 commit），不再依赖本机 `gh` 登录态。
- `config.json` 不入库，由工作流运行时根据 Secrets 生成；`pending.json`、`ai_summaries.json`、日志与快照等产物随运行记录上传为 Artifact（保留 7 天）。
- GitHub Actions 的定时触发为尽力而为，整点班次可能有几分钟到十几分钟的排队延迟，属正常现象。

## 本地手动执行（备用）

```bash
python3 v2ex_push.py collect   # 抓取榜单与正文 -> pending.json
python3 ai_summarize.py        # 调用模型生成中文标题与总结 -> ai_summaries.json（或由 AI 助手直接撰写）
python3 v2ex_push.py publish   # 生成页面、发布 GitHub Pages、登记 feed 并发送钉钉卡片
```

`config.json` 保存钉钉机器人和 GitHub 仓库配置，仅保留在运行环境中，不纳入版本管理。