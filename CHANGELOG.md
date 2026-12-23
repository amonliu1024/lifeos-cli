# 版本记录

本文档只记录明确版本给 LifeOS CLI 使用者带来的最终结果。尚未进入正式版本的用户可见变化合并写入 `Unreleased`；内部实现、验证过程和项目治理不进入版本说明。

## Unreleased

### 不兼容变更

- `lifeos-project.json` 新增必填字段 `status`，取值 `active`（在用）或 `archived`（已归档），缺少时清单校验不通过。归档项目仍认得名字，不再采集群聊和提交；是否归档不再看目录位置。
- Git 仓库改为自动发现，移除 `git repos add/update/delete`，私有配置不再接受 `modules.git`，升级前需删掉这一段。仓库名固定为目录名。`git scan` 只收本人的提交（作者邮箱是任一仓库配置过的 `user.email`）；`reports prepare` 的 Git 状态去掉 `repos_enabled`，`repos_total` 是会采集的仓库数。
- 移除项目跟踪表 `work/projects.json` 及 `work projects`、`work project-track`、`work project-update`。待办等记录直接挂扫描到的项目；项目后来找不到时记录照常可读可改，`work validate` 只提醒。`work show` 不再接受项目键。
- `$LIFEOS_HOME` 目录按域重整：Work 事实文件（`entries.json`、`events.jsonl`）收进 `work/` 子目录，各域锁文件与事务备份统一收进隐藏目录 `.state/locks/` 与 `.state/backups/`；同步更新 `lab lifeos push` 镜像路径为 `data/work/`。
- 移除无消费方的 4 个磁盘派生 Markdown 视图（`now.md`、`projects.md`、`insights.md`、`glossary.md`）及 `lab lifeos work refresh` 命令；终端浏览继续使用 `work brief`、`work now`、`work entries` 与 Web 工作台。
- 移除 `glossary.json` 实体名词表及 `work glossary`、`work term-add`、`work term-update` 命令，`work init` 同步移除 `--self-name` / `--self-alias` 参数；历史 `events.jsonl` 中的旧事件保持原样可读。
- 四路本地辅助证据（Sessions、DChat、Git、Calendar）统一收敛到单一私有 SQLite 数据库 `$LIFEOS_HOME/evidence.sqlite`（WAL 模式、`zlib` 压缩正文、属主 `0600` 权限），不再按条写入散落 JSON 文件或独立域数据库；移除孤立的 `dchat/config.json`。
- 移除 `sessions index`、`sessions pack`、`sessions prune` 及 `sessions show --evidence-ref`（含 Activity 聚合与 `source_meta.evidence_records`）；按天阅读统一使用 `sessions transcript --day`，关键词检索用 `sessions list --query`，单轮深读用 `sessions show <slice-id>`。
- 待办改用「未开始、进行中、完成、划掉」。进行中始终在办，未开始的事项在截止前 14 天进入在办。用 `entry-update --status` 修改这两个状态，旧的按月排期入口移除。已有账本通过 `work migrate-task-status` 备份并迁移，旧月份留在历史中。
- 移除写入命令的 `--actor-kind` 与 `--actor-name`，`LIFEOS_ACTOR` 环境变量也不再读取：新写入的审计事件不再记录操作者，记录出处看 `--source`。已有事件里的操作者字段保持原样。
- 移除 `lifeos work migrate-v2`：v1 Runtime 不再能用当前版本迁移，普通命令遇到 v1 Runtime 也不再提示迁移，只报告 Runtime 尚未初始化。
- 移除 `lifeos reports migrate-activity-ids`：含旧长 Activity ID 的日报不再能用当前版本转换成短 ID。
- 推送到服务器改为 `lifeos push`，预览改为 `lifeos push -n`；设置镜像目标改为 `lifeos config mirror --target host:path`。`lifeos mirror` 整组命令移除，已配置的镜像目标照常生效，不用重新设置。
- 日报 frontmatter 精简为只允许 `day`、`status`、`generated_at`、`recorded_at`（落定后）、`confirmed_at`（历史确认）与 `updated_at`（落定后改写时），不再记录也不再接受 `window`、各类证据计数、scan ID 与 ID 列表（含 Git commit SHA、Activity ID、Work event ID 与日程 ID）。`reports write` 相应移除这些计数与 ID 参数，只保留 `--sessions-scan-id` 作为落定门禁校验与 `--draft`；Web 工作台日报页同步去掉 activities / work events 计数。
- 日报写完即落定，移除日报的 `lifeos reports confirm`；周期报的 `reports periodic confirm` 不变。带 `--sessions-scan-id` 写入且正文合格时状态为「已记录」（`recorded`），以前确认过的日报保持 `confirmed`，两者都会被周期报读取。
- 日报正文的二级标题除「还做了」「会议」「新线索」「待回答」「想明白的」外都算主线，最多三条，标题下第一行写「精力：…」；不符合时 `reports write` 拒绝写入。以前确认过的日报不受影响。

