# LifeOS CLI 架构

本文描述当前仓库内部的模块、配置、存储、数据流和安全边界，并随 CLI 版本共同回滚。LifeOS 划分为三个信任区：公开代码仓库、本机私有配置和私有 Runtime；可复用行为进入版本管理，身份与本机路径通过配置提供，个人事实和辅助证据不进入 Git。可选的镜像目标是 Runtime 的只读下游，只接收显式推送的子集。

```text
lifeos-cli 仓库
  命令模块、适配器、校验、测试、通用 Agent Skill
                    |
                    v
~/.local/share/amon-lab/config/lifeos/config.json
  已启用的内置模块和本机来源配置
                    |
                    v
$LIFEOS_HOME（默认 ~/.local/share/amon-lab/data/lifeos）
  Work 权威事实、审计事件、上班簿、证据存储、日报与周期报
                    |
                    | lab lifeos push（手动、单向）
                    v
镜像目标 <target>/（可选）
  data/  Work 事实、审计事件、上班簿、日报与周期报原文
  site/  本机渲染的只读工作台，以 SSH 账户、root 或带 CAP_DAC_READ_SEARCH 的专用账户运行的静态服务托管
```

## 能力组合

`lifeos_modules` 是命令组合根：持有根 parser、home 屏与 `main`，所有命令域（含 Work）都通过 `COMMAND_MODULES` 静态注册表平级挂载；`lifeos.py` 只是带版本号的公开入口。静态注册让代码审查、打包和安全边界保持可见；配置不能指定导入路径，也不能加载任意代码。

可选能力在下一层使用相同模式：

- `lifeos_sessions.adapters.SESSION_SOURCES` 将受支持的来源名称映射到延迟加载的适配器工厂和来源根探测器。
- `lifeos_projects.sources.PROJECT_SOURCE_ADAPTERS` 负责项目清单中来源特有字段的校验。
- `lifeos_projects.catalog.ProjectCatalog` 从私人配置声明的根目录动态发现清单，隔离非法清单与同键冲突，并为 Work、Sessions、DChat 和 Git 提供唯一项目目录 seam。
- DChat 扫描从 Project Catalog 派生群 VID 并集；同一份清单关系同时决定群正文采集与项目索引，不用 Runtime 映射维护第二套 scope。
- `lifeos_config` 负责本机私有模块设置和无副作用的能力检查。
- `lifeos_web` 把现有 Work、上班簿与 Reports 读取入口投影为仅回环可达的只读页面；投影不落盘、不缓存，也不拥有任何个人事实。
- `lifeos_mirror`（命令 `lab lifeos push`）在 Work 与 Reports 锁内暂存 `data/`（Work 事实、审计事件、`reports/`），一次读取上班簿，供数据镜像和 `lifeos_web.publish` 渲染 `site/` 共用，再用 rsync 单向推到私有配置 `modules.mirror.target`；`site/` 以与回环服务相同的 `/api/*` 路径保存 JSON，前端不区分宿主，镜像端只读、不回写本机。

是否在某台机器上启用内置模块，始终是本机私有配置的选择。

## 数据 Owner

| 数据 | 唯一 Owner | 写入路径 |
| --- | --- | --- |
| 当前发布行为与 Schema | 仓库代码和文档 | 经审查的 Git 变更 |
| 项目身份与来源链接 | 项目根 `lifeos-project.json` | 项目维护者写入，再执行 `lab lifeos project validate` |
| 项目发现范围 | 私有配置 `modules.projects` | `lab lifeos config project-root` |
| 当前项目目录 | 动态 Project Catalog | 只读完整扫描；不持久化为第二事实源 |
| 已启用模块和本机路径 | 私有配置 | `lab lifeos config` 或模块配置命令 |
| 个人工作事实 | Work Runtime | 仅通过 `lab lifeos work` |
| 上下班时间 | 私有 Runtime 中的 `company-time.json` | 仅通过 `lab lifeos company-time set`，按归属日期锁内更新并原子替换 |
| Agent 会话派生数据 | Sessions Runtime | `lab lifeos sessions scan/rebuild/prune` |
| 本地提交证据 | Git Evidence Runtime | `lab lifeos git` |
| DChat 原始 revision 与索引 | DChat Runtime | `lab lifeos dchat scan` |
| 日历日程快照、循环会议出席名单与单场出席记录 | Calendar Runtime | `lab lifeos calendar scan`、`lab lifeos calendar series set`、`lab lifeos calendar attendance set` |
| 日报、周期报与每日时间账 | Reports Runtime | `lab lifeos reports` 与 Agent Skill；时间账仅 `lab lifeos reports time --write` |
| 镜像目标地址 | 私有配置 `modules.mirror` | `lab lifeos config mirror` |
| 镜像目标内容 | 本机 Runtime（镜像端只读） | 仅 `lab lifeos push` 整体替换 `data/` 与 `site/` |

