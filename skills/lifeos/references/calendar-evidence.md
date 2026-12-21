# 日历证据参考

日历是 Daily 的可选 supporting evidence，用来如实记录当天开了哪些会、花了多少时间、服务哪个项目。它只证明日历上排了什么，不证明本人去了，也不证明会上定了什么。常规三类判断已内联在 [`daily.md`](daily.md)；排查异常、核对字段或维护系列出席名单时读取本文件。

## 采集门与数据结构

1. **优先复用 `prepare` 结果**：`reports prepare` 已报告 `sources.calendar.ready=true` 时，直接读 `calendar index`，不重复跑 `validate` 或 `scans`。
2. **`ready=false` 或排查异常时**：未启用则跳过；需要重扫执行 `lab lifeos calendar scan --from <from> --to <to> --json`，必要时 `lab lifeos calendar validate --json`。`partial` 表示部分日程缺参会人详情，日程本身仍在。IPC 权限报错（`client_ipc_forbidden`）与 DChat 同样处理，不操作桌面客户端。
3. **索引读取**：`lab lifeos calendar index --from <from> --to <to> --json`；`source_status=unknown` 表示该窗口无归档，不得把空结果当成当天没开会。

每条日程仅含：`instance_id`（单场出席 ID）、`event_id`、`series_key`（循环系列 ID）、`summary`、`dtstart`、`dtend`、`type`（`Single` / `RecurringMaster` / `Exception`）、`attendees`（姓名）、`attendance`（生效出席：`rule` 为 `attend`/`skip`/空，`source` 标明来自单场或系列，`project` 为计入项目）、`overlaps`（同起止其他日程，多为会议室占位）。没有回复状态、组织者、描述和链接。

## 分类与特殊日程

按序命中即停：
1. `attendance.rule == attend` → 记入；`skip` → 不记；
2. 与本人日程同时段的会议室占位（`overlaps`）→ 不记，只留本人那条；
3. 会话、聊天、纪要或本人的话证明人在会上 → 记入（**只写进当天正文，不写出席记录**；出席记录只存本人亲口确认的）；
4. 其余（无名单系列、单次日程、仅在受邀名单、与另一场撞时间）→ 拿不准，进短清单。

对不到项目的会（培训、分享、颁奖、团建、部门例会）同样按上表判断，记入时写明性质。跨日或全天日程保留起止时间，时长按当天实际占用估算。

## 写入与维护命令

- **日报正文 `## 会议`**：每场一行 `- 起止时间 名称 — 服务的项目`（性质类写 `— 部门例会` 等），末行 `共 N 小时。` 拿不准的写进「待回答」，本人确认后再移入。
- **单场出席**：`lab lifeos calendar attendance set --instance <instance_id> --rule attend|skip [--title <标题>] [--project <project_key>]`（撤销用 `--clear`）。
- **循环系列默认名单**：`lab lifeos calendar series set --series <series_key> --rule attend|skip [--title <标题>] [--project <project_key>]`（撤销用 `--clear`）。

## 边界

命令只读日历，不创建/修改/取消日程，不回复邀请，不查他人忙闲。日历原始归档不进镜像。会议事实不写 Work，也不能单独证明完成、上线或任何交付层级。
