# Daily 工作流

日报是每天自动写下的日记忆：读者是以后的 Agent 和本人，用来找回那天做了什么、定了什么、到了哪一步。写完即落定，不等本人确认；本人只回一张短清单。轻重判断与正文写法见 [`daily-writing-guide.md`](daily-writing-guide.md)，只读问答走 [`daily-readonly.md`](daily-readonly.md)。

按 `Asia/Shanghai` 确定目标自然日（不确定「昨天/今天」时用 `TZ=Asia/Shanghai date ...` 换算）。若 `~/.local/share/amon-lab/config/lifeos/agent-profile.md` 存在，先读其中的本人称呼与各项目关注视角。

| 状态 | 含义 |
| --- | --- |
| `draft` | 还有该读的来源没读到（或当天未结束），下游不读 |
| `recorded` | 证据齐全、已落定；可继续按本人回答改写正文 |
| `confirmed` | 改版前由本人确认过的历史日报，仅本人明确要求重做才动 |

## 一、一步准备上下文

```bash
lab lifeos reports prepare --day <YYYY-MM-DD> --json
```

一次返回目标日窗口、`report` 状态、`previous_report`（含正文）、`recent_reports`（近 7 天已落定日报路径）、`unsettled`（近 14 天缺日与草稿）、`company_time`（当天上下班与请假）、项目清单、四路来源 `ready` 状态和当日 Work 动态。

- **已落定**：目标日已是 `recorded` 或 `confirmed` 时直接说明现状并停止；本人明确要求重做时，第五步用 `begin --redo`。
- **当天未结束**：照常写，但第五步必须加 `--draft` 存草稿，次日重写落定。
- **顺手补 `unsettled`**：来源可读的按时间顺序补写并落定；单次运行最多顺手补最近 3 天，超出时优先完成目标日，把其余缺日或草稿列在短清单开头，说明缺什么或由本人决定分批补，避免撑爆上下文。

**接上前 7 天前情**（同时查近 30 天「不跟」供第六步去重）：

1. `previous_report` 正文已在 `prepare` 返回，不必重复读；再按日期读 `recent_reports` 里其余文件，只提炼未完主线的最新状态、近期拍板和卡点。
2. 某件事开始得更早时，用 `grep -rl "<项目名或关键词>" <日报目录>`（目录取 `report.path` 所在目录）追到起点那篇。
3. 顺手跑 `grep -rh "不跟" <日报目录>` 记下近 30 天已明确「不跟」的线索。
4. 当天事实只取自当天来源；前几天状态当天没动静就不写进当天。

✓ 掌握目标日上班簿状态、近 7 天主线前情与各来源 `ready` 情况。

## 二、补齐来源（只扫 `ready=false`）

以 `prepare` 返回的 `sources.*.ready` 为准：`ready=true` 直接跳到第三步，不重复跑 `validate` 或 `scans`。只扫描 `ready=false` 且已启用/已配置的来源（当天中途做的扫描 `ready=false`，需重扫）：

| 来源 | 触发条件 | 扫描与校验命令 | 读不到时 |
| --- | --- | --- | --- |
| Sessions（必需） | `ready=false` | `lab lifeos sessions scan --source all --from <from> --to <to> --json` 后 `lab lifeos sessions validate --scan <id>` | 停下报告 Pending，不把空结果写成「当天无工作」 |
| DChat | `enabled=true` 且 `ready=false` | `lab lifeos dchat scan --from <from> --to <to> --json` | 照常写，第五步加 `--draft` |
| Calendar | `enabled=true` 且 `ready=false` | `lab lifeos calendar scan --from <from> --to <to> --json` | 照常写，省略「会议」，第五步加 `--draft` |
| Git | `repos_total > 0` 且 `ready=false` | `lab lifeos git scan --from <from> --to <to> --json` 后 `lab lifeos git validate --scan <id>` | 照常写，提交/推送/部署标「据会话」 |

**统一异常处置**：
- DChat / Calendar 返回 `client_ipc_forbidden`（或 `workspace-server` socket 权限拒绝）：交互会话下保持原命令不变，申请沙箱外重跑，不操作桌面客户端；无人值守定时任务直接降级 `--draft` 并在短清单首行说明缺哪一路。
- 遇到 `partial`、扫描告警、截断深读或归属争议时，按需补读 [`session-evidence.md`](session-evidence.md)、[`dchat-evidence.md`](dchat-evidence.md) 或 [`calendar-evidence.md`](calendar-evidence.md)。

## 三、读完当天（可并行）

1. **对话稿（主材料）**：`lab lifeos sessions transcript --day <YYYY-MM-DD>`，按页尾 `--offset` 读到最后一页。侧聊重复带入母会话前几轮只算一次；答复截断或核对工具终态时用 `lab lifeos sessions show <slice-id> --json`，按词查轮次用 `lab lifeos sessions list --query <词>`。
2. **聊天**：`lab lifeos dchat index --from <from> --to <to> --json`。按 `type`、`messages` 和 `senders`（发言人计数）筛选：所有 `messages > 0` 的私聊（`p2p`/`extp2p`）、本人发过言（看 `senders`）或与当天事项相关的项目群（`messages > 0` 但 `senders` 为空时一并读），均用 `lab lifeos dchat pack --from <from> --to <to> --conversation <cid> --max-bytes 100000 --json` 读原文（若 `budget.omitted_messages > 0` 加大预算或声明省略边界）。群聊不绕过项目清单 scope。
3. **日历**：`lab lifeos calendar index --from <from> --to <to> --json`，逐条按序命中即停：
   - `attendance.rule == attend` → 记入；`skip` → 不记；
   - 与本人日程同时段的会议室占位（见 `overlaps`）→ 不记，只留本人那条；
   - 会话、聊天、纪要或本人的话能看出人在会上 → 记入（只写进正文，不写出席记录）；
   - 其余（无名单系列、单次日程、仅在受邀名单、与另一场撞时间）→ 拿不准，进短清单。
