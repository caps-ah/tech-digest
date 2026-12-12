# tech-digest：个人前沿信息简报

每天抓取 RSS / arXiv / GitHub releases，LLM 打分并写中文摘要，输出 RSS 2.0 到 GitHub Pages。
本项目不发邮件，邮件投递由外部 RSS-to-Email 服务订阅 feed 完成。

## 开始任务前
1. 先读 docs/status.md 和 docs/map.md，只打开相关源码。
2. 文档与代码冲突时以代码为准，并修正文档。
3. 遇到"为什么这样设计"的问题，或打算修改既有设计时，先查 docs/decisions.md。
4. 运行 git log origin/main..HEAD，若有未推送的提交，在汇报进度时提醒我；不要假设线上已是最新代码。

## 命令
- 离线单测（不联网）：.venv/bin/python -m unittest -v test_digest.py
- 本地干跑：set -a && . ./.env && set +a && .venv/bin/python main.py --dry-run
  （不写 seen.json 和 public/feed.xml，只输出 out_feed.xml）
- 不调用 LLM：.venv/bin/python main.py --dry-run --no-llm
- 线上：GitHub Actions（.github/workflows/daily.yml），每天 UTC 23:30，可手动触发

## 硬性规则
- 密钥只从环境变量读取（GEMINI_API_KEY、MIMO_TOKEN_PLAN_SETTING 等），
  不得出现在代码、配置、日志、feed 里。
- 每日管道里的 LLM 只做"文本进、JSON 出"，不得开启任何工具（含联网搜索）。
- "什么算重要"写在 config.yaml 的 profile 里，不要硬编码规则；关键词匹配只作降级兜底。
- 依赖保持精简（feedparser、pyyaml、google-genai、requests），不引入重型框架。
- 未经我明确要求，不得推送代码、创建或修改 Token、改 Secrets。改完先给 diff 和 dry-run 日志，等我确认。
- 不提交 .env、out_feed.xml。

## 工作流
5. 改动较大时先给方案，我确认后再写代码。
6. 结束时运行测试，更新 docs/status.md：改了什么、验证了什么、还有什么没做。
7. 模块结构变化时更新 docs/map.md；做了重要决定或修了难查的问题时记入 docs/decisions.md。
8. 不同意既有决定时，先说明理由并问我，不要直接推翻。
9. 两个 AI 不同时改代码：一个做完并 git commit 后，另一个再接手。
