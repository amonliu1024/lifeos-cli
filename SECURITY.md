# 安全说明

LifeOS 采用本地优先设计，可能处理敏感的个人工作数据。请勿在公开 Issue 中附带真实 Runtime 数据、聊天导出、访问令牌、密码、私有项目清单或未经脱敏的日志。

## 支持版本

安全修复应用于最新发布的主版本，旧版本可能不再获得修复。

## 报告安全漏洞

请使用仓库的 GitHub Security Advisory 私下报告漏洞，不要创建公开 Issue。报告中应包含受影响版本、基于合成数据的复现步骤、影响和可行的缓解建议。

如果仓库暂未开放私密报告入口，请勿公开利用细节，可通过仓库维护者的 GitHub 个人资料联系维护者。

## 本地数据边界

- Runtime 数据默认位于 `~/.local/share/amon-lab/data/lifeos/`；四路本地辅助证据（Sessions、DChat、Git、日历）统一保存在 `$LIFEOS_HOME/evidence.sqlite`（属主 `0600` 权限），仅留本机，不随镜像推送。`lab lifeos backup` 另存的备份同样含会话与聊天正文，属主 `0600` 权限，默认放在 `~/Backups/amon-lab/lifeos/`；用 `--to` 放到别处时由你负责那个位置的安全。
- 私有配置默认位于 `~/.local/share/amon-lab/config/lifeos/config.json`。
- 仓库内的测试 fixture 必须是合成数据。
- LifeOS 配置 Schema 不接受凭据字段。
- DChat 与日历只读，经同一个显式配置的本机 wrapper 工作；日历不保留回复状态、组织者、描述与链接，原始归档不离开本机。
- 数据只在运行 `lab lifeos push` 时离开本机，且只包含 Work 数据、上班簿的日期、上下班时间与请假时段（全天、上午、下午，不含原因）、报告与只读工作台；工作台含各在用项目 `requests.md` 与 `CURRENT.md`「当前推进」的内容，可能涉及预算、供应商和人名，镜像必须放在登录之后。SSH 认证由系统 `ssh` 配置负责，不写入 LifeOS 配置。