4. **提交、Work 与上班簿**：核对提交用 `lab lifeos git list --from <from> --to <to> --json`；Work 看 `prepare` 的 `work.same_day_entries` 与 `work.window_events`（本人当天亲手记的是重点）；上班簿看 `prepare` 的 `company_time`（校对在岗、加班与请假时长）。

✓ 对话稿已读至末页，需读的聊天已读完原文，日历已分清三类，缺席的来源写得出名字。

## 四、归并判断再写

按 [`daily-writing-guide.md`](daily-writing-guide.md) 先把五路材料按事项归并并对照上班簿校对精力，再判轻重、定主线、写正文并过自检。本人在本次对话里明确说过哪件重要时，以他说的为准。

## 五、写入与严格校验

```bash
lab lifeos reports begin --day <YYYY-MM-DD> --json          # 重做已落定日报时加 --redo
lab lifeos reports write --day <YYYY-MM-DD> --body-file - \
  --sessions-scan-id <SESS_SCAN_ID> [--draft] --json
lab lifeos reports lint --day <YYYY-MM-DD> --strict && lab lifeos reports validate
```

✓ 证据齐全且目标日已结束时返回 `status=recorded`（否则 `draft`），`lint --strict` 与 `validate` 均零错误零警告。

## 六、交付短清单

对话里只给短清单，不复述正文：

```text
12-16 已记录
今天的主线是这几件：报表导出方案定稿（约 1 小时）；门禁改造排期谈妥（约 1.5 小时）；读书笔记站点上线（约 2.5 小时）

会议去了没有
1. 10:00–12:00 需求评审会

更新建议
2. 【改进展】待办「整理报表导出方案」
   - 改成：方案已定稿，等研发排期
   - 依据：上午评审已定稿
3. 【改 CURRENT】门禁改造推进项「排期」
   - 改成：已谈妥，1 月中旬开工
   - 依据：群聊确认排期
4. 【新建待办】旧门禁卡停用后补办入口
   - 记成：建立旧门禁卡停用后的补办入口
   - 依据：行政同事在群里反馈无处补办

回「1 去了，2–3 可以，4 不跟」这样就行；主线排得不对也直接说。
```

- **会议**：只列拿不准的，撞时间等疑点跟在后面。
- **更新建议**：核对 `lab lifeos work entries --live --json` 与当天动过项目的 `CURRENT.md`（带 `（lifeos关注）` 的按 [`current-sync.md`](current-sync.md) 核对）。每条首行写「编号 + 【动作类型】+ 对象」，下面分行缩进写「改成」（新建写「记成」）和「依据」，不挤成一行长句，让本人不打开正文也能直接决定；拿不准依据的不列。
- **去重与顺延**：近 30 天标了「不跟」且无新变化的不再提；上一篇「待回答」里仍成立的更新建议并入今天，已了结的去掉；会议不顺延，留到填工时时再问。
- 没有要本人定的，写「没有要你定的」。是草稿时首行写「草稿」并注明缺哪一路来源。
- 同一批问题原样写入正文「待回答」，方便换会话接续。

✓ 本人不用打开正文即可逐条回复。

## 七、处理回答（支持同会话与跨会话）

1. **跨会话先反查 ID**：正文禁止留内部 ID。换会话接手时，先读目标日正文「待回答」还原编号对应条目；会议通过 `lab lifeos calendar index --from <day> --to <next_day> --json` 查 `instance_id` / `series_key`，Work 通过 `lab lifeos work entries --live --json` 查目标记录 ID。
2. **逐条执行并回读（只做本人点头项）**：
   - 会议：`lab lifeos calendar attendance set --instance <instance_id> --rule attend|skip [--project <project_key>]`；说「这个系列以后都去／不去」用 `lab lifeos calendar series set --series <series_key> --rule attend|skip --title <标题> [--project <key>]`。
   - Work：转 [`work.md`](work.md) + [`work-model.md`](work-model.md) 写入分支。
   - 项目文档：按该项目自身规则修改。
3. **回写当天正文并正确落定**：
   - 去了的会写入「会议」，纠正过的主线重写，已答项从「待回答」删除，决定不跟的在「新线索」留一条并注明「不跟」。
   - **原日报已 `recorded`**：直接跑 `lab lifeos reports write --day <YYYY-MM-DD> --body-file - --json`（保持 `recorded`、更新 `updated_at`、自动留旧稿快照）。
   - **原日报是 `draft` 且缺的来源已由本人补齐**（如补齐当天会议）：必须补传 `--sessions-scan-id <SESS_SCAN_ID>`（不加 `--draft`），使其从 `draft` 转为 `recorded`。
   - 跑 `lab lifeos reports lint --day <YYYY-MM-DD> --strict && lab lifeos reports validate`。
4. **回答中新增事实的时间归属**：目标日当天发生的补进本篇，之后才定的留给对应那天。

✓ 已采纳项全部回读验证，未提及项留在「待回答」，状态与校验均通过。

## 边界

写日报不等于授权改别的：没有本人对具体条目的点头，不写 Work、不改项目文档、不动 Git。DChat 只读私聊与项目清单群聊，日历只读。周期报转 [`periodic.md`](periodic.md)。旧稿快照仅在本人要求时用 `reports prune --apply` 清理。
