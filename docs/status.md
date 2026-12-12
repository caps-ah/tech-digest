# 当前状态（2026-12-12）

## 阶段
第一阶段（抓取、去重、LLM 打分、输出 RSS）已在云端运行，run #2 成功，线上 feed 共 9 条。
Feed 地址：https://caps-ah.github.io/tech-digest/feed.xml

## 已完成
- 9 个源，单源上限，72 小时窗口，批内相对评分，局部降级，provider 可选（Gemini / MiMo），运行汇总表，7 项离线测试
- 云端 MiMo 模型由 secret MIMO_TOKEN_PLAN_SETTING 内的 model 字段决定（工作流未传 MIMO_MODEL；由日志中的 mimo-v2.6-flash 推断）

## 下一步
1. 确认定时任务能自动触发（明早应出现 run #3）
2. 选择并配置 RSS-to-Email（首选 Blogtrottr 每日汇总，时间设在北京时间 08:00 之后），观察三点：
   a) 首封邮件是否完整显示中文摘要、评分、来源；
   b) 次日是否重复发送仍在 feed 里的旧条目；
   c) pubDate 较早的新条目是否仍被投递。
3. HN 源超时做成每个源可配置（30 秒）
4. 观察几天后再决定：min_score 是否提到 7；两个 arXiv 源是否共享入选上限
5. 阶段二（深读）、阶段三（信息源体检）、Gemini 联网检索线：均未开始

## 已知问题
- 评分依据只有标题和摘要，有 6 分边缘内容混入
- 生产代码约 1500 行（filter_llm.py 663 行），已是最初"几百行"预期的约 3 倍；主要增量来自批内降级、双 provider、MiMo 配置的多格式解析。不要继续膨胀，新增功能前先考虑精简。
- pubDate 目前是原文发布时间，可能被 RSS-to-Email 服务当成旧条目跳过（待上述观察 c 验证，或先改方案）

## 待用户处理
- 撤销此前创建的 GitHub Token，并检查是否有其他新增 Token

## 交接说明
Gemini 能改本地代码和运行命令；Claude 无法访问用户机器，只能通过读公开仓库和用户贴的内容来审查。