Reports Runtime 以 `daily/` 保存由本机辅助证据生成的自然日日报，以 `periodic/` 保存只消费 confirmed 日报的周、月、季度、半年和年度报告。两类报告复用同一互斥锁、私有权限、原子替换与 draft/confirmed 状态；CLI 拥有周期窗口与状态，Agent Skill 拥有正文。逐日来源覆盖只在生成时由 CLI 计算和返回，不写入周期报。

每日时间账 `daily/<日期>.time.json` 是派生数据，由 `lifeos_reports.timeledger` 从当天就绪的 Sessions scan、日历索引与出席记录、上班簿确定性算出，不含生成时刻，同一输入逐字节一致；重算覆盖旧文件，不留 superseded 快照。一天的每分钟只归一个去处：已出席会议先占实际时长并计入所属项目，会话按本人每条消息所在的 15 分钟格计入，格内剩余分钟在活跃项目间轮流分配，未答复的会议只补空闲分钟并标为低可信度；上班簿只标上下班外，不增减分钟。归类按项目所在的项目群目录：`personal/` 为个人，其余项目群为工作，项目群内未对上项目的工作区按群计「未归项目」，项目根之外与临时目录为未映射。子代理、审阅与自动化线程不计入，只读会话元数据与消息时刻。

`lab lifeos web serve` 是本地读取 adapter，不是新的数据 Owner。它只接受回环地址，浏览器通过同源接口取得一次性投影；打开日报原文时，服务端根据日期从 Reports Runtime 根目录重新推导规范路径，不接受浏览器传入文件路径。静态资源来自仓内固定 package，不提供通用文件服务。周期报暂不投影到 Web。

派生 Markdown 和 SQLite 索引都不是替代事实源。Work 写入必须在同一个事务边界内完成互斥锁、校验、原子替换、审计事件和派生视图刷新。

新写入的幂等键从不可变来源身份派生，不使用时间或可变展示文字。已经存在的审计事件保持只追加，不为适配新的当前 Schema 批量改写。

## 项目清单

Schema 1 把稳定的项目外壳与来源适配器分开：

```json
{
  "schema_version": 1,
  "project_key": "example-project",
  "name": "示例项目",
  "aliases": [],
  "scope": "project",
  "sources": {
    "dchat": {"groups": []},
    "cooper": {"resources": []}
  }
}
```

核心层只校验项目身份和作用域，每个来源适配器只校验自己的 payload。当前仓库只接受 Schema 1，不包含公开前格式的读取 fallback 或迁移路径。

Project Catalog 扫描全部配置根，不跟随符号链接，也不从 Work 历史路径猜测项目。一个合法清单无需 Work 注册即可被证据模块消费；Work 的项目记录按 `project_key` 保存个人跟踪状态、状态原因和更新时间，不再生成或保存 `PRJ-*` 编号。项目移动后只要键不变且当前路径唯一，下一次扫描直接使用新位置；同键多路径全部隔离，单个非法或失联项目不会阻断其他项目。

## 证据流

```text
本机来源 --> 只读适配器 --> 规范化的私有 revision / index
                                      |
                                      v
                              有边界的 CLI 视图
                                      |
                                      v
                        Agent 解释 / 日报 / 周期报
```

来源适配器保留来源身份；输入不完整或未知时直接报告，不做猜测。Sessions、Git、DChat 和日历证据不会写入 Work。日报工作流可以组合这些证据；周期报只消费已经确认的日报正文，不回到这些底层来源。两类报告里的候选工作都只有经过用户单独授权后才能成为 Work 事实。

DChat 的 `p2p / extp2p` 私聊全部进入正文采集；`channel / extchannel` 只有 VID 至少由一份当前有效项目清单声明时进入。多个项目声明同一 VID 时只采集一次，索引保留全部项目关联；VID 从全部清单退出只停止后续正文读取，既有不可变 revision 继续保留。

