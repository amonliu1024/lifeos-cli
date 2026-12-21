# 会话证据参考

需要深读会话正文、处理 `partial` / `interrupted_with_result` 或核对异常采集时，先读取本文件。Daily 工作流负责顺序和叙事，本文件负责证据语义。

## 来源采集门

- `transcript`、`list` 和 `show` 查询 `$LIFEOS_HOME/evidence.sqlite`，不读取来源应用。结构完整但轮次为零的查询结果，不能证明来源窗口已经扫描。
- Daily 复用的 scan 必须覆盖目标自然日窗口，`status=complete` 或 `status=partial`，列出私有配置中全部已启用 Sessions 来源，并且没有来源为 `failed`。复用前用 `sessions validate --scan <id>` 校验。`partial` 表示已保留证据，但存在不完整 Slice 或来源告警；可以继续使用，但必须审计并披露缺口边界。
- 没有可复用 scan 时，执行一次精确窗口的 `sessions scan --source all --from <from> --to <to> --json` 并校验返回的 scan。来源缺失、失败或不可读应标记 Pending，不能当作当天没有工作。只有全来源 scan 成功且确认告警不会隐藏目标日工作时，才能得出当天无会话的结论。

## 渐进深读

1. **先读全天对话稿**：`lab lifeos sessions transcript --day <YYYY-MM-DD>`，按页尾 `--offset` 读到最后一页。每一轮都在，不抽样；自动审批放行的复核线程只计数，其余轮次按会话分组完整呈现。
2. **定向检索**：按关键词、来源、会话或目录筛选时，用 `lab lifeos sessions list --from <from> --to <to> [--source ...] [--conversation ...] [--workspace ...] [--query <词>] --json`，时间要带时区。
3. **单轮深读**：答复被截断，或某轮承载终态结果、验证、矛盾与中断边界时，用 `lab lifeos sessions show <slice-id> --json` 查看该轮完整文本、工具调用状态与验证摘要。
4. 次要工作在行动、结果和边界已经成立后停止；信息不足时保留证据缺口，不得从邻近轮次或 Agent 自述中臆补。

## 输入审计与异常检查

整理日报材料前，留意下列可能让自然日盘点失真的信号：

- 短时间内集中出现大量同时间戳切片，或无关项目在同一秒聚集；
- 侧聊重复带入母会话前几轮（同一段工作只计一次，不重复累计）；
- 单条长会话里包含多个彼此独立的工作目标（按实际语义拆开）；
- `show` 的原生 ID 或正文显示导入历史或宿主上下文（应用导入的上下文只说明来源，不算作导入时刻发生的工作；Codex 输出中仍出现 `external-import-turn-*` 属于采集缺陷）。

## 生命周期与中断语义

- `incomplete` / `partial`：该轮记录不完整或来源扫描存在告警，使用时保留缺口边界。
- `interrupted_with_result`：中断前已观察到结果，但不代表完成。日报引用该结果时写明「中断时已观察到的结果」，并保留剩余边界。
- `explicit_abort_without_work`（记在 `session_omissions`）：无本人正文、无实质工作的空中断，不进入日报正文。

## 结论强度

`agent_message` 只能证明说过，不证明成功。`origin: user` 也不能单独证明是本人意图；宿主注入规则、任务说明、粘贴日志、审批裁决、压缩上下文和机器脚手架只作上下文，不当作本人要求或工作结果。工具摘要按返回状态判断：`passed` 证明该调用返回成功；`failed`、`interrupted` 保留失败或中断边界；`pending`、`unknown` 不能当成已成功。`verifications` 只描述所列检查，工具调用量不代表工作重要性或验证程度。

先按时间顺序核对一条工作主线，再分开保留交付层级：

```text
实现 → 本地测试 → 本地 Runtime → 提交 → 推送 → 部署 → 目标环境验证
```

一层证据不能声称后一层结果。只有对同一结论至少具有同等证据强度时，最新表述才覆盖旧表述。

完成标准：自然日 scan 可信或已明确标记 Pending；对话稿已读至最后一页；每条核心工作主线都有终态证据和交付层边界。
