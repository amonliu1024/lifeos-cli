# 会话证据参考

需要深读会话正文、处理 `partial` / `interrupted_with_result` 或核对异常采集时读取本文件。Daily 工作流负责顺序与叙事，本文件负责证据语义。

## 来源采集门与排错

- `transcript`、`list` 和 `show` 只读 `$LIFEOS_HOME/evidence.sqlite`，不回源。结构完整但轮次为零不能证明窗口已扫描；`sessions scans` 空结果只表示没有匹配的 manifest，不代表没有会话或采集未执行——核验现状用 `sessions usage` 和 `sessions list --source <来源>`，先按实际发生时间选窗。
- Daily 复用的 scan 须覆盖目标自然日窗口、`status=complete|partial`、包含全部已启用来源且无 `failed` 来源，且扫描时间晚于自然日结束（`reports prepare` 已自动校验并在 `sources.sessions.ready` 给出结果）。`partial` 可继续使用，但必须审计并披露缺口边界。
- 必需来源缺失、失败或不可读时停下报 Pending，不把空结果写成「当天无工作」。只有全来源 scan 成功且确认告警不隐藏目标日工作时，才能判当天无会话。
- **`sessions rebuild` 高危边界**：用于全量重扫重建会话表（默认预演，`--apply` 才替换），**日常写日报禁止调用**；仅在本人明确要求维护或修复会话库时使用。

## 渐进深读

1. **全天对话稿**：`lab lifeos sessions transcript --day <YYYY-MM-DD>`，按页尾 `--offset` 读至末页（不抽样；自动审批复核线程只计数）。
2. **定向检索**：`lab lifeos sessions list --from <ISO> --to <ISO> [--source ...] [--conversation ...] [--workspace ...] [--query <词>] --json`（时间须带时区）。
3. **单轮深读**：答复被截断，或某轮承载终态结果、验证、矛盾与中断边界时，用 `lab lifeos sessions show <slice-id> --json` 查完整文本、工具状态与验证摘要。
4. 次要工作在行动、结果和边界成立后即停；信息不足保留缺口，不从邻近轮次或 Agent 自述臆补。

## 输入审计与异常信号

- 短时间集中出现大量同时间戳切片，或无关项目在同一秒聚集；
- 侧聊重复带入母会话前几轮（同一段工作只计一次）；
- 单条长会话含多个独立工作目标（按实际语义拆开）；
- `show` 的原生 ID 或正文显示导入历史/宿主上下文（导入上下文只说明来源，不算导入时刻发生的工作；Codex 输出仍出现 `external-import-turn-*` 属采集缺陷）。

## 生命周期、中断与结论强度

- `incomplete` / `partial`：记录不完整或来源有告警，保留缺口边界。
- `interrupted_with_result`：中断前已观察到结果，不代表完成；引用时注明「中断时已观察到的结果」并保留剩余边界。
- `explicit_abort_without_work`（记在 `session_omissions`）：无本人正文、无实质工作的空中断，不进正文。
- `agent_message` 只证明说过，不证明成功；`origin: user` 不单独证明本人意图（宿主注入、任务说明、粘贴日志、审批裁决、压缩上下文与脚手架只作上下文）。工具摘要中 `passed` 证明调用成功，`failed`/`interrupted` 留边界，`pending`/`unknown` 不能当成功；工具调用量不代表重要性或验证程度。

按时间顺序核对主线，严格分开交付层级（前一层不得推导后一层；同等证据强度下最新表述才覆盖旧表述）：

```text
实现 → 本地测试 → 本地 Runtime → 提交 → 推送 → 部署 → 目标环境验证
```

✓ scan 可信或已标 Pending；对话稿已读至末页；核心主线具备终态证据与交付层边界。
