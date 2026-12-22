# Redmine 日常同步规范（content-hub）

## 1. 范围与触发

公共实现为 `.trellis/scripts/redmine_sync.py`。不要为每次任务临时拼接 `urllib` 片段或复制多份脚本。

本脚本不修改任何 Git 提交、工作流状态或远端部署。明确纳入跟踪的新需求先查重建单并标记草案；确认需求和后续确认变更维护同一问题，实际实施仍须授权。普通问答、只读检查和纯治理规则维护不写远端。真实写入只用于用户授权的当前需求，不为测试权限创建无业务意义的问题；各次执行状态以本地任务台账为准。

日常开发更新优先使用 `note` 跟帖：实现结果、接口修订引用、验证、阻塞和交付结果均进 journals，问题描述保持需求与验收清晰。日期/进度属性使用 `update-tracking` 独立维护并说明依据，普通 `note` 不顺便覆盖属性。`update-issue` 只用于已确认需求/验收变化或描述纠错，不用于追加开发阶段流水；变更正文时仍同时留跟帖说明。

本实例统一使用 Markdown，标题写为 `### 标题`，不要使用 `h3. 标题` 等 Textile 格式。统一入口会拒绝代码块外的 Textile 标题，不能把 API 写入成功当作排版成功。

业务跟帖保持面向实施和验收：只写实际变更、验证、接口依据、阻塞和待办；不要加入“本次只跟帖、不修改问题描述”等同步方式说明。执行方式、脱敏和字段回读结果只保存在本地台账。

## 2. 项目与负责人映射

- **Redmine 基础地址**：`https://redmine.20180801.xyz`（REST 路径直接 `.json`，无 `/api` 或 `/api/v1` 前缀）
- **目标项目**：`publish_content`（项目 ID：`8`，名称「内容中心」，私有项目）
- **启用跟踪（Tracker）**：`错误(1)`、`功能(2)`、`支持(3)`
- **默认负责人**：`王浩`（用户 ID：`5`；优先使用用户明确指定的负责人，否则按配置或当前已核实的唯一成员 `5` 指派；ID 缺失或不可指派时报告，不猜测）
- **代码仓库**：`OwerA2Z/content-hub`（`https://github.com/OwerA2Z/content-hub`）

执行前须通过 `check` 核对实际项目、tracker、状态与负责人资格，并核对本地仓库 `remote`、分支与工作区。

## 3. 命令签名

从本仓库根目录运行：

```bash
python3 .trellis/scripts/redmine_sync.py check
python3 .trellis/scripts/redmine_sync.py find --project-id 8 --task-key <task_key>
python3 .trellis/scripts/redmine_sync.py ensure-issue --project-id 8 --task-key <task_key> --payload-file /path/issue.json
python3 .trellis/scripts/redmine_sync.py ensure-issue --project-id 8 --task-key <task_key> --payload-file /path/issue.json --apply
python3 .trellis/scripts/redmine_sync.py note --project-id 8 --task-key <task_key> --issue-id <issue_id> --event-key <event_key> --text-file /path/note.md
python3 .trellis/scripts/redmine_sync.py inspect-issue --project-id 8 --task-key <task_key> --issue-id <issue_id> --journal-formats --visible-event-keys
python3 .trellis/scripts/redmine_sync.py wiki --project-id 8 --title '<页名>' --base-version <ver> --comments '<变更说明>' --text-file /path/merged.md
```

- `check`、`find`、`inspect-issue` 为只读；其余命令默认只读预览，只有显式 `--apply` 才执行写入；如需传入全局 `--repo`，必须放在子命令之前。
- Wiki 不存在时必须明确 `--base-version 0` 才创建根页，现有页必须提供合并正文所依据的真实版本。
- `issue.json` 包含 `subject`、`description`、`tracker_id`、`assigned_to_id` 及 `start_date`、`due_date`、`done_ratio` 七个顶层字段，可选 `parent_issue_id`（非嵌套 `issue` 对象）。`assigned_to_id` 必须明确提供，`null` 表示暂不指派。
- 二次修改先读取远端完整问题正文并合并（`--description-out` 只读导出现行描述到新建的 600 文件，拒绝覆盖已有文件、不在终端打印正文），再检查时间戳、预览并提交：

```bash
python3 .trellis/scripts/redmine_sync.py inspect-issue --project-id 8 --task-key <task_key> --issue-id <issue_id> --description-out /path/desc.md
python3 .trellis/scripts/redmine_sync.py update-issue --project-id 8 --task-key <task_key> --issue-id <issue_id> --event-key requirement-change-001 --expected-updated-on '<真实updated_on>' --description-file /path/merged-requirement.md --change-file /path/change.md
```

