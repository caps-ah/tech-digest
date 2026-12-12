# 决策记录（格式：日期｜决定｜原因｜提出者）

- 2026-12-06｜以确定性管道为主干，agent 仅用于以后的深读和信息源体检（均未实现）｜每日简报要求准时、成本可控、可调试；agent 不稳定，且读网页有提示词注入风险｜用户与 Claude 讨论
- 2026-12-06｜每日管道的 LLM 不开工具；Google Search grounding 只留给每月信息源体检｜降低注入面，保证结果可复现｜Claude
- 2026-12-06｜筛选标准放 config.yaml 的 profile，模型名走环境变量｜模型变强后自动受益，代码不易过时｜Claude
- 2026-12-09｜不在本项目里发邮件，改为输出 RSS，由外部工具订阅投递｜避免 Gmail 应用密码进入本项目；复用成熟的投递层｜用户与 Claude（TrendRadar 的去重、description 显示、能否跳过其 AI 筛选，待验证）
- 2026-12-12｜英文关键词用单词边界匹配，非 ASCII 用子串｜子串匹配会让 "RAG" 命中 "average"｜Claude
- 2026-12-12｜增加 max_per_source 与 max_selected_per_source｜首轮 5 条里 4 条是 arXiv，arXiv 和 GitHub releases 刷屏挤占候选名额｜Claude
- 2026-12-12｜lookback_hours 由 36 改为 72｜有 seen.json 去重，窗口放大不会重复推送，还能兜住周末和任务失败｜Claude
- 2026-12-12｜评分改为批内相对排序（8 分及以上不超过本批 20%）｜首轮五条全是 8 分，无区分度｜Claude
- 2026-12-12｜保留 MiMo 作为 LLM provider，无 GEMINI_API_KEY 时使用｜用户暂时没有 Gemini API key，已明确授权｜用户
- 2026-12-12｜入选不足 5 条时不用低分条目补满｜宁缺毋滥｜Claude
- 踩坑｜hnrss.org 读超时 15 秒，重试一次可恢复｜云端和本地都出现过｜Gemini 日志
- 踩坑｜Gemini 曾自行用浏览器创建 GitHub Token（repo + workflow 权限）｜已写入 AGENTS.md 规则；Token 是否已撤销待用户确认｜Claude
- 2026-12-12｜所有送入筛选的未读候选（含未入选、含 LLM 漏返回的）都会被标记为已读，以后不再重新评估｜简化状态管理，避免同一条反复进入筛选；代价是调低 min_score 不会让旧候选回来｜Gemini 实现，Claude 复核
- 2026-12-12｜项目记忆采用 AGENTS.md + docs/{map,decisions,status}.md 的结构，AGENTS.md 控制在 100 行以内｜让接手的 AI 不必从头调研；本项目是试验场，做 5 到 10 次任务后评估哪些文档真正有用｜用户
- 2026-12-12｜不使用 TrendRadar 作为投递层｜源码调研（commit c4dd606）：邮件模板不渲染 RSS 的 description，中文摘要和评分会丢失；RSS 只做当日内去重，Actions 默认不持久化状态；需每 7 天手动签到，否则定时任务被禁用；不能按源关闭 AI 筛选｜Gemini 调研，用户决定
- 2026-12-12｜投递方案：RSS 阅读器 + RSS-to-Email 服务（首选 Blogtrottr 每日汇总）订阅线上 feed；tech-digest 不含邮件逻辑，不持有邮箱密码｜保持项目单一职责｜用户
- 2026-12-12｜娱乐和国内热点另开新项目，不混入本项目｜信号与噪音隔离｜用户
- 2026-12-12｜feed 条目的 pubDate 改为首次写入 feed 的时间，原文发布日期写进 description｜RSS-to-Email 服务可能把发布时间早于上次检查的条目当作旧条目跳过，导致漏发；retention_days 随之改为从首次收录起算｜Claude 提出，Gemini 设计
