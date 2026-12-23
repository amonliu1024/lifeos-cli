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
  work/               Work 权威事实（entries.json、events.jsonl）
  company-time.json   上班簿
  reports/            日报与周期报（daily/、periodic/）
  evidence.sqlite     四路纯本地辅助证据
  .state/             隐藏运行态（locks/ 与 backups/）
                    |
                    | lab lifeos push（单向）
                    v
镜像目标 <target>/（可选）
  data/  work/、company-time.json 与 reports/ 原文
  site/  本机渲染的只读工作台，以 SSH 账户、root 或带 CAP_DAC_READ_SEARCH 的专用账户运行的静态服务托管
```

## 能力组合

`lifeos_modules` 是命令组合根：持有根 parser、home 屏与 `main`，所有命令域（含 Work）都通过 `COMMAND_MODULES` 静态注册表平级挂载；`lifeos.py` 只是带版本号的公开入口。静态注册让代码审查、打包和安全边界保持可见；配置不能指定导入路径，也不能加载任意代码。

可选能力在下一层使用相同模式：

- `lifeos_sessions.adapters.SESSION_SOURCES` 将受支持的来源名称映射到延迟加载的适配器工厂和来源根探测器。
- `lifeos_projects.sources.PROJECT_SOURCE_ADAPTERS` 负责项目清单中来源特有字段的校验。
- `lifeos_projects.catalog.ProjectCatalog` 从私人配置声明的根目录一次遍历，同时发现项目清单和本地 Git 检出，隔离非法清单与同键冲突，并为 Work、Sessions、DChat 和 Git 提供唯一项目目录 seam。
- `lifeos_projects.records` 只读在用项目的 `docs/product/requests.md` 与 `CURRENT.md`，取标题、状态、完成日期、下一步和两者的关联，其余字段原样带出，并供只读工作台、`lab lifeos project records` 与 `lab lifeos reports prepare` 共用（按 `Asia/Shanghai` 当日计算 `days_until_due`）。写法不符合约定时只在对应项目或条目上附原因，不猜测、不中断其他项目。
- DChat 扫描从 Project Catalog 的在用项目派生群 VID 并集；同一份清单关系同时决定群正文采集与项目索引，不用 Runtime 映射维护第二套 scope。
- `lifeos_config` 负责本机私有模块设置和无副作用的能力检查。
- `lifeos_web` 把现有 Work、上班簿、Reports 与项目需求、推进的读取入口投影为仅回环可达的只读页面；投影不落盘、不缓存，也不拥有任何个人事实。
- `lifeos_mirror`（命令 `lab lifeos push`）在 Work 与 Reports 锁内暂存 `data/`（Work 事实、审计事件、`reports/`），一次读取上班簿，供数据镜像和 `lifeos_web.publish` 渲染 `site/` 共用，再用 rsync 单向推到私有配置 `modules.mirror.target`；`site/` 以与回环服务相同的 `/api/*` 路径保存 JSON，项目的需求与推进只在这份快照里，不进 `data/`，前端不区分宿主，镜像端只读、不回写本机。

是否在某台机器上启用内置模块，始终是本机私有配置的选择。

## 数据 Owner

| 数据 | 唯一 Owner | 写入路径 |
| --- | --- | --- |
| 当前发布行为与 Schema | 仓库代码和文档 | 经审查的 Git 变更 |
| 项目身份、在用状态与来源链接 | 项目根 `lifeos-project.json` | 用 `lab lifeos project init` 创建，群聊用 `lab lifeos dchat groups add/delete`，Cooper 入口用 `lab lifeos project cooper add/delete`，其余由项目维护者写入，再执行 `lab lifeos project validate` |
| 项目发现范围 | 私有配置 `modules.projects` | `lab lifeos config project-root` |
| 当前项目与 Git 仓库目录 | 动态 Project Catalog | 只读完整扫描；不持久化为第二事实源 |
| 已启用模块与本机路径 | 私有配置 | `lab lifeos config` 或模块配置命令 |
| 个人工作事实 | Work Runtime | 仅通过 `lab lifeos work` |
| 上下班时间 | 私有 Runtime 中的 `company-time.json` | 仅通过 `lab lifeos company-time set`，按归属日期锁内更新并原子替换 |
| 四路辅助证据（Sessions / DChat / Git / Calendar） | 私有 Runtime 中的 `evidence.sqlite` | `lab lifeos sessions scan/rebuild`、`lab lifeos git scan`、`lab lifeos dchat scan`、`lab lifeos calendar scan/series/attendance` |
| 日报与周期报 | Reports Runtime | `lab lifeos reports` 与 Agent Skill |
| 镜像目标地址 | 私有配置 `modules.mirror` | `lab lifeos config mirror` |
| 镜像目标内容 | 本机 Runtime（镜像端只读） | 仅 `lab lifeos push` 整体替换 `data/` 与 `site/` |

Reports Runtime 以 `daily/` 保存由本机辅助证据生成的自然日日报，以 `periodic/` 保存只消费已落定日报的周、月、季度、半年和年度报告。两类报告复用同一互斥锁、私有权限与原子替换。日报状态为 `draft → recorded`：带会话扫描写入且正文合格即落定，不需要本人确认；改版前的 `confirmed` 日报保留原状态，同样算已落定。周期报状态仍是 `draft → confirmed`。日报 frontmatter 只允许 `day`、`status`、`generated_at`、`recorded_at`、`confirmed_at` 与 `updated_at`，落定后改正文时更新 `updated_at` 并先给旧稿留 superseded 快照。CLI 拥有周期窗口与状态，Agent Skill 拥有正文。逐日来源覆盖只在生成时由 CLI 计算和返回，不写入周期报。

`lab lifeos web serve` 是本地读取 adapter，不是新的数据 Owner。它只接受回环地址，浏览器通过同源接口取得一次性投影；打开日报原文时，服务端根据日期从 Reports Runtime 根目录重新推导规范路径，不接受浏览器传入文件路径。静态资源来自仓内固定 package，不提供通用文件服务。周期报暂不投影到 Web。

Work 写入必须在同一个事务边界内完成互斥锁、校验、原子替换和审计事件追加；锁文件与事务快照统一存放在 `$LIFEOS_HOME/.state/`（`locks/` 与 `backups/`），不与业务数据混排。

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
  "status": "active",
  "sources": {
    "dchat": {"groups": []},
    "cooper": {"resources": []}
  }
}
```

核心层只校验项目身份、作用域和状态，每个来源适配器只校验自己的 payload。当前仓库只接受 Schema 1，不包含公开前格式的读取 fallback 或迁移路径。

Project Catalog 扫描全部配置根，不跟随符号链接，也不从 Work 历史路径猜测项目。一个合法清单无需注册即可被 Work 和证据模块消费；Work 不保存项目表，每一笔只存 `project_key`，写入时要求项目能找到，之后找不到只提醒、不拒绝读写。`status` 为 `archived` 的项目保留身份解析，DChat 与 Git 采集跳过它；归档只由这个字段决定，不看目录位置。项目移动后只要键不变且当前路径唯一，下一次扫描直接使用新位置；同键多路径全部隔离，单个非法或失联项目不会阻断其他项目。

## 证据流

```text
本机来源 --> 只读适配器 --> $LIFEOS_HOME/evidence.sqlite（统一 scan_runs + 分域表）
                                      |
                                      v
                              有边界的 CLI 视图
                                      |
                                      v
                        Agent 解释 / 日报 / 周期报
```

四路辅助证据共用 `lifeos_evidence` 提供的单一 SQLite 底盘 `$LIFEOS_HOME/evidence.sqlite`（WAL 模式、属主 `0600` 权限、正文载荷 `zlib` 压缩）：统一由 `scan_runs` 记录四路扫描窗口与摘要，各域数据落入各自事实表（`session_turns` + 无内容表 `session_turns_fts`、`session_checkpoints`、`session_omissions`、`dchat_conversations`、`dchat_messages`、`git_commits`、`calendar_events`、`calendar_rules`），彻底取消按条散落 JSON 文件和历史多份快照。Work 事实、上班簿与报告继续保持纯文本文件，与证据库隔离。 `lab lifeos backup` 用 SQLite 在线备份在同一把锁内逐页复制，通过完整性检查后才改名落盘，再清理旧备份；记录最全的一份始终保留，避免原库悄悄丢数据后把好备份轮换掉。

来源适配器保留来源身份；输入不完整或未知时直接报告，不做猜测。Sessions、Git、DChat 和日历证据不会写入 Work。日报工作流可以组合这些证据；周期报只消费已落定的日报正文，不回到这些底层来源。两类报告里的候选工作都只有经过用户单独授权后才能成为 Work 事实。

Git 仓库不登记：Catalog 遍历时遇到 `.git` 目录就算一个检出（`.git` 是文件的 worktree 与 submodule 不算），`repo_key` 是目录名，归属取最近的项目清单。`git scan` 只读本地历史，只收本人的提交：作者邮箱等于任一已发现仓库的 `user.email`，这样在一个仓里误用另一个身份提交也不会漏，按 `(repo_key, commit_id)` 去重存入 `git_commits`，支持通过 `lab lifeos git list --from ... --to ...` 跨日按时间窗口或项目检索；两个在采集的检出同名时，这一项记为失败并写明两个路径；发现根没扫完整时整次拒绝，避免漏仓。

同事的提交不进证据库，由 `lab lifeos git activity` 现查：最多四个仓并行 `git fetch`，不等待口令输入，单仓 60 秒超时，再读本地与远端跟踪分支上所有人的提交。这是 Git 模块唯一联系远端的入口，只更新远端跟踪引用，不改工作区和本地分支。拉取失败时恢复原有的 `FETCH_HEAD`，让代码更新时间保持为上次成功拉取的时间。

DChat 的 `p2p / extp2p` 私聊全部进入正文采集；`channel / extchannel` 只有 VID 至少由一份当前有效项目清单声明时进入。多个项目声明同一 VID 时只采集一次，索引保留全部项目关联；VID 从全部清单退出只停止后续正文读取，既有记录继续保留。`dchat groups add/delete` 直接改对应项目的清单：登记前从 DChat 会话目录确认 VID 是群聊并取群名，写入时锁项目根目录、校验后原子替换。群首次登记时补采最近 30 天的消息，已登记的群用 `dchat groups backfill` 补；补采只写会话与消息，不记 `scan_runs`，因为一条扫描记录代表窗口内全部会话都读过。会话元数据每个会话只留最新一行（`dchat_conversations`），消息正文经 `zlib` 压缩按 `(conversation_id, message_id)` 去重存于 `dchat_messages`，支持任意时间窗口 `index` 与 `pack` 查询。

DChat Service 负责最多三路会话读取，同一会话的窗口拆分保持顺序执行；工作线程返回独立结果，主流程按目录顺序汇总并上报进度，整轮结束后由 Store 在事务内统一写入 `evidence.sqlite`。会话目录里最后一条消息早于窗口起点的会话不读；如果全部会话都因此跳过，目录可能还没刷新，Service 会重读目录两次，仍是全部跳过就把这次扫描记为 `failed`（`all_conversations_skipped`），不更新任何会话。CLI 将进度写入 stderr，最终输出格式保持不变。

日历经 DChat 同一个已批准的 dws wrapper 只读 D-Chat 日程：按自然日窗口采集，`search` 单页上限 10 条时递归拆分窗口，每条日程只保留标题、起止时间、类型和参会人姓名，按 `(event_id, dtstart, dtend)` 去重写入 `calendar_events`；回复状态、组织者、描述和链接不进 Runtime。循环会议的出席名单与单场出席记录统一存在 `calendar_rules` 表中，单场记录优先于系列名单，`attend` 可带所属项目（须在项目清单中）。`calendar index` 直接按任意时间窗口查询事件并计算生效的出席、来源与项目。

Sessions checkpoint 的 `cache_generation` 由来源 Adapter revision、shared extraction revision 和 Slice Schema 共同决定。来源特有解析变化只提升对应 Adapter revision，共享提取或判断语义变化提升 shared extraction revision。

Sessions 入库前剥离 `origin=system_injected` 噪声块与原文件偏移引用，将规范化 Slice 经 `zlib` 压缩写入 `session_turns`；同时以无内容表 FTS5（`content=''`，`unicode61` 分词并做中日韩单字切分）只索引有界标题、本人提问与最终答复摘要，不保存第二份全文副本。读取入口统一为三类：`transcript` 按自然日完整输出全部轮次（自动审批放行的复核线程只计数），每轮裁剪只取决于该轮自身、分页拼接与不分页一致；`list` 支持按时间、来源、项目与 `--query` 全文检索；`show` 返回单轮完整解压内容与工具状态摘要。`sessions rebuild` 先在临时数据库中全量构建，再在单事务内原子替换目标表，并保留来源文件已被轮换删除的历史 Slice。

谁在说话由 `semantics` 在入库时判定：宿主放在前面的交接、侧聊、附件说明会剥掉，只留本人输入；其他 Agent、定时任务或宿主自动发出的提示仍开启一轮，但 `origin` 记为 `agent`。工具状态由 `tool_results` 在同一 Turn 内按调用 ID 关联判定；Codex 原文被就地压缩为 `.jsonl.zst` 时由 `scan_io` 自动回退流式读取。

Pi Adapter 读取 `~/.pi/agent/sessions` 的 v2/v3 树形 JSONL，以原生 user message ID 作为 Turn 身份，通过 `parentId` 归并真实分支事件；用 `/tree` 跳回更早处后，被跳过的轮次照常保留，只加 `branch_left` 标记；compaction、branch summary、扩展注入和 thinking 不进入正文。它与 Codex、Claude、SmartWork、DeepSeek、AntiGravity 共用同一 Slice、checkpoint 与清洗接口，不建立 Pi 专用存储。

AntiGravity Adapter 只读读取 `~/.gemini/antigravity-cli` 与 `~/.t3/userdata/providers/antigravity/*/antigravity-acp` 下 `brain/<conversation-id>/.system_generated/logs/transcript_full.jsonl`（缺失时回退 `transcript.jsonl`）及同根目录的 `conversation_summaries.db`（无 `-wal` 伴随文件时回退 `immutable=1` 只读），以 `USER_INPUT` step 作为 Turn 身份，剥离系统包装标签与 `thinking`，将 `tool_calls` 与后续 `GENERIC` step 关联为有界工具证据和原记录引用，不读取 `history.jsonl` 或二进制状态。

## 安全属性

- 配置 Schema 拒绝未知字段和疑似凭据字段，不充当通用秘密存储。
- Runtime 与配置默认位于仓库之外，并使用仅属主可访问的权限；统一证据库 `$LIFEOS_HOME/evidence.sqlite` 以 `0600` 权限创建。
- 只读能力检查不会创建配置目录或 Runtime 目录。
- DChat 与日历在显式配置前保持禁用；日历只读，不创建、修改或回复任何日程。
- 数据只在显式运行 `lab lifeos push` 时离开本机，范围由 `lifeos_mirror.core` 的白名单唯一决定；`$LIFEOS_HOME/evidence.sqlite`（Sessions、Git、DChat、日历证据）、备份与配置不在其中。
