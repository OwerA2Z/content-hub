# Token 删除微信草稿权限｜需求与实施方案

## 第一部分｜需求与验收（What）

让外部系统凭独立授权，撤回自己明确选中的微信草稿，不必取得管理员登录态或发布权限。删除不可撤销；保留本地文章、素材和创建记录，方便修改后重新同步。

### 已确认事实

- 权限与配置：`src/shared/scopes.ts:1-37` 定义 15 个两段式权限和标签。`src/server/routes/admin-tokens.ts:13-15` 的 POST /admin/tokens 和 PATCH /admin/tokens/:id 共用白名单与动态长度上限。前端 `src/client/lib/api/admin-tokens.ts:6-8` 传 scopes；`src/client/features/tokens/TokenManagementPage.tsx:25-35,45,84,95-102,164-172,261-285` 动态渲染、重置、回填及展示。
- 存储与鉴权：`migrations/0011_token_scopes.sql:1-15` 用 jsonb；`src/server/tokens.ts:15-23,35,40-46` 的 normalizeScopes 拒绝未知值，verify(secret, requiredScopes) 在内存和 PostgreSQL 验证权限。`src/server/config.ts:8` 静态默认无微信权限。`src/server/http/middleware.ts:10-25,39-42` 中 requireScopes 直接拒绝缺权请求，requireAdminOrScopes 会回退管理员会话。
- 草稿来源：`src/server/routes/channels.ts:51-91` 仅有重试、创建、发布和任务查询；手动创建返回 202 和 data.id，自动创建返回 operationId（`src/server/services/wechat-draft.ts:23-44`）。`src/server/services/channel-operations.ts:26-48,60-78` 将创建结果写为 draft_ready 和成功任务的 externalId；发布任务、失败重试和重启恢复均有其他语义。
- 归属与状态：`src/shared/contracts.ts:3-12,82-110`、`src/server/db/schema.ts:15-61` 无文章 owner、当前草稿 ID 或任务所属 AppID。文章 external_id 不是微信草稿 ID。`migrations/0001_init.sql:25-41` 仅限制同文章同渠道同动作的 pending 记录，历史成功稿可有多条。`src/server/routes/articles.ts:39-40` 归档/恢复不等同删除。
- 规范：`.trellis/spec/backend/quality-guidelines.md:53-62,74-95` 要求创建和编辑同步校验、凭证保护、真实渠道结果。现有 Provider 没有删除方法（`src/server/channels/wechat.ts:14-19,55-87`）；远端契约见本任务 `research/wechat-draft-delete-api.md:5-25`。

### 已拍板的范围与决策

| 调研项 | 用户确认的结果 | 验收 |
|---|---|---|
| D1、D4 对象与状态 | 仅删除微信端当前稿；仅允许 draft_ready、未发布、未归档且无在途任务；成功回到 uploaded，不把旧稿恢复为当前稿。 | 3–5 |
| D3 目标与模式 | 同步 DELETE；文章 ID 和创建任务 ID 均必填，必须命中该文章最新成功微信草稿。 | 3–6 |
| D2、D5 权限 | 新增 wechat:draft_delete「删除微信草稿」。新建仍只勾 articles:read；历史 Token 不补权，静态默认不变。 | 1–2 |
| D6 调用者 | 仅显式授权 Token，可删本站符合条件的其他创建者的稿件。无 Cookie 兜底，不隐含创建、查询或发布权。 | 2–4 |
| D7 交付面 | Token 管理页、删除接口与鉴权、双存储、微信调用、测试、三份文档。 | 1–7 |

不做：文章抽屉删除按钮、API 中心条目、批量或历史稿管理、按裸 media_id 删除、删除本地文章、跨租户归属体系、公共认证或其他权限重构。阻塞性待确认项：无。

【核心保障项】鉴权、目标校验、微信删除及本地状态写入须防并发、重复误删和公共模块回归；复合极端故障按 Fail-Closed 拒绝并由运维核对，不加重型基础设施。
【尽力而为项（Best-Effort）】审计日志与非关键展示刷新允许极端情况下漏记、重复或延迟；不引入 Outbox、跨服务历史回查或专属核验接口。