DChat Service 负责最多三路会话读取，同一会话的窗口拆分保持顺序执行；工作线程返回独立结果，主流程按目录顺序汇总并上报进度，整轮结束后由 Store 统一保存。CLI 将进度写入 stderr，最终输出与持久化 Schema 保持不变。

日历经 DChat 同一个已批准的 dws wrapper 只读 D-Chat 日程：按日报的自然日窗口采集，`search` 单页上限 10 条时递归拆分窗口，每条日程只保留标题、起止时间、类型和参会人姓名，内容寻址存成不可变快照，scan manifest 只引用快照；回复状态、组织者、描述和链接不进 Runtime。循环会议的出席名单（`series.jsonl`）与单场出席记录（`attendance.jsonl`）都是 Calendar Runtime 里的只追加日志，当前值取最后一条；单场记录优先于系列名单，`attend` 可带所属项目（须在项目清单中）。日历索引为每场会给出生效的出席、来源与项目。日报 frontmatter 只在给出 `calendar_scan_id` 时带 `calendar_events` 与 `calendar_event_ids`，旧日报形状不变。

Sessions checkpoint 的 `cache_generation` 由来源 Adapter revision、shared extraction revision 和 Slice Schema 共同决定。来源特有解析变化只提升对应 Adapter revision，共享提取或判断语义变化提升 shared extraction revision。

同一份 Slice 有两类读取视图：`pack` 的 index 与 detail 按预算排序、抽样；`transcript` 按自然日完整输出，每轮的裁剪只取决于该轮自身，预算只决定在哪里分页，所以各页拼起来与不分页一致。自动审批放行的复核线程只计数，其余 Slice 一轮不缺。谁在说话由 `semantics` 在入库时判定：宿主放在前面的交接、侧聊、附件说明会剥掉，只留本人输入；其他 Agent、定时任务或宿主自动发出的提示仍开启一轮，但 `origin` 记为 `agent`。

Sessions 的工具状态由 `tool_results` 统一判定，适配器在同一 Turn 内按调用 ID 关联返回结果。工具记录只保存源文件相对位置、字节范围和内容哈希；`evidence` 负责 `sessions show --evidence-ref` 的来源目录检查、记录哈希核验与分页回读。原文留在来源文件，引用随 Slice revision 保存；Codex 原文被就地压缩为 `.jsonl.zst` 时自动回退读取；来源变化时需重新采集，来源已被轮换删除时报告来源已轮换（仅保留库内 Slice）。

Pi Adapter 读取 `~/.pi/agent/sessions` 的 v2/v3 树形 JSONL，以原生 user message ID 作为 Turn 身份，通过 `parentId` 归并真实分支事件；用 `/tree` 跳回更早处后，被跳过的轮次照常保留，只加 `branch_left` 标记；compaction、branch summary、扩展注入和 thinking 不进入正文。它与 Codex、Claude、SmartWork、DeepSeek、AntiGravity 共用同一 Slice、checkpoint 与清洗接口，不建立 Pi 专用存储。

AntiGravity Adapter 只读读取 `~/.gemini/antigravity-cli` 与 `~/.t3/userdata/providers/antigravity/*/antigravity-acp` 下 `brain/<conversation-id>/.system_generated/logs/transcript_full.jsonl`（缺失时回退 `transcript.jsonl`）及同根目录的 `conversation_summaries.db`（无 `-wal` 伴随文件时回退 `immutable=1` 只读），以 `USER_INPUT` step 作为 Turn 身份，剥离系统包装标签与 `thinking`，将 `tool_calls` 与后续 `GENERIC` step 关联为有界工具证据和原记录引用，不读取 `history.jsonl` 或二进制状态。

## 安全属性

- 配置 Schema 拒绝未知字段和疑似凭据字段，不充当通用秘密存储。
- Runtime 与配置默认位于仓库之外，并使用仅属主可访问的权限。
- 只读能力检查不会创建配置目录或 Runtime 目录。
- DChat 与日历在显式配置前保持禁用；日历只读，不创建、修改或回复任何日程。
- 数据只在显式运行 `lab lifeos push` 时离开本机，范围由 `lifeos_mirror.core` 的白名单唯一决定；Sessions、Git、DChat、日历证据、备份与配置不在其中。