### 新增

- 工作台「待办」改为「推进」，在一处切换查看待办、需求和项目推进，按钮上写明各有多少。需求取自各在用项目的 `docs/product/requests.md`，按推进中、已接、待定切换，同一项目放在一起，可直接打开需求平台单号；项目推进取自 `CURRENT.md`，左边选、右边直接读。写法不符合约定的条目照常列出并注明原因。待办合并成一张按截止日期排列的清单，已结束只按月份分组。`lab lifeos push` 会把这些内容一起放进只读工作台。
- 工作台顶栏和筛选行固定，只有内容区滚动；自动刷新时内容没变就不重画，有变化也保留滚动位置和正在读的条目。
- `lab lifeos project records [--project KEY] [--json]` 只读汇总在用项目的未完成需求（含按 `Asia/Shanghai` 当日计算的 `days_until_due`）与 `CURRENT.md` 推进项；`lab lifeos reports prepare` 同步返回同一份 `project_records`，供日报短清单识别临期和过期节点。
- `lab lifeos project init [目录] --name 名称` 为新项目创建 `lifeos-project.json`，不用再手写 JSON。标识默认取目录名，可用 `--key`、`--alias`、`--scope` 指定；已有清单不覆盖，标识或名称与现有项目（含已归档）重复时拒绝；目录不在发现范围内时提示加入发现根。
- `lab lifeos project cooper list|add|delete` 查看、登记和移除项目的 Cooper 核心入口，不用再手改 `lifeos-project.json`。`list` 可按 `--project` 或 `--query`（名称、资源 ID 或链接）筛选；`add` 检查链接格式和重复，不访问 Cooper；`delete` 只移除登记。
- `lab lifeos git activity --project KEY --from ... --to ...` 核对项目进度：先拉取项目下每个仓库的最新代码，再按人列出所有提交，并写明每个仓库的代码更新到何时。拉取失败会标明并以退出码 1 结束；`--no-fetch` 只看本机已有代码。结果不归档。
- `lab lifeos dchat groups list|add|backfill|delete` 查看、登记、补采和移除项目群聊，不用再手改 `lifeos-project.json`。`list` 列出每个群和所属项目，可按 `--project` 或 `--query` 筛选；`add` 从 DChat 读取群名并确认是群聊，再补采最近 30 天的消息；`backfill` 给已登记的群单独补采，也用于补采中断后重跑；`delete` 只移除指定项目的登记，已采集的消息保留。
- `lab lifeos backup` 在本机另存一份证据库（会话、聊天、提交与日程），默认放在 `~/Backups/amon-lab/lifeos/`。每份都先通过完整性检查，保留最近两份和记录最全的一份；`--if-older DAYS` 让它在最近一份满几天后才备，`--to` 可换到外接硬盘等其他目录。
- 新增 `lab lifeos git list --from <ISO> --to <ISO> [--project <key>] [--repo-key <key>]`，直接按任意时间窗口、项目或仓库检索已采集的去重本地提交。
- 上班簿可用 `lifeos company-time set` 记录上下班时间与全天、半天假，用 `show` 按天查看。工作台区分休息、请假与未记录，半天假以「假」角标标在上班时间旁，随 `lifeos push` 镜像。
- `lifeos sessions transcript --day YYYY-MM-DD [--offset N] [--max-chars CHARS] [--json]` 输出某个自然日的完整对话稿：每一轮都在，按会话分组列出本人说的话、中断、最终答复开头、动作清单和时间，超出一页时给出下一页的 `--offset`。
- `lifeos calendar attendance set|list` 记单场会议去没去，优先于循环会议名单；`attendance set` 与 `series set` 都可用 `--project` 指定会议计入的项目。日历索引每场会多一个 `attendance` 字段，`summary` 的 attend/skip/unlisted 按生效出席统计。
- `lifeos reports prepare --day YYYY-MM-DD [--json]` 只读汇总目标自然日的日报状态、上一篇日报、近 14 天缺的日子和草稿、项目清单摘要、四路证据 scan 就绪状态与当日 Work 动态。
- `lifeos reports lint [--day YYYY-MM-DD] [--strict] [--json]` 只读检查日报正文卫生；`reports write` 同步拦截正文中泄漏的内部 ID、40 位 commit SHA 与本机路径，`reports validate` 保持兼容历史日报。
- 已记录的日报可以再次写入正文：保持 `recorded` 状态、更新 `updated_at`，旧稿留一份快照。`reports write --draft` 把来源没读齐的日报存成草稿；当天还没结束时做的会话扫描不能用来落定。
- Sessions 新增 AntiGravity CLI 只读来源（`antigravity`），从本机 `~/.gemini/antigravity-cli` 采集请求、最终答复与有界执行证据；新安装默认启用，既有私有配置保持显式来源选择不变。
- `lifeos work task-add --note "…"` 记下待办时一起写一句进展，这句进展也排进进展历史，不必记下后再补一次 `entry-update`。
- `lifeos work entry-backfill ID --as-of YYYY-MM-DD --note "…"` 补记一版更早的进展：只追加一条带成立日期的审计事件，这一笔当前的进展、背景和更新时间都不变；Web 详情按成立日期把补记排进进展历史。