### 可观察验收用例

使用隔离环境及可控微信替身，检查请求次数、目标和文章回读；真实删除仅用获授权的测试公众号及一次性草稿。

1. **授权配置**：打开新建弹窗，确认仅默认读取文章；单选删除创建，再编辑为全选并刷新。创建 201、编辑 200，列表、详情和编辑正确回显中文标签及 16 项全量。提交空、未知、超长权限均不写入。
2. **拒绝与收权**：使用缺失、错误、已撤销、仅创建或发布、撤掉删除权的 Token、默认静态 Token 及仅管理员 Cookie 调用；再给无权请求附有效 Cookie。均为 401 INSUFFICIENT_SCOPE，提示「需要权限：wechat:draft_delete」，无微信请求、无状态变化。静态显式加权后可通过鉴权。
3. **定向删除**：同文章连续建 A、B 两稿，用另一枚仅有删除权的 Token 指定 B。仅向微信发送 B 的 media_id 一次；200、deleted=true；独立读权限回查为 uploaded，正文、素材、A 和创建历史仍在，允许再建稿。
4. **防误删**：B 有效时传 A，返回 409；错配其他文章任务、未知文章、无草稿记录或非成功草稿任务返回 404，非法 UUID 返回 400。分别模拟已发布、发布中、归档、同步失败、已回退 uploaded、已确认发布但状态被覆盖及在途任务，搭配有效历史任务均返回 409；均不调微信。
5. **并发与重放**：同一目标并发两次且微信成功，仅一次外呼、一次 200，另一次 409。成功后重放或新建 C 后重放 B 均为 409，C 不受影响。与创建、发布或归档竞争时不并行执行冲突操作、不覆盖后写状态。
6. **失败保护**：分别模拟无凭证、微信非零码、缺 errcode、超时；按下表报错，响应与日志无密钥、原始响应或带凭证 URL。无假成功、无 sync_failed 或自动重试。模拟远端成功但本地提交失败，提示人工核对而非返回成功。
7. **回归与可发现性**：核对三份文档能定位权限、ID 来源和限制；按 API 示例完成替身调用。原有创建、发布、retry 路由优先级和管理员登录逻辑不变。浏览器操作 Token 页无白屏、明显控制台错误或弹窗勾选被刷新覆盖。

## 第二部分｜技术方案与验证（How）

### 改动边界与数据契约

仅当前 content-hub 工作区。以下为拟新增契约，引用行号均为改动前基线。

- 在共享 scopes 的微信项旁追加枚举和标签。沿用现有管理接口及 TokenManagementPage 动态渲染，只有实际布局或回显不满足验收时才调整该页。无权限表迁移、无默认配置变动。
- 在 `src/server/routes/channels.ts` 单独注册 **DELETE /api/v1/articles/:id/wechat/drafts/:operationId**，无请求体。先用 requireScopes(["wechat:draft_delete"])，再校验两个 UUID。文档要求 Authorization: Bearer；本路由仅接受 Bearer 格式（公共解析器会保留裸值，局部限制）。不改 POST /wechat/:action 或公共鉴权。成功返回 200 `{"data":{"deleted":true}}`。错误沿用 `src/server/http/errors.ts:5-8` 的 error.code、message、可选 details。
- 在 `src/server/channels/wechat.ts` 的 ChannelProvider / WechatProvider 增加 `deleteDraft(draftId: string): Promise<void>`。复用 getCapabilities、凭证和 call<T>(path, init)（同文件 :37-53,95-127），仅服务端 POST /cgi-bin/draft/delete，JSON 为 `{"media_id":"<任务 externalId>"}`。要求 HTTP 成功且 errcode 严格为 0；限制凭证获取和删除调用总等待时间，不改变其他方法行为。任务无历史 AppID，使用当前配置的公众号；换号后不得将微信拒绝视为已删除。

