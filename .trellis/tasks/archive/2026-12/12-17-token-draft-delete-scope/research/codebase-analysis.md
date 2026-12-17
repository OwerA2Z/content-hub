# 代码库现状调研：Token 权限体系与草稿删除链路

- 调研时间：2026-12-17
- 目标仓库：`content-hub`
- 关联规范：
  - `.trellis/spec/backend/quality-guidelines.md:53-95`（Token 权限数量校验、已撤销 Token 删除契约、微信公众号配置与草稿同步契约）
  - `.trellis/spec/backend/index.md` / `.trellis/spec/frontend/index.md`（其余规范文档当前仍为模板占位）
  - 历史归档参考：`.trellis/tasks/archive/2026-11/11-09-wechat-draft-upload/`、`.trellis/tasks/archive/2026-11/11-09-wechat-auto-draft/`、`.trellis/tasks/archive/2026-11/11-09-channel-operation-resilience/`

---

## 1. Token 权限定义、存储与管理链路

### 1.1 共享权限白名单与标签（单一事实源）
- 文件：`src/shared/scopes.ts:1-37`
- 现有 `TOKEN_SCOPES` 共 15 项，全部采用两段式 `<domain>:<action>` 命名：
  - 文章：`articles:read`（读取文章）、`articles:write`（上传文章）、`articles:archive`（归档/恢复文章）
  - 内容规划：`planning:read`、`planning:write`
  - 候选池：`recommendations:read`、`recommendations:write`、`recommendations:accept`
  - 去重与任务：`dedup:check`、`operations:read`
  - 微信渠道：`wechat:draft`（创建微信草稿）、`wechat:publish`（提交微信发布）
  - 图片素材：`media:read`、`media:write`、`media:delete`（归档图片素材）
- 类型约束：`TokenScope = typeof TOKEN_SCOPES[number]`（`src/shared/scopes.ts:19`），`TOKEN_SCOPE_LABELS: Record<TokenScope, string>`（`src/shared/scopes.ts:21-37`）强制穷举每个 scope 的中文展示标签。

### 1.2 存储与持久化
- 表结构：`migrations/0009_api_tokens.sql:1-11` 与 `migrations/0011_token_scopes.sql:1-15`。
  - `api_tokens.scopes` 为 `jsonb NOT NULL DEFAULT '[]'`，建有 GIN 索引 `api_tokens_scopes_idx`。
  - 数据库层无 enum 约束，新增 scope **无需数据库迁移**。
- 存储实现：`src/server/tokens.ts:15-51`
  - `normalizeScopes`（`src/server/tokens.ts:15-23`）：按 `TOKEN_SCOPES` 白名单校验，未知权限或空数组直接抛错。
  - `MemoryTokenStore`（`src/server/tokens.ts:27-36`）：`verify` 使用 `requiredScopes.every((scope) => item.info.scopes.includes(scope))`（`line 35`）。
  - `PgTokenStore`（`src/server/tokens.ts:38-47`）：`verify` 使用 PostgreSQL JSONB 包含查询 `SELECT scopes @> $2::jsonb AS allowed FROM api_tokens WHERE token_hash=$1 AND revoked_at IS NULL LIMIT 1`（`line 46`）；`list` / `create` / `updateScopes` 均会对读取或写入的 scopes 调用 `normalizeScopes`。

### 1.3 管理员 Token CRUD 接口
- 文件：`src/server/routes/admin-tokens.ts:9-20`
- 校验规则遵循 `.trellis/spec/backend/quality-guidelines.md:53-62`：
  - `POST /api/v1/admin/tokens`（`line 13`）与 `PATCH /api/v1/admin/tokens/:id`（`line 15`）均动态使用 `z.array(z.enum(TOKEN_SCOPES)).min(1).max(TOKEN_SCOPES.length)`。
  - 因此新增 scope 到 `TOKEN_SCOPES` 后，管理接口会自动支持该权限及全选上限；`tests/app.test.ts:24-58` 也会自动以全部 `TOKEN_SCOPES` 验证创建与更新。

