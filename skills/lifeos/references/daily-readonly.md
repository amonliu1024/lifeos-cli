# 只读查询：单日回顾与跨日记忆回查

用户询问「某天做了什么」「上周三那场会定了什么」，或跨日回查「某项目怎么走到今天」「之前怎么定的」「什么时候和谁聊过 X」时走本分支。**零写入：不调用 `reports begin/write`，不触发更新建议或会议确认，不写 Work。**

## 一、问某一天做了什么（单日）

1. 按 `Asia/Shanghai` 换算目标日期，运行 `lab lifeos reports path --day <YYYY-MM-DD> --json`。
   - **已落定（`recorded` 或 `confirmed`）**：直接读正文回答并注明「依据 `<YYYY-MM-DD>` 的日报」，通常到此即可停止。`recorded` 为自动记录，如要对外引用（周报、工时、外发）提醒本人核对。
   - **草稿（`draft`）**：先说明这是来源未齐的草稿，再按需补读缺失来源。
2. **无已落定日报时的最小补充**：
   - 运行 `lab lifeos reports prepare --day <YYYY-MM-DD> --json` 查看四路来源就绪状态、上班簿与当日 Work 动态。
   - 只按回答问题所需的最小范围读取：`sessions transcript --day <day>`（必要时 `sessions show <slice-id>`）、`dchat index` / `pack`、`calendar index`、`git list`、`work changes`。
   - 来源未扫描或缺失时如实说明空白窗口，不把空索引当成当天没有工作。

## 二、跨日回查某件事 / 某项目 / 某人

按成本从低到高逐层检索，能回答即停，不整库倾倒：

1. **查已落定日报（首选，结论密度最高）**：
   - 用 `lab lifeos reports list [--from YYYY-MM-DD --to YYYY-MM-DD] --json` 确定范围与日报目录，再用 `grep -rn "<关键词/项目名/人名>" <日报目录>` 定位命中日期，只读命中几篇的正文。
2. **查 Work 账本与成果**：
   - 搜记录：`lab lifeos work entries [--project <key>] [--kind task|note|question|insight] [--query <词>] --json`
   - 查单笔完整演变：`lab lifeos work show <ID>`
   - 查周期完成与复盘：`lab lifeos work history` / `lab lifeos work review`
3. **补原始证据（日报未覆盖或需核对原话/提交时）**：
   - 会话全文检索：`lab lifeos sessions list --query <词> [--from <ISO> --to <ISO>] --json`，定位后 `sessions show <slice-id> --json`。
   - 本人提交：`lab lifeos git list [--from <ISO> --to <ISO>] [--project <key>] --json`。
   - 同事提交、核对项目进度：`lab lifeos git activity --project <key> --from <日期> --to <日期>`，先拉最新代码再按人列出，不归档。回答时写明各仓代码更新到何时；标了「拉取失败」的仓只能说「截至某时没看到」，不能说没有提交。提交只证明写了代码，不证明已测试或上线。
   - DChat / 日历：按缩小后的时间窗查 `dchat index` / `pack` 或 `calendar index`。

## 回答边界

- 明确区分「已落定日报」「草稿线索」「原始会话/聊天/提交证据」与「未扫描空白窗口」，每条关键结论带出处日期。
- 对话中若发现值得记下的事，只口头建议，等本人明确授权再转 Work 分支。
