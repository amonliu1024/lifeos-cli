# 项目清单

项目根的 `lifeos-project.json` 记录项目身份、在用状态、核心群聊和 Cooper 核心入口。文件归项目所有，LifeOS 直接读取，不另存一份。

## 写入前提

只有本人明确要求创建、修改或校验清单时才写。先读目标目录适用的 `AGENTS.md` 和现有清单；项目名称、标识、范围、群或链接有一项拿不准就先问，不从文件名或旧记录猜。

能用命令写的都用命令，参数以 `--help` 为准：

| 要做的事 | 命令 |
| --- | --- |
| 新建清单 | `lab lifeos project init <项目根> --name "规范名称" [--key KEY] [--alias 别名] [--scope project-group]` |
| 查群聊 | `lab lifeos dchat groups list [--project KEY] [--query 群名或群ID]` |
| 登记群聊 | `lab lifeos dchat groups add <群ID> --project KEY --description "群与项目的关系"` |
| 补采群聊 | `lab lifeos dchat groups backfill <群ID>` |
| 移除群聊 | `lab lifeos dchat groups delete <群ID> --project KEY` |
| 查 Cooper 入口 | `lab lifeos project cooper list [--project KEY] [--query "名称、资源ID或链接"]` |
| 登记 Cooper 入口 | `lab lifeos project cooper add "<链接>" --project KEY --name "资源名" --description "为什么是核心入口"` |
| 移除 Cooper 入口 | `lab lifeos project cooper delete "<链接>" --project KEY` |
| 查在用项目需求与推进 | `lab lifeos project records [--project KEY] [--json]` |
| 改名称、别名、范围或归档 | 没有命令，只改清单里的 `name`、`aliases`、`scope`、`status`，改完校验 |

改已登记的群说明或 Cooper 名称、说明时，先 `delete` 再 `add`。链接一律加引号，否则带 `?` 的链接会被 zsh 拦下。

## 字段判断

- **`project_key`**：小写 kebab-case，默认取目录名。Work 记录靠它挂项目，定下后不改，项目搬迁也不改。
- **`scope`**：按项目治理口径写 `project` 或 `project-group`。
- **`status`**：`active`（在用）或 `archived`（已归档），由本人决定，不从目录位置、提交频率或 `CURRENT.md` 推断。归档后名字和历史照常可查，不再采集群聊和提交；项目暂停仍写 `active`。
- 代码仓按目录自动发现，不写进清单；也不增加其他字段。

## 哪些来源可以登记

登记和移除都要本人明确给出项目与对象。说明只写它与项目的稳定关系。

**群聊**：只收与项目持续协作强相关的群，不收单聊，临时讨论群不自动提升。一个群属于多个项目时逐个执行。群名由命令向 DChat 核实，首次登记会补采最近 30 天的消息；提示没补全时用 `backfill` 重跑，不会产生重复消息。

**Cooper**：只收读者会反复打开、用来完成项目级动作的入口，说不出是什么动作就不登记。

| 收 | 不收 |
| --- | --- |
| 项目整体空间或知识库；与其他项目共用空间时，本项目的专属目录 | 专属目录下面的子目录、「某个库里所有文档」 |
| 需求或功能大盘、整体计划、唯一核心页面 | 普通 PRD、会议纪要、阶段材料 |

登记前做两件事：用 `cooper list --query <资源ID>` 查有没有登记过，同一资源只写一处；用 `$smartwork-cli` 打开链接核对标题，因为 `cooper add` 只检查链接格式，登记成功不代表链接能打开。没有 `$smartwork-cli` 或无权访问时，以本人给的名称为准，并在回复里说明没有核对。

## 执行顺序

1. 确认项目根、规范名称、标识和范围。没有清单就 `init`，目录须已存在。报清单已存在、标识或名称重复时停下来核对，不删旧清单，也不换名绕过。
2. 按上面的标准逐条登记群聊和 Cooper 入口。
3. 运行 `lab lifeos project validate <项目根>`，失败时只修清单。
4. 运行 `lab lifeos project discover --json`，确认标识唯一且没有错误。项目不在发现范围内时，经本人授权再运行 `lab lifeos config project-root add <稳定上级目录>`。
5. 项目搬迁后重新发现即可，不用改账本；用 `lab lifeos git repos list` 确认代码仓归属。

清单只管 LifeOS 认得这个项目；README、AGENTS 等项目文档由 `$project-governance` 负责，项目状态由 `$project-management` 负责，不顺手改。

✓ 清单校验通过，在发现结果中唯一可见，登记的群聊和 Cooper 入口都经 `list` 回读确认。
