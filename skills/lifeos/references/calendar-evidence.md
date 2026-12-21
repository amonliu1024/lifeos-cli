# 日历证据

日历是 Daily 的可选 supporting evidence，目标是把当天开了哪些会、花了多少时间、每场会服务哪个项目如实记进日报。它只证明日历上排了什么，不证明本人去了、也不证明会上定了什么。去没去有依据的直接记，拿不准的才问本人。

## 采集门

1. 先运行 `lab lifeos calendar validate --json`。`config` 显示未启用时停止本分支并继续其他来源；其他校验失败表示已有私有归档不可信，若会改变日报结论则保留 Pending。日历复用 DChat 的 dws wrapper，遇到 `client_ipc_forbidden` 与 DChat 同样处理：保持命令不变，在允许访问本机 IPC 的环境重跑，不操作桌面客户端。
2. 查询精确自然日窗口的 `lab lifeos calendar scans --from <window.from> --to <window.to> --json`。最新同窗口 scan 为 `complete` 时复用；没有时执行一次 `lab lifeos calendar scan`。`partial` 表示部分日程没拿到详情（参会人为空），日程本身仍在。
3. 读取 `lab lifeos calendar index --from <window.from> --to <window.to> --json`。`source_status=unknown` 时没有这一窗口的归档，不得把空结果当作当天没有会。

每条日程只有：`instance_id`（写进 frontmatter 的 ID）、`event_id`、`series_key`（循环系列身份）、`summary`、`dtstart`、`dtend`、`type`（Single、RecurringMaster、Exception）、`attendees`（姓名）、`attendance`（本人定过的出席：`rule` 为 attend、skip 或空，`source` 说明来自单场记录还是系列名单，`project` 是计入的项目）、`overlaps`（起止完全相同的其他日程，多半是会议室占位）。没有回复状态、组织者、描述和链接。

## 分成三类

对索引里的每条日程按顺序判断，命中即停：

| 依据 | 去向 |
| --- | --- |
| `attendance.rule` 为 attend | 记入 |
| `attendance.rule` 为 skip | 不记 |
| 与本人自己的日程同时段的会议室占位（见 `overlaps`） | 不记，只留本人那条 |
| 会话、聊天、纪要或本人的话里能看出人在会上（在会上发言、说「在开会」、讲会上定了什么） | 记入 |
| 其余：没有名单的系列、单次日程、只在受邀名单里、与另一场撞时间 | 拿不准，进短清单 |

对不到项目的会（培训、分享、颁奖、团建、部门例会）同样按上表判断，记入时写明性质。跨日或全天日程保留起止时间，时长按当天实际占用估算。

根据会话、聊天判断去了的，只写进当天正文，不写出席记录；出席记录只存本人说过的。

## 写入

`## 会议` 只写记入的会，一场一行：`- 起止时间 名称 — 服务的项目`，性质类写 `— 部门例会` 或 `— 培训`，末行 `共 N 小时。` 拿不准的写进「待回答」，本人答了再移过来，用 `lab lifeos calendar attendance set` 记下。本人说某个系列以后默认去或不去时，用 `lab lifeos calendar series set --series <series_key> --rule attend|skip --title <标题>`，取消默认用 `--clear`。

`reports write --calendar-scan-id <scan_id>` 会自动把窗口内全部日程写进 frontmatter，不用逐个传 ID。未启用日历时不传。

## 边界

命令不创建、修改、取消日程，不回复邀请，不查他人忙闲，不保留回复状态。日历原始归档不进镜像。会议事实不写 Work，不能单独证明完成、上线或任何交付层级。
