# Periodic 工作流

周期报把一段时间内已落定的日报整理成更长的判断变化。已落定指 `recorded` 或 `confirmed`。它只消费 Reports Runtime 中已落定的日报，不重新读取 Sessions、Git、DChat 或 Work，也不补采证据。

## 一、确定周期与现状

把用户给出的周、月、季度、半年或自然年归一为 CLI 接受的规范周期：

- ISO 周：`YYYY-Www`（周一到周日）
- 自然月：`YYYY-MM`
- 自然季度：`YYYY-Q1` 到 `YYYY-Q4`
- 自然半年：`YYYY-H1` 或 `YYYY-H2`
- 自然年：`YYYY`

相对表达（本周、上周、本月、上季度、今年）按 `Asia/Shanghai` 当前日期换算；无法唯一确定时，只问会改变窗口的一个问题，不自行选择。

```bash
lab lifeos reports periodic path --period <PERIOD> --json
lab lifeos reports periodic sources --period <PERIOD> --json
```

先用 `path` 查既有状态，再用 `sources` 取得唯一窗口与来源。`sources` 每页返回 7 份已落定日报正文，首页 `coverage` 给出完整来源、缺失日与 draft 日；存在 `next_offset` 时继续 `--offset <next_offset>` 读至 `null`，逐页保留已收敛主线，不提前省略后续页。已确认周期报保持不变（仅本人明确重做时用 `begin --redo`）。没有已落定日报时停止，不用空白、draft 或重新采集的证据代替。

✓ 规范周期与窗口一致；全部分页已读完；缺失与 draft 日期未误写成「这些天无工作」。

## 二、建立跨日主线

按日期顺序读取全部来源日报。周期报的增量是单日读不出的弧线：同一目标从哪里出发、经过哪些改变判断/方案/交付层级的转折、最后停在哪里。

按共同目标归并，每条主线收敛四点：
1. 周期起点与当时不成立的状态；
2. 改变方向或终态的关键转折与原因；
3. 最新结论与证明力最强的结果；
4. 周期终态及换来的能力、判断或避免的代价。

日常动作、重复验证、已被替代的中间状态只用于理解，不逐日复述。不同项目只有真实服务同一目标才合并；交付层级严格沿用日报已写明的层级，不向上推导。

✓ 高重要性主线均有去向；非按日期拼贴；看每条主线标题和首段即可懂变化与终态。

## 三、写自适应草稿

导语用整个周期最重要的主题或判断收束，不逐项预告正文。周报可按「本周推进」「完成与上线」「经验与复盘」「踩坑与反思」组织（只留真实成立的章节）；月/季/半年/年报按周期真实主题自适应组织，不机械放大周报模板。

- **经验与踩坑**：只取自来源日报「想明白的」和主线中被推翻的判断（本人原判断被推翻且原因查清，或本人亲口说出的道理；写作者新归纳的不算；「踩坑」还须定位出可复用避免方式）。把跨日同类认识合并，或写出后续印证/推翻；无此类内容整节省略。
- **不设下周期清单**：不写「下周关注」「下月计划」，后续动作由项目与 LifeOS Work 维护。
- **缺口表达**：缺失日、draft 日、来源数量只在 CLI 输出与交付说明中交代，不进 frontmatter，也不为完整性硬写进正文；仅当缺口实质改变某主线可信范围时，在该主线旁自然说明。
- **视角**：延续个人复盘视角，从动作、判断和结果起笔，省去机械「我」与 Agent 取证/免责句。

✓ 形成跨周期新总结；无拼贴、无凑栏目、无下周期清单、无审计套话。

## 四、写入与确认

```bash
lab lifeos reports periodic begin --period <PERIOD> --json
lab lifeos reports periodic write --period <PERIOD> --body-file <PATH|-> --json
```

正文不含 frontmatter。若 `begin` 返回的来源清单与读取 `sources` 时不一致，重读来源后再写。

向本人交付草稿时，说明周期、已落定日报覆盖数、缺失日和 draft 日。本人明确确认后执行：

```bash
lab lifeos reports periodic confirm --period <PERIOD> --json
lab lifeos reports validate
```

✓ 草稿保持 `draft` 至本人确认后转为 `confirmed`，随后 `reports validate` 通过。

## 五、洞见候选

交付周期报草稿时，在对话里（不写进正文）另列最多三条洞见候选，只从两类挑：同一判断在不同日期的日报里反复出现，或日报保留了本人原话。每条写一句判断、一段来由及出处日期。先用 `lab lifeos work entries --kind insight --live --query <关键词>` 查重，已写进全局/项目规则、Skill 规则或已有有效洞见的不再提。

本人逐条确认后走 Work 写入分支调用 `lab lifeos work insight-add`；未确认的不写入，也不因确认周期报自动写入。已有洞见在本周期反复印证、值得沉淀成规则时，只提议去处，由本人写进规则后再 `entry-update <ID> --note "写进了哪里"`。

## 边界

Periodic 不创建或修改日报，不生成 Work，也不修改项目状态。周期报暂不进入 LifeOS Web。