### 1.4 鉴权中间件与静态环境变量 Token
- 文件：`src/server/http/middleware.ts:1-44`、`src/server/config.ts:8`、`src/server/auth.ts:37-49`
- `configuredApiScopes`（`middleware.ts:7`）：启动时解析 `config.API_TOKEN_SCOPES`（默认 `"articles:read,articles:write,planning:read,dedup:check,operations:read"`，见 `config.ts:8`、`.env.example:5`、`.env.docker.example:8`），默认不包含 `wechat:*`、`articles:archive`、`media:*`。
- `hasScopes(req, requiredScopes)`（`middleware.ts:14-19`）：先比对静态 `config.API_TOKEN`，否则查 `tokenStore.verify`。
- 三种鉴权中间件：
  1. `requireScopes(requiredScopes)`（`middleware.ts:21-25`）：仅接受 Bearer Token；失败统一返回 `401` + `code: "INSUFFICIENT_SCOPE"` + `message: "需要权限：..."`。
  2. `requireAiScopes(requiredScopes)`（`middleware.ts:27-37`）：同 `requireScopes` + 按 IP 每分钟 120 次限流（`429 RATE_LIMITED`）。
  3. `requireAdminOrScopes(requiredScopes)`（`middleware.ts:39-42`）：先调 `hasScopes`，成功则置 `res.locals.authActorType = "api"` 放行；**若失败则无条件回落到 `requireAdminSession`**（`auth.ts:37-49`）。当调用方带了无权 Bearer Token 且无管理员 Cookie 时，最终返回 `401 ADMIN_UNAUTHORIZED`（`"请先登录后台"`），而不是 `INSUFFICIENT_SCOPE` 或 `403`。

### 1.5 前端 Token 配置与展示
- `src/client/lib/api/types.ts:1-2` 直接重导出 `TOKEN_SCOPES` 和 `TOKEN_SCOPE_LABELS`。
- `src/client/features/tokens/TokenManagementPage.tsx`：
  - `ScopeCheckboxes`（`lines 25-35`）直接遍历 `TOKEN_SCOPES` 渲染平铺复选框（目前无分组）。
  - 创建弹窗默认仅勾选 `["articles:read"]`（`lines 45, 84`）。
  - 列表列（`lines 164-172`）与详情弹窗（`lines 273-275`）直接按 `TOKEN_SCOPE_LABELS[scope]` 渲染 Tag。
- `src/client/features/api-center/ApiCenterPage.tsx:56-79` 与 `src/server/routes/integrations.ts:7-10`：展示开放接口目录（由后端 `/api/v1/integrations/ai` 下发 `endpoints` 对象，目前主要列出 AI/素材接口，未列出微信操作接口）。

---

## 2. 草稿与文章生命周期现状（核心发现）

### 2.1 当前仓库中不存在任何“删除草稿”接口或实现
经全仓检索，确认以下事实：
1. **微信渠道路由**（`src/server/routes/channels.ts:12-94`）仅包含：
   - `GET/PUT /channels/wechat/settings`、`PUT /channels/wechat/options`、`POST /channels/wechat/test`、`GET /channels/wechat/capabilities`（均仅 `requireAdminSession`）
   - `POST /articles/:id/wechat/retry`（`lines 52-66`，仅 `requireAdminSession`）
   - `POST /articles/:id/wechat/:action`（`lines 67-89`，`action` 仅限 `"draft" | "publish"`；鉴权分别为 `requireAdminOrScopes(["wechat:draft"])` 与 `requireAdminOrScopes(["wechat:publish"])`）
   - `GET /operations/:id`（`lines 90-92`，`requireAdminOrScopes(["operations:read"])`）