### 变更

- `sessions list --query` 改用轻量无内容表 FTS5 索引（支持中文任意连续词组检索，不额外保存全文副本）；`calendar index` 与 `dchat index`/`pack` 支持直接按任意时间窗口查询 `evidence.sqlite`。
- 会话里还没做出结果就被中断的一轮，现在保留你的提问原文并标为「被中断」；以前只留一条没有正文的记录。只有程序代发、你没说过话的空中断才不留正文。
- 同一个 `--idempotency-key` 再次用于内容不同的写入时报错，不再显示「未重复写入」后静默跳过；内容相同的重试照旧不重复写。之前写下、没有请求指纹的事件保持原来的处理。
- 简报里有进展的待办，下面多一行「进展：…」；当前简报、提醒和晚间收口都一样，每天看的那一行就能看出下一步在谁手上。
- 背景（`--context`）只放读正文还缺的那一句和一个详情入口，完成标准写进正文；`--help` 和 Skill 的说法一起改了。
- 每一笔的「批注」改称「进展」：还在账上时写这一笔现在怎样，了结时照旧写完成了什么、为什么划掉或答案；字段名 `note` 与参数 `--note` 不变。
- 修改一笔的正文、背景、进展、项目、负责人或星标时，审计事件同时记下改前和改后的值；`lifeos work show` 在每条历史下列出改后的值，覆盖掉的旧进展、旧背景不再丢失。之前的修改只记了字段名，旧内容无法补回。
- Web 工作台的详情里，进展的各版排成一条带日期和圆点的时间线，最新一版在最上面；超过四版时只露最近三版，其余可展开。`insights.md` 的「批注」改为「写进了哪里」。
- Web 工作台改用霞鹜文楷（LXGW WenKai）一套字体，中文、英文与数字都用它；发行包内置常用汉字的网页字体子集，生僻字由系统字体补上，不再包含 Geist 字体文件。
- 没有项目的一笔统一归到「无项目」（原「不归项目」），Web 工作台按项目分组时这一组总是排在最后；`insights.md` 同样改用这个名字。
- `lifeos work entry-update` 可以改已了结一笔的背景和批注，了结时间保持不变，历史复盘里的完成日期不受影响；正文、项目、星标、负责人仍不能改。
- `lifeos push` 推送的只读站点改用相对路径引用页面资源和数据，可以挂在静态服务的子路径下（如 `/lifeos/`），不必独占一个端口或域名。

