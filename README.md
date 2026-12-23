<p align="center">
  <img src="assets/brand/lifeos-logo.svg" alt="LifeOS" width="320">
</p>

<p align="center">
  <strong>做过的有记录，想明白的留下来。</strong><br>
  本地运行的个人工作系统：用子弹笔记的方式记录工作，由 Agent 写日报和周期复盘。
</p>

<p align="center">
  <a href="https://github.com/amonliu1024/lifeos-cli/actions/workflows/test.yml"><img src="https://github.com/amonliu1024/lifeos-cli/actions/workflows/test.yml/badge.svg" alt="测试状态"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-blue" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/license-Apache--2.0-green" alt="Apache-2.0">
</p>

# LifeOS CLI

LifeOS 是一套完全跑在自己电脑上的个人工作系统。按天记下要做的、随手想到的、还没想通的和已经想明白的；一天结束后由 Agent 写下当天的日报，隔一段时间再从日报里做周期复盘。它不需要账号，默认不离开本机，也不依赖任何第三方包——装好之后，你的工作记录就是本机上一组只属于你的文件；想在自己的服务器上留一份时，可以单向把记录、日报和只读工作台镜像过去。

## 它解决什么问题

一个人同时推进好几件事时，难的往往不是做，而是过几天说不清：做到哪了、卡在谁那儿、当时为什么这么定、踩过的坑到底学到了什么。计划在脑子里，进展在聊天里，结果散在提交和文档里，回头只能靠记忆重建。还有两种常见的误认：把「随口提过」当成「定了要做」，把「提交过代码」当成「这件事已经交付」。

LifeOS 把三样东西分开，并且不让它们互相推导。**工作记录**是你点过头的内容，只能通过 `lab lifeos work` 写入，每次写入都要求来源，状态变化要求原因，并留下一条不可改写的审计事件。**辅助证据**是本机的 Agent 会话、Git 提交、聊天记录和日历日程，只用来还原发生过什么，不会自己变成待办，也不会自己把事情标成做完。**报告**先把证据整理成日报，写下当天的主线、为什么这么定、到了哪一步，再从日报中形成周、月、季度、半年或年度总结。日报自动记下，不用你逐篇确认；要你定的事会列成一张短清单，你点过头的才写进工作记录。

所以证据被刻意做得比结论弱：本地提交只能证明提交存在，聊天消息只能证明有人说过这句话，两者都不能证明已经推送、部署或通过验证。LifeOS 宁可让你多确认一次，也不替你把推断记成事实。

## 它能帮你做什么

记法借自子弹笔记。每一笔只写一句话，前面一个符号：

- `•` **待办**：定了要做的事。进行中的事项始终在办。未开始的事项在截止前 14 天进入在办，未到窗口或没有截止的放在「以后」。做完打 `✓`，决定不做就划掉并写原因。等别人交付的事，负责人写对方。
- `–` **随记**：随手想到的点子、要记住的事。还没决定做，就不算待办；决定做了，再把它转成一条待办（`>`）。
- `?` **疑问**：要查、要问或要拍板的问题；想通了写下答案。
- `!` **洞见**：一句判断，加上让你想明白的那件事。只留你自己认过有用的；反复出现时写成规则，记下写进了哪里。

重要的事标星，截止已过或剩 7 天以内算紧急。`lab lifeos work brief --mode current` 按「重要 × 紧急」展示你负责的在办待办，再列出等别人的、还没想通的和随记。月初盘点会列出未开始且无截止、久未变化或需要复核星标的记录。

每一笔可以挂在项目上，也可以不挂。项目不用手工登记，配一个发现根，LifeOS 自己扫出各项目根的 `lifeos-project.json`；项目的阶段和里程碑由项目自己的文档管理，LifeOS 只借它的名字来归组。仓库自带一个通用 `lifeos` Skill，平时跟 Agent 说一句「记一下……」「这个做完了」「这条留下」即可；Agent 只记你点过头的内容，账本的授权也不会顺带变成改代码、发消息或部署的授权。

## 快速开始

需要 Python 3.9+。LifeOS 随 amon-lab-cli 安装为 `lab lifeos`，安装后初始化：

```bash
lab lifeos config init
lab lifeos work init --source "本人确认"
```

然后就可以记待办、写日报、看当前进展。日常操作大多通过 Agent 完成：把 [skills/lifeos/](skills/lifeos/) 装进你的 Agent 后，直接说「写今天的日报」或「把这条记成待办」即可。完整命令与参数以 `lab lifeos --help` 和各子命令 `--help` 为准。

## 命令地图

