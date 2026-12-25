# V2EX 热榜 Top20

每天 09:00–18:00 的整点，抓取 [V2EX 热门](https://global.v2ex.co/?tab=hot) 前 20 条标题与正文，生成 AI 总结，更新到 GitHub Pages，并发送钉钉卡片消息。

- 展示页面：https://javaonepiece.github.io/v2ex-hot/
- 每次执行都会生成独立历史快照：`history/YYYYMMDD-HHMMSS.html`，首页只展示最新一期
- 钉钉卡片展示前 5 条标题，点击任一标题或按钮跳转到**本期独立快照页**，不同时间段的卡片看到各自时间段的详情
- 调度：`0 9-18 * * *`（Asia/Shanghai，每天 09:00–18:00 每个整点，共 10 次/天）

## 本地脚本

```bash
python3 v2ex_push.py collect   # 抓取榜单与正文 -> pending.json
# 由 AI 读取 pending.json，写入 ai_summaries.json
python3 v2ex_push.py publish   # 生成页面、发布 GitHub Pages、发送钉钉卡片
```

`config.json` 保存钉钉机器人和 GitHub 仓库配置，仅保留在运行环境中，不纳入版本管理。