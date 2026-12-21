# Daily 工作流

日报是每天自动写下的日记忆：读者是以后的 Agent 和本人，用来找回那天做了什么、定了什么、到了哪一步。写完即落定，不等本人确认；本人只回一张短清单。本文件管执行顺序，轻重判断与正文写法见 [`daily-writing-guide.md`](daily-writing-guide.md)，只读问答走 [`daily-readonly.md`](daily-readonly.md)。

若 `~/.local/share/amon-lab/config/lifeos/agent-profile.md` 存在，先读其中的日期时区约定与各项目关注视角。

| 状态 | 含义 |
| --- | --- |
| `draft` | 还有该读的来源没读到，下游不读 |
| `recorded` | 证据齐全、已落定；可以继续按本人的回答改正文 |
| `confirmed` | 改版前由本人确认过的历史日报，只有本人明确要求重做才动 |

## 一、准备上下文

```bash
lab lifeos reports prepare --day <YYYY-MM-DD> --json
```

返回自然日窗口、当前状态、上一篇已落定日报（`previous_report`）、项目清单、四路来源的就绪状态和当日 Work 动态。

- 目标日已是 `recorded` 或 `confirmed`：保持不变，说明现状后停下。本人明确要求重做时，第五步用 `begin --redo`。
- `unsettled` 列着近 14 天缺的日子和草稿：来源现在能读到的，先按时间顺序各写一篇并落定；补不了的在清单开头说一句缺什么。
- 目标日还没结束：照常写，但用 `--draft` 存草稿，次日再重写落定。

**再看前 7 天**，先知道最近在做什么，再去读当天：

1. `lab lifeos reports list --from <目标日往前 7 天> --to <目标日> --json`，按日期读每篇已落定日报的正文（`path`）。
2. 有事情更早就开始的，用 `grep -rl "<项目名或关键词>" <日报目录>` 找到起点那篇，日报目录见 `report.path`。
3. 当天的事实只取自当天的来源。前几天的状态当天没有动静，就不写进当天。

✓ 说得出最近在推哪几件事、各走到哪一步、定过什么、卡在谁那儿。

## 二、补齐来源

只扫描 `ready=false` 且已配置的来源，未配置的跳过。当天中途做的扫描不算就绪，要重扫：

| 来源 | 动作 | 读不到时 |
| --- | --- | --- |
| Sessions（必需） | `sessions scan --source all --from <from> --to <to> --json` 后 `sessions validate --scan <id>`，细则见 [`session-evidence.md`](session-evidence.md) | 停下报告 Pending，不把空结果写成「当天没有工作」 |
| DChat | 按 [`dchat-evidence.md`](dchat-evidence.md) | 照常写，但用 `--draft` 存草稿 |
| Calendar | 按 [`calendar-evidence.md`](calendar-evidence.md) | 照常写，省略「会议」，用 `--draft` 存草稿；本人说清当天开了哪些会后，按他说的写并落定 |
| Git | `git scan` 后 `git validate --scan <id>` | 照常写，提交、推送、部署只写成会话里的说法 |

## 三、读完当天

1. **对话稿**：`lab lifeos sessions transcript --day <YYYY-MM-DD>`，按页尾 `--offset` 读到没有下一页。这是主要材料，每一轮都在。侧聊会重复带上母会话的前几轮，只算一次。答复被截断或需要核对工具摘要时，用该轮的 Slice ID 执行 `sessions show <slice-id>`；按关键词查特定轮次用 `sessions list --query`。
2. **聊天**：先看 `dchat index`，本人发过言的会话都用 `dchat pack` 读原文。很多事是在聊天里定的，会话里没有。
3. **日历**：按 [`calendar-evidence.md`](calendar-evidence.md) 分成记入、不记和拿不准。
4. **提交与 Work**：需要核对本地提交时用 `git list --from <from> --to <to>`；Work 看 `work.same_day_entries` 与 `work.window_events`，本人当天记下的每一笔都是他自己给的重点。