### 修复

- DChat 会话目录没刷新时，`dchat scan` 不再把一条消息都没读的一天记成「完整」：全部会话都被跳过时先重读目录两次，仍是如此就记为失败并提示重扫，日报也不会把这一天当成聊天已读齐。
- 会话里「谁说的」判得更准：Codex 带附件、截图或引用会话发出的消息，本人的话不再随附件说明一起被当成注入内容丢掉；在 T3 Code 切换模型、开侧聊，或在 SmartWork 里发的消息，不再带着前面的上下文交接。其他 Agent、定时任务和 T3 自动发出的提示（委派完成通知、重启续跑等）不再算作本人说的话。已入库的会话重新扫描对应日期后生效。
- 会话扫描遇到输出里带非字符串 `type` 的 JSON（例如一段中英葡对照的字段表）时不再整路失败：以前该来源会被判 failed、当天的会话证据凭空少一块，现在跳过该片段、照常产出该来源的切片。
- 实体名词改名时，负责人写着旧名字的已了结待办照样改成新名字，但不再改动它的了结时间，历史复盘里的完成日期不受影响。
- Web 工作台里划掉的一笔正文换行时，每一行都画上删除线，悬停时的波浪线也逐行出现；在办列表里等别人的待办同时显示截止，逾期照样标红；已结束的分组在出现新的最近一组时（如跨月）自动只展开它。

## v2.0.1

> 发布日期：2026-09-26

### 变更

- Web 工作台改为待办、随记、洞见、日报四栏，默认打开待办。待办分在办、以后、已结束：在办按项目归组，等别人的待办放进同一个项目的末尾；已结束同时列出完成和划掉的，可按时间或按项目分组并逐组收起。随记页合并随记和疑问，洞见页与它同样以列表呈现并写出来由。完成改用 `✓` 记号，划掉保留原记号并写出原因；重要显示为文字后的红色小星，截止时间只在有时显示，7 天内到期标橙、逾期标红。
- 详情抽屉的头部改为三行：记号、类型和编号一行，不是默认状态时一并写出状态；正文一行；项目与截止一行，都没有时不显示。所有记号统一用墨色，洞见的 `!` 不再是蓝色。

## v2.0.0

> 发布日期：2026-09-26

### 不兼容变更

- Work 改用子弹笔记的记法：每天记下的每一笔分为 `•` 待办、`–` 随记、`?` 疑问、`!` 洞见四种，统一保存在 `entries.json`，每一笔都是扁平的一行，只保留当前状态的一句批注（`note`）和一个指向（`ref`）；来源与状态变化只记在审计事件里。事项、里程碑、闪念和成果胶囊不再存在，项目引用成为唯一分组。
- 项目跟踪改按 `project_key` 保存，不再有 `PRJ-…` 编号；`project-update` 与 `--project` 都直接用 key。名词表不再保存关联对象。`projects.json`、`entries.json`、`glossary.json` 不再带 `schema_version`。
- 已有 Runtime 需先运行 `lifeos work migrate-v2 --plan` 查看要你逐条决定的事项（未关闭事项的下一门槛、当前里程碑、暂停的待办），填好决定文件后 `--apply`；执行前完整备份，待办保留原 ID，原来的完成摘要、价值与复盘并入批注，等人的待办转为待做并把等什么写进背景，收件箱里的闪念转为随记，历史审计事件不改写。
- 移除命令 `work-items`、`work-item-add`、`work-item-update`、`work-item-milestones`、`work-item-milestone-add`、`work-item-milestone-update`、`tasks`、`task-update`、`task-close`、`task-reflect`、`task-start`、`ideas`、`idea-add`、`idea-update`、`achievements`、`achievement-add`、`achievement-update`、`achievement-archive`、`achievement-supersede` 与 `migrate-project-catalog`；「已推进 N 天」不再显示。
- 待办默认由本人负责，别人负责时用 `--owner` 写名字；`task-add` 用 `--text` 代替 `--outcome`，为什么做、完成标准和下一步合并为一段背景。

### 新增