预览确认后加 `--apply`。每次独立确认变更使用新的 `event-key`，同次失败恢复保持原标识和载荷；仅补过程记录使用 `note`。关闭问题的独立新需求另建并关联，不借变更操作重开。

## 4. 请求、身份与状态契约

- HTTPS 保持证书验证，拒绝 URL 内凭据及带密钥重定向；所有请求统一设置 `Accept: application/json` 和已验证的 `User-Agent: Mozilla/5.0 (compatible; Zhenliao-RedmineSync/1.0)`（防止 Cloudflare 1010 拦截）。正文 JSON 标准序列化，204 不解析空 JSON。Redmine 会把正文/备注转为 CRLF；文本回读比对仅统一 CRLF/LF，不忽略其他空白或内容差异。
- 凭据仅字面量解析本机 `~/.config/zhenliao/integrations.env` 白名单键（`REDMINE_BASE_URL`、`REDMINE_API_KEY` 及各端/默认负责人 ID），不 source、不执行配置。密钥不进命令行、正文、日志或检查点。
- 创建问题使用独立一行 `[task_key: 稳定标识]`，查重限定数字项目 ID（`8`）、排除子项目、全状态、真实完整分页；同标识多个问题停止，旧格式标识要求人工核对而非直接另建。相似标题不自动绑定；精确同标题但缺稳定绑定时先停止核对，不直接创建重复问题。
- 已有问题只绑定和回读，不覆盖标题/负责人/状态。关闭问题不重开，也不自动新建替代。需要新的独立交付时使用经确认的新 `task_key`。
- 备注正文只包含业务文本，不再附加 `event_key` 或隐藏注释；本地保存事件、`journal_id` 和载荷摘要。按本地关联或唯一正文核对，同事件相同内容不重复追加，内容改变或匹配歧义时停止。
- Wiki 更新先 GET，保留父级和修改前正文、版本，以真实 version PUT；409 停止并要求重读合并，不自动覆盖。无内容变化不新增版本；写后 GET 验证正文、父级和版本。
- 预览输出动作、目标及载荷摘要，原文由操作者审核输入文件。新正文拒绝本地路径（`/Users/`、`file://`、`.trellis/`、相对 `docs/`）和凭据；本服务问题/Wiki 引用需远端回读核验；本仓 GitHub 代码文件引用仅校验 `https://github.com/OwerA2Z/content-hub/blob/<ref>/<file_path>` 格式，不请求 GitHub API、不依赖 GitHub Token；带凭据、查询参数或片段的 URL 及其他未支持站点链接拒绝写入。
- 状态推进、附件上传、Wiki 新页指定父级目前无 CLI；脚本不支持状态流转时，回读并如实报告实际状态，不虚报“已解决/已关闭”。

## 5. 排期与进度规则

- `start_date` 与 `due_date` 为 `YYYY-MM-DD`，后者是计划完成日期，不是 `updated_on` 或 `closed_on`。
- 新建载荷必须显式提供两日期及整数 `done_ratio`；确实未排期可显式 `null`，不得无声遗漏或随意填当天。未开始通常为 `0`，已确认完成的实施可为 `100`；进行中的百分比按实际范围估算并写清依据。
- `update-tracking` 只允许 `start_date` / `due_date` / `done_ratio`，只提交本次变动的字段，跟帖说明依据；不改正文、状态或负责人：

```bash
python3 .trellis/scripts/redmine_sync.py update-tracking --project-id 8 --task-key <task_key> --issue-id <issue_id> --fields-file /path/tracking.json --text-file /path/basis.md --event-key schedule-review-001 --expected-updated-on '<真实updated_on>'
```

## 6. 错误与恢复矩阵

| 情况 | 行为 |
| --- | --- |
| 403 | 先按有限长度 JSON 分类：Cloudflare `1010 browser_signature_banned` 为网关客户端标识拦截，不能认定账号无权限；普通 403 报告 HTTP 状态并核查权限。不循环重试、不切浏览器绕过；写请求保留 `sending` 检查点 |
| POST 超时 / 5xx / 返回不可解析 | 不自动重发；下次先全量查重，找回同标识问题并验证字段后绑定 |
| 有 `sending` 但远端未找回 | 停止，保留现场；不能把未查到认定为未创建而再 POST |
| 201 后 GET 失败 / 字段不符 | 保留 `created_unverified` 及 Issue ID；恢复验证，不能再创建 |
| 422 | 保存明确校验拒绝；修正载荷后可显式再次执行，仍先查重；不变载荷不盲重试 |
| 备注 PUT 结果不确定 | 查 journals，同事件存在则恢复检查点；不存在则停止，避免重复通知 |
| 需求更新结果不确定 | 按 `journal_id` / 唯一正文查 journals；已存在不重写旧正文，未找到则停止；时间戳变化须重读合并 |
| Wiki 409 / 404 | 409 保留冲突状态和原文并重读合并；404 仅 `base-version=0` 允许新建，403/网络异常不视为不存在 |
| 检查点损坏 / 绑定冲突 / 分页异常 | 停止写入，不能初始化空状态继续 POST |