✓ 对话稿已到最后一页，本人发过言的聊天都读过；没读到的来源写得出名字。

## 四、判断轻重再写

按 [`daily-writing-guide.md`](daily-writing-guide.md) 先把材料归成事项、逐件判断轻重、定出主线，再写正文，最后过一遍文末自检。本人在这次对话里说过哪件重要时，以他说的为准。

## 五、写入

```bash
lab lifeos reports begin --day <YYYY-MM-DD> --json          # 重做已落定的日报时加 --redo
lab lifeos reports write --day <YYYY-MM-DD> --body-file - \
  --sessions-scan-id <SESS_SCAN_ID> [--draft] --json
lab lifeos reports validate
```

返回的 `status` 是 `recorded` 才算落定。`write` 报错时按提示改正文再写；有 `lint_warnings` 时先改完再交付。

## 六、交付短清单

对话里只给下面这些，不复述正文：

```text
12-16 已记录
今天的主线是这几件：报表导出方案定稿（约 1 小时）；门禁改造排期谈妥（约 1.5 小时）；读书笔记站点上线（约 2.5 小时）

会议去了没有
1. 10:00–12:00 需求评审会

更新建议
2. 待办「整理报表导出方案」：进展改成「方案已定稿，等研发排期」
3. 门禁改造 CURRENT：排期一项改为「已谈妥，1 月中旬开工」
4. 新线索：旧门禁卡停用后没有补办入口，建议记成待办

回「1 去了，2–3 可以，4 不跟」这样就行；主线排得不对也直接说。
```

- **会议**：只列拿不准的，撞时间之类的疑点跟在后面。
- **更新建议**：用 `lab lifeos work entries --live` 和当天动过的项目的 `CURRENT.md` 核对，只列当天的事让它过时或了结的记录，以及值得长期跟的新线索。每条写清对象和改成什么，拿不准依据的不列。带 `（lifeos关注）` 的推进项按 [`work.md`](work.md) 的「项目关注联动候选」核对。
- **不再提**：列之前先查近 30 天日报里标了「不跟」的（`grep -rh "不跟" <日报目录>`），同一件事没有新变化就不列。
- **顺延**：上一篇「待回答」里的更新建议，仍成立的并进今天，已被后来的事了结的去掉；会议不顺延，留到填工时时再问。
- 没有要本人定的，写「没有要你定的」。是草稿时，第一行写「草稿」和缺哪一路来源。

同一批问题也写进正文「待回答」，这样换个会话也接得上。

✓ 本人不用打开正文就能逐条回答。

## 七、处理回答

1. 逐条执行并回读，只做本人点头的那几条：
   - 会议：`lab lifeos calendar attendance set --instance <instance_id> --rule attend|skip [--project <project_key>]`；说「这个系列以后都去／不去」时用 `calendar series set`。
   - Work：转 [`work.md`](work.md) 的写入分支。
   - 项目文档：按那个项目自己的规则改。
2. 把结果并回当天正文：去了的会写进「会议」，纠正过的主线重写，答过的从「待回答」删掉，决定不跟的在「新线索」里留一条并注明「不跟」。
3. `lab lifeos reports write --day <YYYY-MM-DD> --body-file - --json`，保持已记录状态、更新 `updated_at`，旧正文自动留一份快照。再跑 `reports validate`。

回答里新说的事先看发生时间：目标日当天的补进这一篇，之后才定的留给对应那天。

✓ 每条已采纳的都有回读结果，没提到的仍留在「待回答」。

## 边界

写日报不等于可以改别的：没有本人对具体条目的点头，不写 Work、不改项目文档、不动 Git。DChat 只读私聊与项目清单声明的群聊，日历只读。周期报转 [`periodic.md`](periodic.md)。旧稿快照只在本人要求时用 `reports prune --apply` 清理。
