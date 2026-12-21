# Work 工作流

通过 `lab lifeos work` 读写 LifeOS 私有工作账本。项目正文和正式状态仍归对应项目工作区；项目身份与入口由 Project Catalog 中的 `lifeos-project.json` 动态派生。Work 只保存按天记下的每一笔（待办、随记、疑问、洞见），挂项目时只存 `project_key`，不需要先登记项目。

## 高频命令速查

| 用途 | 命令与关键参数 |
| --- | --- |
| 当前简报 / 提醒 / 晚间收口 / 月初盘点 | `lab lifeos work brief --mode current\|reminder\|closeout\|monthly`（确定性 Markdown，直接转发） |
| 查账本 / 查洞见 / 查单笔历史 | `lab lifeos work entries [--kind task\|note\|question\|insight] [--status ...] [--live] [--starred] [--project KEY] [--on YYYY-MM-DD] [--query 词] [--json]`；单笔全历史：`lab lifeos work show ID` |
| 查已完成历史 / 周期复盘 / 变更流 / 改期史 | `work history [--month\|--quarter\|--half ...] [--project KEY]`；`work review --month\|--quarter\|--half ...`；`work changes`；`work task-schedule-history ID` |
| 新建一笔（create-only） | `task-add --text ... --source ... [--project KEY] [--context ...] [--note ...] [--due YYYY-MM-DD] [--status open\|not_started] [--owner 名字] [--star] [--from ID] [--idempotency-key KEY]`；同类：`note-add`、`question-add`、`insight-add`（`--context` 必填，可用 `--answers ASK-ID`） |
| 修改 / 改状态 / 改期 / 补记进展 | `entry-update ID [--text] [--context\|--clear-context] [--note\|--clear-note] [--project\|--clear-project] [--star\|--unstar] [--owner\|--mine] [--status open\|not_started] [--source ...] [--idempotency-key KEY]`（改状态必带 `--source`）；`task-reschedule ID (--due YYYY-MM-DD \| --clear-due) [--reason-code ...] [--note ...] --source ...`；`entry-backfill ID --as-of YYYY-MM-DD --note ... --source ...` |
| 了结 / 划掉 / 月初保留 | `task-done ID --note ... --source ...`；`question-answer ID --note ... [--by INS-ID] --source ...`；`entry-drop ID --note ... [--by INS-ID] --source ...`；`entry-keep ID --source ...` |
| 校验 | `lab lifeos work validate` |

`task-reschedule` 的 `--reason-code` 可选值：`capacity_overload`、`date_correction`、`dependency_blocked`、`estimate_error`、`external_change`、`priority_changed`、`self_delay`（推迟或清除截止时必填）。

## 授权门槛

「事情要做」是日报或对话中的后续判断，不自动进入 Work。只有本人明确要求或确认写入（「记个待办」「记一下」「这个问题先记着」「这条留下」或逐条批准短清单）才进入写入分支；一次确认不扩成多笔，未提供的负责人、日期、星标和期限保持未知。

- **读取**：只执行只读命令，不顺带创建或修改。
- **记录**：先读必要事实与查重，按 [`work-model.md`](work-model.md) 选记法与稳定幂等键，create-only 一次。
- **变更**：只有明确的已有 ID 和当前意图才修改、变更状态、完成、划掉、转化、回答、改期或补记。
- 盘点项目 `CURRENT.md` 的 `（lifeos关注）` 标记走 [`current-sync.md`](current-sync.md)。

负责人为本人时省略 `--owner`；别人负责只写已确认真实姓名，缺失时不猜。

## 读取分支

- **简报与提醒直接转发**：当前工作查询用 `brief --mode current`；14:00 提醒用 `current`（或 `reminder` 仅看逾期/临期/等别人）；18:00 晚间收口用 `closeout`；每月初盘点用 `monthly` 并按 [`work-model.md`](work-model.md) 逐笔问去向。均直接转发 CLI 原生 Markdown，不自行读 JSON 重算或重排，除非本人要求改格式。
- **查某项目既往判断 / 洞见**：`lab lifeos work entries --kind insight --project <项目> --live`。
- **查单笔来龙去脉或复盘**：优先用 `show ID`、`history`、`review`、`task-schedule-history ID`，而不是手工翻全量 JSON。
- 只读取请求所需范围，无过滤时标明全量；分开报告来源事实、已确认变化和推导，说明空结果与未覆盖范围。

✓ 请求范围和字段已完整回答，本分支零写入。

## 写入分支

1. 回读目标记录及必要事实源，确认对象、当前状态和本人明确授权。
2. 按 [`work-model.md`](work-model.md) 选记法、检查必填字段与写法（正文可判做没做完、背景只有缺的那一句和详情入口、进展只留最新一句且无日期流水）；缺少会改变结果的字段时询问，不补造。
3. 按 [`work-model.md`](work-model.md) 生成或复用稳定幂等键（同请求重试复用同一键）。
4. 执行对应写入命令，回读对象和事件 ID。
5. 一批写入后运行一次 `lab lifeos work validate`，汇报新增、变更前后状态、本人原因、幂等处理、验证结果与待本人判断项。

✓ 每笔写入有明确授权、稳定来源和幂等键；返回 ID 可回读；`work validate` 通过；候选与推导未写入账本。

## 交接与失败

Daily 交接候选时保留本人原话、事实来源、已确认字段和不可变来源身份；Work 写入后只向 Daily 返回 ID 与摘要，不复制 Runtime 内容。

入口、Schema、Project Catalog、权限或校验失败时报告具体阶段和原始错误，保持账本不变；先按原幂等键回读，不换参数或换键把失败改写成已完成。挂的项目找不到时保留 `project_key` 和记录，只报告 `work validate` 的提醒，不猜测路径或自动改挂。
