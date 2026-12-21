# DChat 证据参考

DChat 是 Daily 的可选 supporting evidence，补足私聊与项目核心群中的背景、反馈和协调。常规日报已在 [`daily.md`](daily.md) 内联基本流程；遇到 `partial`、预算截断、IPC 报错、群聊归属冲突或需要核定消息证明力时读取本文件。

## 采集门与异常

1. **优先复用 `prepare` 结果**：`reports prepare` 已报告 `sources.dchat.ready=true` 时，直接读 `dchat index`，不重复跑 `validate` 或 `scans`。
2. **`ready=false` 或排查异常时**：若 `enabled=false` 跳过本分支；需要重扫时执行 `lab lifeos dchat scan --from <from> --to <to> --json`，必要时用 `lab lifeos dchat validate --json` 检查私有归档完整性。`partial` 或失败不等于没有消息，先读 warning，无法证明的范围留为缺口。`all_conversations_skipped` 表示一条消息都没读（多半是 D-Chat 会话目录没刷新），不能写成当天没人说话；隔几分钟重扫同一窗口。
3. **IPC 权限报错**：DWS 返回 `client_ipc_forbidden` 或 debug 出现 `workspace-server` socket 的 `Permission denied / Operation not permitted` 时，保持原命令与范围不变，在交互环境下申请沙箱外重跑（不启动、切换或操作桌面客户端）；无人值守定时任务直接降级 `--draft` 并注明缺 DChat。
4. **索引完整性**：读取无会话过滤的完整 `lab lifeos dchat index --from <from> --to <to> --json`；`source_status=unknown` 时不得把空结果当成当天无消息。

## 筛选、范围铁律与渐进深读

- `dchat index` 为每个会话给出 `type`、`messages`、`senders`（发言人消息计数）、`project_candidates` 和 `projects_confirmed`。按此筛选出需读原文的会话（`messages > 0` 的私聊、本人发言或与当天主线相关的项目群，以及 `senders` 为空但 `messages > 0` 的会话），再运行：

```bash
lab lifeos dchat pack --from <from> --to <to> --conversation <conversation-id> --max-bytes 100000 --json
```

- **预算边界**：只有 `budget.omitted_messages == 0` 才能声称该会话窗口内归档正文已读完；否则加大 `--max-bytes`、缩窄窗口或声明省略边界。不一次性把整日所有聊天装进上下文。
- **结构化 `type` 铁律**：`p2p / extp2p` 一律按正常私聊采集，不得凭账号名、头像、发送者名或语气推断为机器人/官方账号；仅 `type` 明确为 `official / p2bot / p2ai` 时排除。`channel / extchannel` 仅 VID 出现在当前有效项目清单中才读正文，不得以群名、活跃度、本人发言或关键词绕过 scope。

## 消息证明力

- **状态确认**：责任由已有任务、项目记录或明确认领确认。执行负责人的完成反馈、接收方的验收确认、决策者的拍板，在对象、范围、实际时间吻合且无直接冲突时，支持对应业务状态；部分完成只解除对应部分。
- **上线通知**：按编号或对象核对对应系统详情与状态时间；详情成立支持已上线，实际可用范围和效果仍需各自证据。
- **弱线索**：转述、推测、对象不明的肯定答复只作线索；Agent 自述成功须核执行结果。Work 关闭、Git 提交和聊天转述只证明各自发生的事实。

## 项目归属判断

- `projects_confirmed=true` 表示群聊已由当前 Project Catalog 的 `lifeos-project.json` 声明；`project_candidates` 是派生范围，不代表每条消息都属于这些项目。按实际内容归为零个、一个或多个项目（同一会话可拆入多条主线）。
- 私聊不进项目清单，`projects_confirmed=false` 属正常；日报可做临时归属但不持久化。群聊出现稳定新项目关系或与清单冲突时，写进「待回答」并说明证据；维护清单须本人另行授权转 [`project.md`](project.md)。

✓ 引用事实有原文与明确预算边界；状态结论与责任、对象、范围、时间相符；缺口与冲突已交 Daily。