- 新增 `note-add`、`question-add`、`insight-add` 记随记、疑问和洞见；`task-add`、`question-add`、`insight-add` 可用 `--from` 把一条随记或疑问转成新的一笔；`insight-add --answers` 同时把一条疑问标为想通了。
- 新增 `entry-update`、`task-done`、`task-schedule`（排到以后某个月）、`question-answer`、`entry-drop`（划掉，洞见被取代时可用 `--by` 指向新洞见）与 `entry-keep`；`entries` 可按类型、状态、项目、日期、星标和文字筛选；`show` 同时列出这一笔的审计历史。
- 待办与疑问可以标星表示重要。`brief --mode current` 按「重要且紧急 / 重要不紧急 / 紧急 / 其余」四组平铺你的待办并标出项目，紧急指已逾期或 7 天内到期，另列等别人的待办，排到以后的待办在所属月份到来前不出现；新增 `brief --mode monthly` 月初盘点，列出排到本月的、超过 30 天没有变化的和本月没动过的星标，逐笔给个去向。
- `review` 周期复盘列出本期新留下的洞见；派生视图新增 `insights.md`。
- 新增 `lifeos calendar`：启用后按日报的自然日窗口只读 D-Chat 日历，把当天排的会存成快照，每条只留标题、起止时间、类型和参会人姓名；`series set` 可为循环会议记下默认去或不去。日报多一节「会议」，写你确认参加的会、每场服务哪个项目和总时长；Agent 生成日报后必须先列出准备记入和剔除的会由你确认，日历本身不判断你去没去。frontmatter 新增 `calendar_scan_id`、`calendar_events`、`calendar_event_ids`，未启用日历的日报不变。
- 新增 `lifeos reports prune`：列出并删除重做日报或周期报时留下的旧稿快照，默认只预演，加 `--apply` 才删除，`--day` 可只处理某一天；当前日报与周期报不在范围内。

### 变更

- Web 工作台改为今日、待办、疑问、洞见、日报五栏：待办按项目归组、组内按重要紧急排序，可切换当前、等别人、排到以后和已完成；今日按天列出记下的每一笔；详情抽屉按每一笔的实际内容分区。
- 镜像推送的 Work 数据改为 `projects.json`、`entries.json`、`glossary.json` 与 `events.jsonl`。
- 首页口号改为「做过的有记录，想明白的留下来。」。

## v1.3.0

> 发布日期：2026-09-23

### 新增

- 新增 `lifeos mirror`：配置一个 SSH 目标后，用 `lifeos mirror push` 手动把待办等 Work 事实、日报和本机渲染好的只读工作台单向镜像到自己的服务器，服务器无需安装 LifeOS，用以 SSH 账户运行的静态文件服务把 `site/` 作为站点根目录托管即可浏览，推送的文件只有该账户可读；`--dry-run` 可先预览；会话、提交、DChat 证据与私有配置不会被推送。

### 变更

- 直接运行 `lifeos` 的首页改用实线绘制的三层弧线标识，名称、版本与品牌文案排在标识右侧；常用命令补充 Web 工作台与镜像推送入口，`work show` 说明改为可查任意记录，配置与排查命令移入「开始使用」，并修正中文命令行的对齐。
- 周期报确认改为只翻转本人已审阅草稿的状态，不再重新校验来源日报是否变化；`reports periodic list` 与 `path` 只显示报告及其状态，不再列出来源覆盖。
- 当前简报中的闪念只列名称，状态标签与上下文留在闪念视图；待办责任方为个人时显示 👤，团队或组织仍显示 👥。
- Web 工作台页头合为一行：左侧分段筛选，右侧显示当前页计数，顶栏不再显示本机时间与在线状态；浏览器标签页显示 LifeOS 标题与图标。
- Web 工作台的工作、独立待办、闪念与成果卡片统一为灰色托盘加白色内页的两层结构，不再使用边框和蓝色渐变：标题一行、摘要最多两行，截止或完成时间、更新时间与成果封存日期放在托盘上，不再重复显示状态标签，ID 与复用方式移至详情；Hover 时托盘加深并在标题下显示手绘波浪线。
- 事项内待办每条一行、以细线分隔，截止时间在右侧对齐成列；所有待办标题加重，事项的下一门槛由小旗图标引出。
- Web 工作台统一视觉基础：暖中性色分层，日历面板与详情抽屉为白色，关闭的抽屉不再在页面右缘留下阴影；字阶与间距各页一致，最小字号为 12px；时间点统一显示为 `YYYY-MM-DD HH:MM`；只使用 Geist 一套字体、中文由系统字体回退、数字等宽对齐，发行包不再包含 Geist Mono 字体文件。