- `lab lifeos work`：个人工作记录，待办、随记、疑问、洞见以及项目引用的查询与写入
- `lab lifeos company-time set`：新增、补记或修改当天的上下班时间
- `lab lifeos reports`：日报与周期报的落点、权限、frontmatter、写入与状态
- `lab lifeos project`：为新项目创建 `lifeos-project.json`（`init`），登记项目的 Cooper 核心入口（`cooper`），只读汇总在用项目的需求与推进（`records`），校验清单，从配置的发现根动态发现项目
- `lab lifeos sessions`：只读采集本机支持的 Agent 会话来源
- `lab lifeos backup`：在本机另存一份证据库；来源会过期清理，旧会话只有这一份
- `lab lifeos git`：只读本地提交作为证据，全程不访问远端
- `lab lifeos dchat`：按需启用的 DChat 证据，通过显式配置的本机 wrapper 工作；`dchat groups` 查看、登记、补采和移除项目群聊
- `lab lifeos calendar`：按需启用的 D-Chat 日历证据，复用同一个 wrapper，只读当天排了哪些会
- `lab lifeos config`：Git 外私人配置的初始化与校验，以及项目发现根和镜像目标的设置
- `lab lifeos capabilities`：无副作用地查看本机哪些能力已就绪、已禁用或不可用
- `lab lifeos web`：在本机回环地址启动只读工作台
- `lab lifeos push`：把 Work 数据、上班簿、报告与只读工作台单向镜像到自己的 SSH 服务器

## 上班簿

以北京时间的上班日期为归属，每天一条。新增、补记和修改都用 `lab lifeos company-time set`。命令只更新本次填入的字段。跨天请给出下班的实际日期和时间。

```sh
lab lifeos company-time set 2026-11-20 --start 10:04
lab lifeos company-time set 2026-11-20 --end "2026-11-21 00:40"
```

请假用 `--leave full`（全天）、`--leave am`（上午）或 `--leave pm`（下午），只记录时段。半天假可与实际上下班时间共存。全天假与已有时间冲突时拒绝覆盖。用 `--leave none` 撤销请假，保留已记时间。用 `lab lifeos company-time show YYYY-MM-DD` 查看当天实际记录。写入请假后，旧版客户端无法读取含请假的上班簿。

工作台右上角的时钟图标打开只读月历。实际时间与请假优先。没有记录时，周末和节假日显示「休息」，过去的工作日含调休补班显示「未记录」，今天的工作日留空。内置国务院办公厅公布的 2025–2027 年放假和补班安排，其他年份按周一至周五工作、周末休息显示。日历推算不写入账本。运行 `lab lifeos push` 后，镜像工作台显示同步的记录。

## 只读 Web 工作台

`lab lifeos web` 在本机回环地址启动一个只读工作台，分推进、随记、洞见和日报四栏浏览。它不写入任何数据，也不能通过它改变状态。

「推进」把三类事放在一处，用分段按钮切换：

- **待办**：工作记录里的待办，分在办、以后和已结束。
- **需求**：在用项目 `docs/product/requests.md` 里还没完成的条目，按推进中、已接、待定切换，同一项目放在一起并按完成日期排列，显示需求平台单号和关联推进项的下一步。
- **项目**：在用项目 `CURRENT.md`「当前推进」下的条目。左边按项目列出全部，点一条就在右边读它的当前情况和下一步；窄屏点开详情抽屉。

需求和推进每次打开时从项目文件现读，不存进 Runtime。条目写法不符合约定时照常列出并注明原因，要在原文件里改。

## 服务器镜像

`lab lifeos config mirror --target lab:lifeos-mirror` 在私有配置里记下一个 SSH 目标，之后手动或由本机定时运行 `lab lifeos push`，就用 rsync 把两部分单向推过去：`data/` 是 Work 事实、审计事件、上班簿与报告原文，`site/` 是在本机渲染好的只读工作台，含各在用项目的需求与推进内容。目标机不需要安装 LifeOS，用静态文件服务托管 `site/` 即可浏览，挂在根目录或子路径（如 `/lifeos/`）下都行，项目名称已在本机解析；镜像内容是个人数据，静态服务前应加登录。推送后的文件只有 SSH 账户本人可读，静态服务需以该账户、root 或带只读能力 `CAP_DAC_READ_SEARCH` 的专用账户运行，其他普通用户读不到镜像内容。`lab lifeos push -n` 只列出将要变化的文件。派生视图、Sessions、Git、DChat 证据、备份与私有配置不在推送范围内。

## 工作模型

Work 的当前事实保存在 `$LIFEOS_HOME/work/entries.json`，只有按天记下的每一笔，每一笔都是扁平的一行：

