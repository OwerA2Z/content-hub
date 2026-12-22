# Repository Guidelines

## Redmine 留痕与 Wiki 同步（核心摘要）

本仓库以 Redmine（`https://redmine.20180801.xyz/projects/publish_content`）为留痕与长期知识系统，**已获用户常驻授权自动写入**（预览脱敏通过后直接 `--apply` 并回读，不再逐次询问授权）：

- **两个触发锚点**：① **需求定稿时**查重并在 `publish_content(8)` 建单/绑定（共享稳定 `task_key`）；② **阶段交付 / 验收收尾前**追加唯一业务跟帖并回读（普通问答、只读检查、治理维护不建单）。
- **项目与默认负责人映射**：`publish_content`（项目 ID：`8`，名称「内容中心」，私有项目）；启用跟踪 `错误(1)` / `功能(2)` / `支持(3)`；默认负责人 `王浩(5)`。
- **执行铁律**：
  1. 统一调用 `.trellis/scripts/redmine_sync.py`（全局 `--repo` 如传入须放子命令之前），不临时拼 `urllib` 脚本；写后必回读（`inspect-issue --journal-formats --visible-event-keys`）。
  2. 正文与跟帖用 Markdown（`###` 标题，禁 `h3.` Textile），不写入本地绝对路径、凭据、`event_key` 等同步元数据或 AI 留痕过程说明；不覆盖他人状态/负责人，不擅自关闭或重开已关闭问题。
  3. 建单显式提供 `start_date`、`due_date`、`done_ratio`；脚本不支持状态流转时如实报告实际状态。本项目已关联 Redmine 代码库：已建单任务的 Git commit message 统一附 `refs #<issue_id>` 自动关联版本（禁 `fixes/closes` 自动关单），交付跟帖同时用 Redmine 原生引用 `commit:<sha>` 与 `source:<file_path>@<sha>`（勿放进反引号）关联提交和关键文件；外部 GitHub 链接须指向 `https://github.com/OwerA2Z/content-hub/blob/<ref>/<file_path>`，不用裸 `/commit/<sha>`。
- 完整命令、Wiki 分工、排版模板与失败恢复细则见 **[.trellis/redmine-sync.md](.trellis/redmine-sync.md)**（执行同步前按需读取）。

<!-- TRELLIS:START -->
# Trellis Instructions

These instructions are for AI assistants working in this project.

This project is managed by Trellis. The working knowledge you need lives under `.trellis/`:

- `.trellis/workflow.md` — development phases, when to create tasks, skill routing
- `.trellis/spec/` — package- and layer-scoped coding guidelines (read before writing code in a given layer)
- `.trellis/workspace/` — per-developer journals and session traces
- `.trellis/tasks/` — active and archived tasks (PRDs, research, jsonl context)

If a Trellis command is available on your platform (e.g. `/trellis:finish-work`, `/trellis:continue`), prefer it over manual steps. Not every platform exposes every command.

If you're using Codex or another agent-capable tool, additional project-scoped helpers may live in:
- `.agents/skills/` — reusable Trellis skills
- `.codex/agents/` — optional custom subagents

Managed by Trellis. Edits outside this block are preserved; edits inside may be overwritten by a future `trellis update`.

<!-- TRELLIS:END -->
