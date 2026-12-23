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

一次返回目标日窗口、`report` 状态、`previous_report`（含正文）、`recent_reports`（近 7 天已落定日报路径）、`unsettled`（近 14 天缺日与草稿）、`company_time`（当天上下班与请假）、项目清单、`project_records`（截至上海时间当日的在用项目未完成需求及 `days_until_due`、全部 `CURRENT.md` 推进项）、四路来源 `ready` 状态和当日 Work 动态。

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
   - 会话、聊天、纪要或本人的话能看出人在会上 → 记入（只写进正文，不写出席记录）；时长按实际写，和日程对不上又定不了的，进短清单问起止；
   - 其余（无名单系列、单次日程、仅在受邀名单、与另一场撞时间，以及聊天里开了、日历上没有的会）→ 拿不准，进短清单。
4. **提交、Work 与上班簿**：核对提交用 `lab lifeos git list --from <from> --to <to> --json`；Work 看 `prepare` 的 `work.same_day_entries` 与 `work.window_events`（本人当天亲手记的是重点）；上班簿看 `prepare` 的 `company_time`（校对在岗、加班与请假时长）。

5. **为清单查到当下**：正文只写目标日，清单要查到运行这一刻，否则会拿已经办完的事去问本人。用次日 00:00 到现在的窗口补扫 Sessions、DChat 和 Git，再读 `lab lifeos sessions transcript --day <次日>` 和相关聊天，逐条核对准备放进清单的事：
   - 已经办完的按办完写，不再问进度，也不建待办；
   - 本人说了今天会办的，不提更新，需要时放提醒；
   - 这段读不到时照常写日报，在受影响的条目写明「截至昨晚」；
   - 这里查到的事只进清单，不写进目标日的主线、「还做了」和「会议」。

✓ 对话稿已读至末页，需读的聊天已读完原文，日历已分清三类，清单候选已查到当下，缺席的来源写得出名字。

## 四、归并判断再写

按 [`daily-writing-guide.md`](daily-writing-guide.md) 先把五路材料按事项归并并对照上班簿校对精力，再判轻重、定主线、写正文并过自检。本人在本次对话里明确说过哪件重要时，以他说的为准。同时按第六步定好清单，编号项写进正文「待回答」。

## 五、写入与严格校验

```bash
lab lifeos reports begin --day <YYYY-MM-DD> --json          # 重做已落定日报时加 --redo
lab lifeos reports write --day <YYYY-MM-DD> --body-file - \
  --sessions-scan-id <SESS_SCAN_ID> [--draft] --json
lab lifeos reports lint --day <YYYY-MM-DD> --strict && lab lifeos reports validate
```

✓ 证据齐全且目标日已结束时返回 `status=recorded`（否则 `draft`），`lint --strict` 与 `validate` 均零错误零警告。

## 六、交付短清单

清单按事情列，不按系统列：先说这件事现在怎样，再写要改哪里。

### 1. 决定每件事放哪

更新候选取自 `lab lifeos work entries --live --json`、当天动过的项目资料，以及 `prepare` 返回的 `project_records`；新建待办的候选取自当天的会议、聊天、对话和 `project_records.progress`「下一步」里新写给本人的事。

| 情况 | 放哪 |
| --- | --- |
| 会议拿不准去没去、起止不清；当天上下班时间没记全 | 会议和上下班，编号 |
| 上线、改期、范围或责任变了、卡住了、之前记错了，而现有记录没跟上 | 建议更新，编号 |
| 今天要做、快到期、别人在等本人回复、两边说法对不上 | 提醒，不编号，有几条写几条 |
| 开发、测试各阶段之间的状态流转；已写进记录的；本人已答复过或标了「不跟」且没有新变化的 | 不提 |
| 只是知道一下 | 留在正文「新线索」 |

- **一件事一个编号**：同一件事要改几处，就在这个编号下列几处，不拆成几条。
- **写明改哪里**：`LifeOS 待办`（或疑问、随记）写动作；`项目资料` 写项目名和具体文档，包括 CURRENT、需求登记、纪要、配合清单和知识页等，并说明现在写的哪句不对。
- **默认改项目资料，只为本人要做的具体事建议新建待办**：三条都满足才建议：要本人动手，或要去催别人；本人已经答应、被指派，或 `CURRENT.md`「下一步」写明由本人做；当天办不完，而且还没记过。当天能办完的放提醒；整个迭代的上线、别人负责的事不建议。
- **需求与项目节点到期**：直接消费 `prepare` 返回的 `project_records`（按 `as_of` 上海日期判断），无需逐目录重翻文件：
  - **未来 7 天内放提醒**：`requests` 里状态为「已接」「推进中」且 `0 <= days_until_due <= 7` 的需求，以及 `progress`（「当前」「下一步」）里写明具体日期或明确时间点（如周五、元旦前）、落在未来 7 天内且需本人关注、推进或核验的阶段检查点，写清项目、事项和日期；同一件事与需求重合时合成一条；远期日期和历史背景日期（如已过去的起始日、上线日）不提。
  - **已过期且未更新进建议更新**：`requests` 的 `days_until_due < 0` 或 `progress` 阶段检查点已过期，查到当下仍未办完且对应 `requests.md` / `CURRENT.md` 未更新时，归入「建议更新」提示改哪份文档，不留在「提醒」里反复刷屏。