检查点以服务地址 + 项目 + `task_key` / 事件 / 页名隔离，原子落盘在仓库的 `.redmine-sync/pending/`。必须先证明未被 Git 跟踪且已在 `.gitignore` 忽略；目录 700、文件 600，文件锁防同机并发提交；同一 `task_key` 须串行同步。

## 7. 业务治理、触发时机与内容分工

### 7.1 常驻自动触发时机

以下两个节点在完成只读预览与脱敏校验后，直接执行 `--apply` 并回读核验（`inspect-issue --journal-formats --visible-event-keys`）：

1. **需求立项 / 定稿阶段（唯一建单锚点）**：明确纳入开发的新功能、需求改造或缺陷修复（非普通问答、只读排查、治理维护或明确禁止外部写入），先 `check` + `find` 查重，再在 `publish_content(8)` 创建或绑定 Redmine 问题并回读。尚在讨论标“需求草案／待确认”；建单不代表批准实施。
2. **阶段交付 / 验收通过收尾阶段（唯一最终交付跟帖）**：阶段改动完成、验证通过、验收或收尾前，核实问题已建单并追加唯一业务交付跟帖（实际改动、验证结果、提交引用、未验证项与待办、Wiki 更新结论）后回读。开发中间过程不发流水帖。

### 7.2 Wiki、Redmine 与 Trellis 内容分工

- **Wiki（长期查阅）**：只保留长期功能说明、共享业务规则、当前生效行为、必要部署维护知识与关联问题入口；不要求每个新功能建 Wiki 页，不复制开发流水、完整任务计划或验收清单。无长期知识变化则在交付跟帖中写明“无需更新 Wiki”。
- **Redmine 问题描述与跟帖**：
  - 需求描述按「目标 / 范围 / 接口依据 / 验收标准」组织；接口事实源引用本仓正式文档或代码链接，不另建完整协议副本。
  - 阶段交付跟帖按「实际改动 / 验证结果 / 未验证项与待办 / 交付状态」组织（无内容小节省略）；测试逐项写执行内容与结果，提交、部署、Wiki 结论分别列明。
  - 统一 Markdown（`###` 标题，禁 `h3.` Textile），代码/接口/命令/字段用行内代码，禁止写入本地绝对路径、凭据、`event_key` 等同步元数据或 AI 留痕过程说明。
- **Trellis（本地规划与会话衔接）**：不将 `.trellis/tasks/`、workspace、JSONL 或原始对话批量发布到 Wiki；`task.py finish` 仅结束当前任务指向，不代表实现完成或远端关闭。

### 7.3 提交与代码链接规范

- 尚未提交写“本地修改，尚无提交”；仅本地提交写“远端未确认”；确认远端分支或提交存在后才附代码库关联与文件链接。
- **Commit Message 关联规范**：本项目已在 Redmine 关联 Git 代码库，已建单任务的业务提交统一在 commit message 中附 `refs #<issue_id>`（如 `refs #207`），由 Redmine 自动挂接到问题侧栏的「关联的版本」；**禁止使用 `fixes` / `closes` 自动关单**，也不改写已推送远端的历史提交。
- **帖子内代码库引用**：交付跟帖同步使用 Redmine 原生版本库引用语法关联提交与关键文件（**不要放入反引号**，以便 Redmine 自动渲染可点击链接）：
  - 提交关联：`commit:<sha>`（如 `commit:c8318d7f`）
  - 文件关联：`source:<file_path>@<sha>`（如 `source:src/server/routes/channels.ts@c8318d7f`）
- 如同时附 GitHub 链接，须指向具体分支/提交中的文件路径：`https://github.com/OwerA2Z/content-hub/blob/<ref>/<file_path>`，不使用裸 `/commit/<sha>` 链接。
- 不擅自关闭或重开已关闭问题；独立新工作另建并关联。

## 8. 验证命令

```bash
python3 -m unittest discover -s .trellis/scripts -p test_redmine_sync.py -v
python3 .trellis/scripts/redmine_sync.py check
```

离线测试使用内存 API、临时 Git 仓与模拟超时，无真实远端写入；`check` 仅验证只读连通性与项目元数据，不创建测试用远端问题。