- 四种都有：`id`、`kind`、`text`、`project`（挂在哪个项目的 `project_key`，可空）、`status`、`note`（进展：这一笔现在怎样，只留最新一句；了结时写结果、原因或答案）、`ref`（当前状态指向的另一笔）、`context`（背景；洞见必填，就是来由）、`created_at`、`updated_at`。
- 待办另有 `starred`、`owner`（空表示本人）和 `due`（结果的硬截止）。疑问另有 `starred`。
- 待办状态为未开始、进行中、完成、划掉。随记状态为记着、转成别的、划掉。疑问状态为没想通、想通了、转成别的、划掉。洞见状态为有效、退役。完成、划掉、想通和退役都要写一句进展。

`work/events.jsonl` 是追加式审计历史：每次写入记下时间、动作、涉及的一笔、来源（`--source`）、状态的前后值和当时的进展，正文、背景、进展、项目、负责人与星标改动的前后值（`field_changes`），以及截止时间改动的前后日期与原因码。记录只保留当前那一句进展，之前怎么变过来的都在历史里，`lab lifeos work show ID` 按时间列出，Web 工作台的详情里也能看到每一版进展。

精确字段、状态和写入参数以相应命令的 `--help`、代码及测试为准，写入安全机制见 [ARCHITECTURE.md](ARCHITECTURE.md#安全属性)。

## 项目关系

项目位置不逐个写进 Runtime；项目身份只在项目根的 `lifeos-project.json` 中保存一次，再用 `lab lifeos config project-root add` 维护发现根让 LifeOS 自己找到它们。发现不跟随符号链接，同一 `project_key` 存在于多个路径时全部隔离，等待人工裁决。项目搬家后只要键不变，下一次发现直接使用新位置。

清单里的 `status` 只有两个取值：`active` 在用，`archived` 已归档。归档的项目仍认得名字，挂在上面的记录和历史证据照常显示，只是不再采集它的群聊和提交；是否归档只看这个字段，与项目放在哪个目录无关。记录挂项目不需要先登记；项目后来找不到时记录照常保留，`lab lifeos work validate` 会提醒。

## 辅助证据

Sessions、Git、DChat 和 Calendar 四类证据全部只读来源，统一写入本机单一私有数据库 `$LIFEOS_HOME/evidence.sqlite`（WAL 模式、属主 `0600` 权限、正文载荷 `zlib` 压缩），既不改动来源，也不写入 Work，且不随 `lab lifeos push` 离开本机。Sessions 适配器只读来源文件；Git 仓库在发现项目时一并找到，不需要登记，名字就是目录名；`git scan` 只读本地历史，任一仓库配置过的 `user.email` 都算本人，只留下本人的提交，可用 `lab lifeos git list --from ... --to ...` 跨日检索；DChat 群聊只在当前有效 `lifeos-project.json` 的 `sources.dchat.groups` 中声明时读取正文。Calendar 只读日程并保存私有快照，出席规则只存本人说过的，支持任意时间窗口查询。各来源的采集窗口、列表与 JSON 输出以 `lab lifeos sessions/git/dchat/calendar --help` 为准。

同事的提交不归档。核对进度时用 `lab lifeos git activity --project KEY --from ... --to ...`，它先对项目下每个仓库执行 `git fetch`，再按人列出所有提交，并写明每个仓库的代码更新到何时；拉取失败会标出来并以退出码 1 结束，不会显示成没有提交。

要读某一天到底说了什么、做了什么，用 `lab lifeos sessions transcript --day YYYY-MM-DD`：当天每一轮都在，不抽样，按会话分组给出本人说的话、中断、最终答复开头、动作清单和时间。一页放不下时，按页尾的 `--offset` 接着读。超长粘贴保留开头和结尾，答复保留前 600 字，都注明原长，需要看某一轮的完整文本和工具摘要时用该轮的 Slice ID 执行 `lab lifeos sessions show <slice-id>`。按关键词检索历史会话轮次用 `lab lifeos sessions list --query <关键词>`。

`lab lifeos dchat scan` 最多同时读取三个会话；扫描进度输出到 stderr，包含完成数、失败与部分缺失数、总耗时和正在读取的会话耗时。`--json` 的 stdout 仍只返回最终扫描结果。

## 日报与周期报

日报正文由 Skill 的 Daily 分支生成，CLI 只拥有它的落点、权限、frontmatter、状态，以及改写和重做时的旧稿留存。带着会话扫描写入、正文合格就落定为「已记录」（`recorded`）；有来源没读到时用 `--draft` 存成草稿，周期报不读草稿。落定后仍可以再写一次正文，状态不变、记录更新时间、旧稿留快照。启用日历后，日报多一节「会议」，记你去了的会、每场服务哪个项目和总时长；日历只提供当天排了什么，有依据的直接记，拿不准的才问你，循环会议可以用 `lab lifeos calendar series set` 记下默认去或不去；单场会议用 `lab lifeos calendar attendance set` 记去没去，单场记录优先，两者都可以用 `--project` 记这场会计入哪个项目。周期报不重新扫描会话、提交或聊天，只读取目标周期内已落定的日报（`recorded`，以及早先由你确认过的 `confirmed`），写成后由你确认。`lab lifeos reports path` 与 `lab lifeos reports prepare` 是只读状态与上下文准备入口；`lab lifeos reports lint` 检查新旧日报正文卫生，写入时自动拦截泄漏的内部 ID、完整 SHA、本机路径、超过三条的主线和缺少精力说明的主线。重做留下的旧稿快照用 `lab lifeos reports prune` 查看，加 `--apply` 才删除，当前报告不在范围内。

## Agent Skill

[`skills/lifeos/`](skills/lifeos/) 是通用 LifeOS Skill 的唯一源码，Agent 通过它调用公共 CLI。安装、同步和恢复见 [DEPLOYMENT.md](DEPLOYMENT.md)。

## 架构与技术栈

纯 Python（3.9+），不依赖任何第三方包。命令层是唯一写入口，Work 事实与审计事件共用一条链路：互斥锁、校验、临时文件、原子替换、幂等检查和审计追加属于同一次写入，不允许只完成一半。

数据分三处且方向单向：项目身份与在用状态在各项目根的 `lifeos-project.json`，本机开关与来源路径在 `~/.local/share/amon-lab/config/lifeos/`，个人运行数据在 `~/.local/share/amon-lab/data/lifeos/`（分为 `work/`、`company-time.json`、`reports/`、`evidence.sqlite` 和隐藏运行态 `.state/`）。Sessions、Git、DChat 和 Calendar 四类证据只读来源、只写私有快照，不回写 Work。模块划分与安全属性见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 配置与数据边界

私有配置位于 Git 外 `~/.local/share/amon-lab/config/lifeos/config.json`（可用 `LIFEOS_CONFIG` 指向其他位置），个人工作事实与派生证据位于 `$LIFEOS_HOME`（默认 `~/.local/share/amon-lab/data/lifeos/`），两者均以 0700/0600 权限创建，不进入任何 Git 工作树。模块和来源适配器来自经过代码审查的静态注册表，配置只能启停内置能力，不接受凭据字段；当前能力及其就绪条件由 `lab lifeos capabilities` 直接返回。启用 DChat 用 `lab lifeos dchat configure` 写入 Git 外私有配置，不需要手工编辑 JSON。

## 开发

参与开发从 [ARCHITECTURE.md](ARCHITECTURE.md) 进入模块注册、数据 Owner 与证据流；验证入口是 `scripts/test.sh`，测试只使用合成 fixture 和临时 `LIFEOS_HOME`/`LIFEOS_CONFIG`，不得读取维护者的真实 Runtime。发布、版本与 Skill 同步见 [DEPLOYMENT.md](DEPLOYMENT.md)。

## 仓库结构

- [lifeos.py](lifeos.py)：CLI 入口
- [lifeos_work/](lifeos_work/)、[lifeos_reports/](lifeos_reports/)、[lifeos_evidence/](lifeos_evidence/)、[lifeos_sessions/](lifeos_sessions/)、[lifeos_git/](lifeos_git/)、[lifeos_dchat/](lifeos_dchat/)、[lifeos_calendar/](lifeos_calendar/)：Work 事实、日报周期报、统一证据数据库底盘与各证据源模块
- [lifeos_config/](lifeos_config/)、[lifeos_projects/](lifeos_projects/)、[lifeos_web/](lifeos_web/)、[lifeos_mirror/](lifeos_mirror/)：配置、项目发现、只读 Web 工作台与服务器镜像
- [skills/lifeos/](skills/lifeos/)：唯一通用 Agent Skill 源码
- [tests/](tests/)：合成 fixture 与回归测试
- [ARCHITECTURE.md](ARCHITECTURE.md)、[DEPLOYMENT.md](DEPLOYMENT.md)、[CHANGELOG.md](CHANGELOG.md)：模块与数据边界、发布合同、版本记录
- [SECURITY.md](SECURITY.md)：本地数据边界与漏洞报告

## 许可证

采用 Apache License 2.0，详见 [LICENSE](LICENSE)。
