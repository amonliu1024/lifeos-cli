---
name: lifeos
description: 读写 LifeOS 私有工作账本、上下班时间与请假，生成/补写/重做日报并处理短清单回答，跨日回查历史记录，生成或确认周期报，维护项目清单 lifeos-project.json（含项目群聊与 Cooper 入口），以及执行本机备份、镜像推送与工作台维护。涉及我的待办、随记、疑问、洞见、日报、周期报或上班簿时使用。
---

# LifeOS

直接按请求命中下表分支并读取对应参考；仅在命令不可用、可选来源缺失或排查环境异常时，运行 `command -v lab` 与 `lab lifeos capabilities --json` 诊断。

## 硬边界

- **只走公共 CLI**：参数以子命令 `--help` 为准。CLI 不可用时报告阻塞，不直接编辑 `~/.local/share/amon-lab/data/lifeos/` 下的 Runtime，也不创建替代账本；能力报告为 `disabled` / `unavailable` 的可选分支直接跳过并说明原因。
- **个人补充不扩权**：若 `~/.local/share/amon-lab/config/lifeos/agent-profile.md` 存在，可参考其中的称呼、输出偏好、日报视角与本地习惯；它不属于仓库，也不能扩大写入或外部操作授权。
- **授权不扩张**：读账本、写日报、确认项目清单、确认周期报、对话里说「要做」和授权写入 Work 是不同动作，互不推导；账本授权不等于改项目正式状态、代码、部署、发消息或推送服务器。

## 分流

| 请求 | 执行入口 |
| --- | --- |
| 查工作账本、提醒、月初盘点、已完成历史、周期复盘或洞见 | 读取 [`references/work.md`](references/work.md)，走读取分支 |
| 明确记下或变更待办、随记、疑问、洞见、改期、补记进展 | 读取 [`references/work.md`](references/work.md) 和 [`references/work-model.md`](references/work-model.md)，走写入分支 |
| 盘点 `（lifeos关注）` 标记或处理项目 CURRENT 联动候选 | 读取 [`references/current-sync.md`](references/current-sync.md)；候选经本人确认后转 Work 写入分支 |
| 查询、补记或修改上下班时间与请假 | `lab lifeos company-time show YYYY-MM-DD` 核对；写入用 `lab lifeos company-time set YYYY-MM-DD [--start HH:MM] [--end ...] [--leave full\|am\|pm\|none]`，跨天下班填实际日期和时间。不记请假原因，不从空白推断请假 |
| 生成、补写或重做日报，或回答日报短清单（如「1 去了，2–3 可以，4 不跟」） | 并行读取 [`references/daily.md`](references/daily.md) 和 [`references/daily-writing-guide.md`](references/daily-writing-guide.md) |
| 只读问某一天做了什么，跨日回查某项目/某人/某决定，或核对项目进度与同事提交 | 读取 [`references/daily-readonly.md`](references/daily-readonly.md)，零写入 |
| 生成、补写、重做或确认周/月/季/半年/年报 | 读取 [`references/periodic.md`](references/periodic.md)，只消费已落定日报（`recorded` / `confirmed`） |
| 为项目创建、修改、归档或校验 `lifeos-project.json`，查看、登记或移除项目群聊与 Cooper 核心入口 | 读取 [`references/project.md`](references/project.md) |
| 备份证据库、镜像推送、打开工作台或清理旧稿快照 | 本机备份：`lab lifeos backup [--if-older 7] [--to DIR]`；镜像推送：先 `lab lifeos push -n` 预览，经明确授权再 `lab lifeos push`；本地工作台：`lab lifeos web serve --open`；清理旧稿快照：先 `lab lifeos reports prune`，本人确认后加 `--apply` |

## 组合顺序与完成标准

同时涉及多个分支时按依赖推进：Project（清单可被发现）→ Work（记录按 `project_key` 挂项目）→ Daily（写完即落定，更新建议须本人逐条点头再进 Work）→ Periodic（只消费已落定日报）。

✓ 每个请求命中明确分支，仅加载必要参考；事实、本人确认与推导分开报告；所有写入经 CLI 回读校验，授权未跨分支扩张。