- **截止日照原话**：只在这条待办自己的期限变了时提。原话没给具体日期就问改到哪天，不自己补成月底。

### 2. 按这个格式写

```text
12-16 已记录，主线：
- 报表平台的导出方案定稿
- 门禁改造谈妥 1 月中旬开工

**会议和上下班**
1. 10:00–12:00 需求评审会，去了没有
2. 几点上班，几点下班

**建议更新**
3. 报表平台的导出方案已定稿，等研发排期
   - LifeOS 待办：「和研发定下导出方案」标为完成
   - 项目资料：报表平台 CURRENT，现在还写着「方案讨论中」
4. 门禁改造谈妥 1 月中旬开工，1 月 10 日前要把点位表交给施工方
   - LifeOS 待办：新建「交付门禁改造点位表」，截止 1 月 10 日
   - 项目资料：门禁改造的配合清单，补开工时间

**提醒**
- 今天下午要给王涛回复访客机的数量
- 门禁停用日期对不上：通知写 1 月 5 日，李敏说 1 月 8 日
```

- 每条单看就能懂：写清哪个项目、出了什么事，不出现内部 ID。
- 有编号的等本人回，没编号的只是告诉他。标题后面不加括号说明，结尾不教怎么回复，不问主线对不对，不报扫描和校验情况。
- 哪一块没内容就省略；没有编号项时写「没有要你定的」。是草稿时首行写「草稿」并注明缺哪一路来源。
- 编号项原样写入正文「待回答」，方便换会话接续；提醒不写进去，次日仍成立才再提。上一篇「待回答」里仍成立的更新建议并入今天，已了结的去掉；会议不顺延，留到填工时时再问。

✓ 每条都查到当下；本人不用打开正文即可逐条回复；同一件事只出现一次。

## 七、处理回答（支持同会话与跨会话）

1. **跨会话先反查 ID**：正文禁止留内部 ID。换会话接手时，先读目标日正文「待回答」还原编号对应条目；会议通过 `lab lifeos calendar index --from <day> --to <next_day> --json` 查 `instance_id` / `series_key`，Work 通过 `lab lifeos work entries --live --json` 查目标记录 ID。
2. **逐条执行并回读（只做本人点头项）**：点头一个编号，等于同意该编号下列出的每一处；只点了其中一处的，只改那一处。
   - 会议：`lab lifeos calendar attendance set --instance <instance_id> --rule attend|skip [--project <project_key>]`；说「这个系列以后都去／不去」用 `lab lifeos calendar series set --series <series_key> --rule attend|skip --title <标题> [--project <key>]`。
   - Work：转 [`work.md`](work.md) + [`work-model.md`](work-model.md) 写入分支。
   - 项目资料：按该项目自身规则修改。
3. **回写当天正文并正确落定**：
   - 去了的会写入「会议」，纠正过的主线重写，已答项从「待回答」删除，决定不跟的在「新线索」留一条并注明「不跟」。
   - **原日报已 `recorded`**：直接跑 `lab lifeos reports write --day <YYYY-MM-DD> --body-file - --json`（保持 `recorded`、更新 `updated_at`、自动留旧稿快照）。
   - **原日报是 `draft` 且缺的来源已由本人补齐**（如补齐当天会议）：必须补传 `--sessions-scan-id <SESS_SCAN_ID>`（不加 `--draft`），使其从 `draft` 转为 `recorded`。
   - 跑 `lab lifeos reports lint --day <YYYY-MM-DD> --strict && lab lifeos reports validate`。
4. **回答中新增事实的时间归属**：目标日当天发生的补进本篇，之后才定的留给对应那天。

✓ 已采纳项全部回读验证，未提及项留在「待回答」，状态与校验均通过。

## 边界

写日报不等于授权改别的：没有本人对具体条目的点头，不写 Work、不改项目资料、不动 Git。DChat 只读私聊与项目清单群聊，日历只读。周期报转 [`periodic.md`](periodic.md)。旧稿快照仅在本人要求时用 `reports prune --apply` 清理。
