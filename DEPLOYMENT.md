# 发布与部署

LifeOS 以一个 Python distribution 和同版本的 `skills/lifeos/` 交付。唯一版本源是 `lifeos.py` 的 `VERSION`；Git、Tag、制品、amon-lab-cli 安装包、Skill Runtime 和真实个人 Runtime 是独立状态。

## 候选

1. 从同一已提交版本运行 README [开发](README.md#开发) 的验证入口、`python3 -m build` 和 `python3 lifeos.py --version`。
2. 测试只使用合成 fixture 与临时 Runtime；核对制品不含个人 Runtime、私有配置、来源标识或用户偏好。
3. 由 amon-lab-cli 打包候选提交并在临时 HOME 安装，核对版本、帮助和最小无副作用入口。

## 发布与同步

旧 Work 账本需执行一次新版 CLI 的 `work migrate-task-status --source <来源>`，再执行 `work validate`。迁移先在 Runtime 的 `.state/backups/` 保留带校验值的原文件，再更新账本。原排期月份可通过 `work show ID` 回查。已有数据迁移后如需切回旧 CLI，应先在副本上验证恢复，避免覆盖迁移后的新增记录。

正式 `vX.Y.Z` Tag 只指向完成候选核验的 Commit；Push 和 Tag 分别授权。新增制品渠道前先确认消费者、上传入口和回滚方式，本 Repo 不假定 PyPI 或自动发布。

分别运行 `scripts/sync-to-smartwork.sh` 和 `scripts/sync-to-ccswitch.sh`，将仓库中的完整 LifeOS Skill 同步到 SmartWork 和 cc-switch，并删除目标中的漂移文件。本机 CLI 只随 amon-lab-cli 安装包分发，命令为 `lab lifeos`：在 amon-lab-cli 的 `components.json` 更新本仓提交号，重新构建并安装。源码验证、CLI 安装和 Skill 同步不能互相证明。

## 恢复

- CLI 恢复上一已验证 Tag 对应的完整 distribution，不替换单个模块。
- Skill 恢复上一完整 `skills/lifeos/` 目录，再核对宿主发现。
- 真实个人 Runtime 不随代码或 Skill 自动降级；Schema、配置或数据恢复需要独立备份、兼容判断和授权。
- 换机器时，个人 Runtime 从镜像恢复：新机器能 SSH 到镜像目标后，安装 amon-lab-cli，克隆本仓库并运行两个 Skill 同步脚本；`lab lifeos config init` 新建私人配置，再用 `lab lifeos config mirror` 与 `lab lifeos config project-root add` 配回镜像目标和项目发现根；`rsync -a <镜像目标>/data/ ~/.local/share/amon-lab/data/lifeos/` 拉回 `work/`、`company-time.json` 和 `reports/`，最后 `lab lifeos work validate` 校验。私人配置不在镜像里：项目排除名单和 DChat、日历开关要在 `~/.local/share/amon-lab/config/lifeos/config.json` 里按新环境重新填写，否则项目列表会多出原本排除的项目；`evidence.sqlite` 与 `.state/` 也不随之恢复。
- 证据库损坏或误删时，从 `lab lifeos backup` 的备份恢复：先把现有的 `evidence.sqlite` 及其 `-wal`、`-shm` 文件移到别处，再把选定的备份复制为 `~/.local/share/amon-lab/data/lifeos/evidence.sqlite`（权限 `0600`），运行 `lab lifeos sessions validate` 与 `lab lifeos dchat validate`，最后重扫备份日期之后的窗口。备份在同一块硬盘上，防不了硬盘损坏。