2. **文章路由**（`src/server/routes/articles.ts:12-43`）仅包含上传、查询、相似检测、封面更新、归档/恢复（`POST /articles/:id/:action`，`archive|restore`，需 `articles:archive`）。**不存在 `DELETE /articles/:id` 或草稿删除路由**。
3. **微信 Provider**（`src/server/channels/wechat.ts:14-19, 34-214`）：
   - `ChannelProvider` 接口只有 `getCapabilities`、`createDraft`、`publish`、`getPublishStatus`。
   - 已对接微信端点仅 `/cgi-bin/token`、`/cgi-bin/draft/add`、`/cgi-bin/freepublish/submit`、`/cgi-bin/freepublish/get`、`/cgi-bin/media/uploadimg`、`/cgi-bin/material/add_material`。
   - **尚未实现微信删除草稿接口 `/cgi-bin/draft/delete`**。

### 2.2 草稿标识（`media_id`）与文章状态的存储现状
- `articles` 表（`src/server/db/schema.ts:15-50`、`src/shared/contracts.ts:3-10, 82-110`）：
  - 状态枚举：`uploaded` | `draft_ready` | `publish_pending` | `published` | `sync_failed` | `archived`。
  - 仅持久化 `wechat_publish_id`（`wechatPublishId`）、`publish_confirmed`、`published_at`。
  - **没有 `wechat_draft_id` / `draft_media_id` 字段**。
  - **没有用户归属/多租户字段**（`ownerId`/`createdBy`）；系统为单管理员账号设计（`docs/user-guide.md:13`）。
- `channel_operations` 表（`src/server/db/schema.ts:52-62`、`migrations/0001_init.sql:25-41`）：
  - `action` 仅限 `"draft" | "publish"`（`src/shared/contracts.ts:128`）。
  - 草稿创建成功后，`channel-operations.ts:35-36` 将 `articles.status` 更新为 `draft_ready`，并在 `channel_operations.external_id` 写入微信返回的草稿 `media_id`（`status = 'succeeded'`）。
  - 唯一约束仅为 `channel_operations_pending_uq ON (article_id, provider, action) WHERE status = 'pending'`（`migrations/0001_init.sql:39-41`），因此**同一篇文章可能存在多条成功的 `draft` 操作记录**（多个微信草稿 `media_id`）。
  - `ArticleRepository`（`src/server/db/repository.ts:39-57`）目前仅有 `getOperation`、`getLatestFailedOperation`、`listPendingOperations`，**尚无按文章查询最新成功草稿操作或按 `externalId` 反查文章的方法**。

### 2.3 文章状态与下游依赖耦合
- 去重候选（`src/server/db/repository.ts:162, 252`、`src/server/dedup.ts:72`）：包含 `archived_at IS NULL` 且状态在 `uploaded / draft_ready / publish_pending / published` 的文章。
- AI 只读接口（`src/server/db/repository.ts:149, 238`）：仅返回 `status = 'published' AND publish_confirmed = true AND archived_at IS NULL`。
- 前端文章详情（`src/client/features/articles/ArticleDrawer.tsx:109-134`、`src/client/features/articles/useArticles.ts:18, 158, 196-205`）：
  - `draftId` 仅保存在前端当前会话的内存 state 中（刷新页面即丢失），用于触发 `publish(selected.id, draftId)`；前端文章详情目前无“删除微信草稿”按钮。
- 渠道任务异常恢复（`src/server/services/channel-operations.ts:26-82`）：
  - `processChannelOperation` 当前签名固定为 `action: "draft" | "publish"`，且失败时会把文章状态改为 `sync_failed`（`line 55`）。若将删除草稿纳入该函数需谨慎评估对 `sync_failed` 和 `retry`（`routes/channels.ts:61`）的影响。

---

## 3. 已有测试与文档锚点

- Token 单元测试：`tests/tokens.test.ts:1-43`
- Token HTTP 与全权限回归测试：`tests/app.test.ts:24-58`
- 鉴权中间件测试：`tests/ai.test.ts:5-17`、`tests/media.test.ts:24-55`
- 微信 Provider 单测：`tests/provider.test.ts:22-185`
- 微信 HTTP 集成测试：`tests/wechat-settings-http.test.ts:20-116`
- 渠道任务异常收口测试：`tests/channel-operations.test.ts:8-127`
- 文档：`docs/api.md`、`docs/ai-integration.md`、`docs/user-guide.md`