### 修复

- `lifeos work validate` 不再对跟踪状态为 archived、且已不在发现根中的项目报告「当前不可用」；此前这类警告还会让校验跳过派生视图一致性检查，现在视图检查照常执行。

## v1.2.0

> 发布日期：2026-09-03

### 新增

- 支持从指定 ISO 周、自然月、季度、半年或自然年内的已确认日报生成周期报草稿，并在来源状态未变化时由本人确认；长周期来源可分页读取，周期报暂不进入 Web 工作台。

## v1.1.1

> 发布日期：2026-09-02

### 新增

- Sessions 新增 Pi Coding Agent 只读来源，可从本机树形 JSONL 会话采集请求、最终答复与有界执行证据；新安装默认启用，既有私有配置保持显式来源选择不变。

### 变更

- Sessions Activity 改用更短的 120-bit Base32 ID；旧长 ID 不再兼容，已有日报可通过 `lifeos reports migrate-activity-ids` 在不重新采集内容的情况下预演并一次性迁移。

## v1.1.0

> 发布日期：2026-08-30

### 新增

- 提供 `lifeos web serve` 本地只读工作台，在回环地址集中浏览当前工作、日报、闪念与成果，并可显式使用系统默认应用打开日报原文；页面复用现有 Runtime 事实，不提供编辑、Agent 或状态流转。

## v1.0.2

> 发布日期：2026-08-30

### 新增

- 直接运行 `lifeos` 现在会展示线条标识、版本、品牌文案和常用命令入口，不再返回缺少子命令的参数错误。

## v1.0.1

> 发布日期：2026-08-30

### 修复

- Codex 会话采集不再把上下文压缩记录误判为未知格式，并通过适配器代际更新强制重读已有来源。
- `lifeos git validate` 现在同时核验每个启用仓库的实时根目录，能在日报采集前发现已移动或失效的注册路径。
- DChat 消息采集兼容整数 `created_ts` 时间字段；仍无法解析时间时返回有界的字段形状诊断，不记录消息正文或原始时间值。

### 变更

- `lifeos reports path --json` 现在只读返回目标日在 Asia/Shanghai 的完整自然日窗口；已确认日报可以据此重新采集证据，无需覆盖日报或自行计算日期。
- 项目关系改为从私人配置的发现根动态读取 `lifeos-project.json`：新项目无需先写 Work 即可被 Sessions、DChat 与 Git 识别，项目搬迁不再需要修复 Runtime 路径；Work 只按 `project_key` 保存个人跟踪覆盖层，并提供旧路径注册的一次性原子迁移。
- DChat 群聊正文的采集范围与项目关联统一由当前 `lifeos-project.json` 中的群 VID 派生，只维护一份项目来源关系。

## v1.0.0

> 发布日期：2026-08-29

### 新增

- 提供本地优先的 Work 账本，支持项目引用、事项、里程碑、待办、闪念、术语、成果胶囊、审计事件和原生简报；写入使用仅属主可访问的权限、完整事务与失败恢复。
- 提供 `lifeos work init`，使用本人确认的身份创建全新的 Schema 1 Runtime；已有 Work 数据时拒绝覆盖。
- 提供 Git 外私有配置、按需启用的内置模块和无副作用的 `lifeos capabilities` 能力检查。
- 提供 Schema 1 项目清单以及 DChat、Cooper 来源适配器；Cooper 链接只接受内部域名，项目身份和核心来源入口只在项目根维护一次。
- 提供 Sessions、Git 和 DChat 的只读证据采集，以及由 CLI 管理结构和确认状态的私有日报。
- 提供通用 LifeOS Agent Skill、Python 安装包、自动化测试、安全说明和 Apache-2.0 许可证。
