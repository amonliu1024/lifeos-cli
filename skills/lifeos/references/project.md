# Project 数字化工作流

通过项目根 `lifeos-project.json` 记录 LifeOS 与项目工作区需要共同识别的身份、在用状态和核心协作入口。文件由项目单边维护，LifeOS、Sessions、DChat 只读取，不复制这些字段。

## 写入门槛与边界

只有本人明确要求为项目创建、更新或校验 LifeOS 清单时才写项目工作区。先读取目标目录适用的 `AGENTS.md` 和现有清单；`scope` 使用该项目治理口径中的 `project` 或 `project-group`，但不增加自动同步或额外读取链路。

新建清单一律用 `lab lifeos project init`，不手写 JSON。清单只允许以下精确结构：

```json
{
  "schema_version": 1,
  "project_key": "stable-project-key",
  "name": "项目规范名称",
  "aliases": [],
  "scope": "project",
  "status": "active",
  "sources": {
    "dchat": {
      "groups": [
        {"vid": "123456", "name": "群名", "description": "与项目的关系"}
      ]
    },
    "cooper": {
      "resources": [
        {"link": "https://cooper.didichuxing.com/...", "name": "资源名", "description": "为什么是项目核心入口"}
      ]
    }
  }
}
```

不增加 `content_scope`、`since`、类型枚举、同步状态或其他推导字段。`scope` 只允许 `project` / `project-group`；`project_group` 不属于 v1 合同，发现后报告校验失败，不做转换。

`status` 只有 `active`（在用）和 `archived`（已归档），必填，由本人决定，不从目录位置、提交频率或 `CURRENT.md` 推断。归档的项目仍认得名字，历史照常可查，只是不再采集它的群聊和提交；项目暂停仍写 `active`，原因留在项目自己的状态文档。代码仓不写进清单，按目录自动发现。

## 来源准入

`sources.dchat.groups` 只维护与项目持续协作强相关的群聊。群聊一律用命令维护，不手改 JSON：

- 查看：`lab lifeos dchat groups list [--project KEY] [--query 群名关键词或群ID] [--json]`，一个群一行，列出全部所属项目。
- 登记：`lab lifeos dchat groups add <群ID> --project KEY --description "群与项目的关系"`，群名和会话类型由命令向 DChat 核实，并补采最近 30 天的消息，更早的不补。
- 补采：`lab lifeos dchat groups backfill <群ID>`，给已登记的群补最近 30 天的消息，`add` 提示没补全时也用它重跑；重复执行不会产生重复消息。
- 移除：`lab lifeos dchat groups delete <群ID> --project KEY`，只动指定项目，已采集的消息保留。

登记和移除都要本人明确给出群与项目；一个群属于多个项目时逐个执行。不维护单聊，也不把临时讨论群自动提升为核心群。`description` 只说明该群与项目的稳定关系。

`sources.cooper.resources` 统一承载协同文档、知识页面、协同表格和空间，不按资源类型拆字段。只纳入项目级核心入口，例如项目整体空间、需求/功能大盘、整体计划或唯一核心页面。普通 PRD、会议纪要、阶段材料、子目录和“某个库里所有文档”均不进入。判断不出读者会用它完成哪个项目级动作时保持不写。

每条来源都逐项判断；同一资源只写一处。名称和说明以当前已核实事实为准，不从文件名或旧记录猜测。

## 执行顺序

1. 确认项目根、当前 `AGENTS.md` scope、规范名称、别名和稳定 `project_key`。
2. 只读核实候选 DChat 群与 Cooper 核心入口；删除单聊、普通材料和整库枚举。
3. 没有清单时用命令创建，项目目录须已存在：

   ```bash
   lab lifeos project init <项目根> --name "项目规范名称" [--key KEY] [--alias 别名]... [--scope project-group]
   ```

   `--key` 省略时取目录名，`--scope` 省略时为 `project`。名称、标识和范围拿不准时先问本人。命令报清单已存在、标识或名称重复时停下来核对，不删旧清单、不改名绕过。它只建清单；README、AGENTS 等项目文档由 `$project-governance` 负责。
4. 群聊用 `dchat groups add/delete`；Cooper 入口、名称、别名和归档状态没有命令，最小更新清单里的对应字段。不顺手改项目状态文档。
5. 运行 `lab lifeos project validate <项目根>`；失败时只修清单，不绕过 Schema。
6. 运行 `lab lifeos project discover --json`，确认该 `project_key` 在已配置发现根中唯一有效；未覆盖项目根时，只有本人明确授权维护本机发现范围后才运行 `lab lifeos config project-root add <稳定上级目录>`。
7. 项目搬迁时保持键不变并重新发现即可，不需要改账本。用 `lab lifeos git repos list` 确认它的代码仓归属正确，用 `lab lifeos dchat groups list --project <project_key> --json` 确认群聊。

完成标准：清单位于正确项目根、精确通过校验并在 Catalog 中唯一可见；只含已核实的身份与状态、核心群聊和核心 Cooper 入口；LifeOS 没有第二份项目内容需要维护。