| HTTP / code | 返回提示与条件 |
|---|---|
| 400 INVALID_DRAFT_TARGET | 文章或创建任务 ID 格式错误 |
| 401 INSUFFICIENT_SCOPE | 需要权限：wechat:draft_delete |
| 404 DRAFT_NOT_FOUND | 未找到匹配的微信草稿；不透露其他文章关联 |
| 409 DRAFT_CONFLICT | 非当前草稿、文章状态不允许或操作进行中；提示刷新核对 |
| 403 CHANNEL_CAPABILITY_UNAVAILABLE / 503 WECHAT_CONFIG_UNAVAILABLE | 未配置可用草稿能力 / 配置无法读取 |
| 502 WECHAT_DRAFT_DELETE_FAILED | 微信明确拒绝删除，仅附数字错误码；包括远端已不存在时的拒绝 |
| 503 DRAFT_DELETE_UNCONFIRMED | 超时、响应不完整或本地提交结果不明；提示先核对微信草稿箱与本地状态，禁止自动重试 |

### 目标校验与并发控制

1. 在 `src/server/services/wechat-draft.ts` 编排，给 `src/server/db/repository.ts:39-55` 的 ArticleRepository 及两实现新增专用受保护删除方法，传 articleId、operationId 和异步远端删除回调，返回明确结果。现有 getOperation(id)、updateStatus(id, status) 分开调用不能保证原子性；不把删除加入 processChannelOperation 或 pending 恢复队列。
2. 内存用按文章互斥并在 finally 释放；PG 同一连接开启短事务，先锁文章行 FOR UPDATE NOWAIT，再查任务。并发删除锁冲突映射 409；按文章串行化与 createOperation、updateStatus 的冲突写入，利用现有文章外键与行锁，内存对应入口同步防护（`src/server/db/repository.ts:110-137,226-231`）。仅在必要处调整竞争路径，不改变普通创建任务复用语义。外呼有界，异常回滚并释放连接。
3. 先核对任务属于该文章、provider=wechat、action=draft、status=succeeded、external_id 非空，再对照所有成功稿按 completed_at 最新者，时间缺失或并列无法确定时拒绝，不能跳过无 ID 新稿回退旧稿。核对文章状态、archived_at、publish_confirmed、published_at、wechat_publish_id 和同文章微信 pending 任务。任何不符都在外呼前退出。
4. 微信确认后仅将仍满足条件的文章改为 uploaded、更新 updated_at，检查影响行数并提交后才报成功。保留任务原值，以状态及最新任务 ID 阻断重放。外部与本地无法原子提交，结果不明时停止、脱敏告警并人工核对。锁释放后用 recordAudit(entry: AuditEntry) 记录 wechat.draft.delete、api、文章与任务 ID 和结果，日志失败不翻转删除结果（参考 `src/server/routes/channels.ts:84-86`）。

### 验证、兼容与回滚

- 在 `tests/app.test.ts:24-64`、`tests/tokens.test.ts`、`tests/repository.test.ts:25-43`、`tests/provider.test.ts:23-61` 扩展上述矩阵，必要时单列删除集成测试。验证实际 HTTP 响应及外呼次数；PG 断言查询参数、同连接提交/回滚与释放，在可用隔离 PG 上用双连接验证锁竞争，注明未实测项。
- `docs/api.md:196-202` 写完整请求与错误示例；`docs/ai-integration.md:25-49` 说明最小权限和任务 ID 来源、查询另需 operations:read；`docs/user-guide.md:73-80,113-115` 写授权、撤权、不可撤销及本地状态。明确创建任务 ID 不等于 media_id。
- 实施阶段按 `package.json:6-13` 运行 npm run typecheck、npm test、npm run build；无独立 lint 脚本。检查 git diff --check。启动或复用 npm run dev、npm run dev:client，在 Kettu 浏览器打开本地 Vite 地址，进入 Token 管理页执行用例 1、7，复核后再逐条人工验收。
- 上线时先确保所有服务实例都识别新权限，再开放授予。回滚前停止删除请求，移除静态配置新值并清理存量新权限（仅有此项的凭证按管理流程撤销并清理，不自动授予其他权限），确认含已撤销记录在内均不含新值再回旧版，否则旧 normalizeScopes 会使列表报错。远端删除无法回滚，需用保留的正文重新建稿。

Active task: .trellis/tasks/12-17-token-draft-delete-scope
