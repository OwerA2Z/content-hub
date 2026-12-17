import { randomUUID } from "node:crypto";
import { Pool, type PoolClient, type QueryResultRow } from "pg";
import type { Article, ArticleStatus, Operation, UploadArticleInput } from "../../shared/contracts";
import { contentHash } from "../dedup";
import { config } from "../config";

export interface ArticleQuery {
  q?: string;
  status?: ArticleStatus;
  page: number;
  pageSize: number;
  includeArchived?: boolean;
}

export interface AiArticleQuery {
  q?: string;
  source?: string;
  from?: string;
  to?: string;
  limit: number;
  cursor?: string;
}

export interface AiArticlePage {
  items: Article[];
  nextCursor?: string;
  hasMore: boolean;
}

export interface AuditEntry {
  action: string;
  actorType: "api" | "admin" | "system";
  actorId?: string;
  articleId?: string;
  operationId?: string;
  success?: boolean;
}

export type DeleteWechatDraftResult =
  | { status: "deleted"; article: Article; draftId: string }
  | { status: "not_found" }
  | { status: "conflict"; reason: string }
  | { status: "unconfirmed"; reason: string };

export interface ArticleRepository {
  createOrGet(input: UploadArticleInput): Promise<{ article: Article; created: boolean }>;
  list(query: ArticleQuery): Promise<{ items: Article[]; total: number }>;
  get(id: string): Promise<Article | undefined>;
  updateMedia(id: string, coverUrl?: string, images?: string[], coverAssetId?: string): Promise<Article | undefined>;
  updateStatus(id: string, status: ArticleStatus): Promise<Article | undefined>;
  createOperation(articleId: string, action: Operation["action"]): Promise<Operation>;
  createOrGetPendingOperation(articleId: string, action: Operation["action"]): Promise<{ operation: Operation; created: boolean }>;
  getOperation(id: string): Promise<Operation | undefined>;
  getLatestFailedOperation(articleId: string): Promise<Operation | undefined>;
  listPendingOperations(): Promise<Operation[]>;
  completeOperation(id: string, status: Operation["status"], values?: Pick<Operation, "externalId" | "errorMessage">): Promise<Operation | undefined>;
  setOperationExternalId(id: string, externalId: string): Promise<Operation | undefined>;
  deleteWechatDraft(articleId: string, operationId: string, deleteRemote: (draftId: string) => Promise<void>): Promise<DeleteWechatDraftResult>;
  recordAudit(entry: AuditEntry): Promise<void>;
  confirmPublish(id: string, publishId: string, publishedAt: string): Promise<Article | undefined>;
  listAiArticles(query: AiArticleQuery): Promise<AiArticlePage>;
  getAiArticle(id: string): Promise<Article | undefined>;
  listDedupCandidates(): Promise<Article[]>;
  listPlanArticles(strategyId: string, seriesId: string, limit: number): Promise<Article[]>;
}

export class MemoryRepository implements ArticleRepository {
  private readonly articles = new Map<string, Article>();
  private readonly operations = new Map<string, Operation>();
  private readonly articleLocks = new Map<string, Promise<void>>();
  private readonly activeDraftDeletes = new Set<string>();

  private async withArticleLock<T>(articleId: string, fn: () => Promise<T> | T): Promise<T> {
    const previous = this.articleLocks.get(articleId) ?? Promise.resolve();
    let release!: () => void;
    const current = new Promise<void>((resolve) => { release = resolve; });
    const tail = previous.then(() => current);
    this.articleLocks.set(articleId, tail);
    await previous;
    try {
      return await fn();
    } finally {
      release();
      if (this.articleLocks.get(articleId) === tail) this.articleLocks.delete(articleId);
    }
  }

  async createOrGet(input: UploadArticleInput): Promise<{ article: Article; created: boolean }> {
    const existing = [...this.articles.values()].find(
      (article) => article.source === input.source && article.externalId === input.externalId && input.source && input.externalId,
    );
    if (existing) return { article: existing, created: false };
    const now = new Date().toISOString();
    const article: Article = {
      id: randomUUID(),
      ...input,
      images: input.images ?? [],
      metadata: input.metadata ?? {},
      summary: input.summary,
      outline: input.outline ?? [],
      topics: input.topics ?? [],
      keywords: input.keywords ?? [],
      contentHash: contentHash(input.content),
      status: "uploaded",
      publishConfirmed: false,
      createdAt: now,
      updatedAt: now,
    };
    this.articles.set(article.id, article);
    return { article, created: true };
  }

  async list(query: ArticleQuery): Promise<{ items: Article[]; total: number }> {
    const filtered = [...this.articles.values()]
      .filter((article) => query.includeArchived || article.status !== "archived")
      .filter((article) => !query.status || article.status === query.status)
      .filter((article) => !query.q || `${article.title} ${article.digest ?? ""}`.toLowerCase().includes(query.q.toLowerCase()))
      .sort((a, b) => b.createdAt.localeCompare(a.createdAt));
    const start = (query.page - 1) * query.pageSize;
    return { items: filtered.slice(start, start + query.pageSize), total: filtered.length };
  }

  async get(id: string): Promise<Article | undefined> {
    return this.articles.get(id);
  }

  async updateMedia(id: string, coverUrl?: string, images?: string[], coverAssetId?: string) {
    const article = this.articles.get(id);
    if (!article) return undefined;
    const updated = { ...article, ...(coverUrl !== undefined ? { coverUrl } : {}), ...(images !== undefined ? { images } : {}), ...(coverAssetId !== undefined ? { coverAssetId } : {}), updatedAt: new Date().toISOString() };
    this.articles.set(id, updated);
    return updated;
  }

  async updateStatus(id: string, status: ArticleStatus): Promise<Article | undefined> {
    return this.withArticleLock(id, () => {
      const article = this.articles.get(id);
      if (!article) return undefined;
      const updated = { ...article, status, updatedAt: new Date().toISOString(), ...(status === "archived" ? { archivedAt: new Date().toISOString() } : {}) };
      this.articles.set(id, updated);
      return updated;
    });
  }

  async createOperation(articleId: string, action: Operation["action"]): Promise<Operation> {
    return (await this.createOrGetPendingOperation(articleId, action)).operation;
  }

  async createOrGetPendingOperation(articleId: string, action: Operation["action"]): Promise<{ operation: Operation; created: boolean }> {
    return this.withArticleLock(articleId, () => {
      const existing = [...this.operations.values()].find((item) => item.articleId === articleId && item.provider === "wechat" && item.action === action && item.status === "pending");
      if (existing) return { operation: existing, created: false };
      const operation: Operation = { id: randomUUID(), articleId, provider: "wechat", action, status: "pending", createdAt: new Date().toISOString() };
      this.operations.set(operation.id, operation);
      return { operation, created: true };
    });
  }

  async getOperation(id: string): Promise<Operation | undefined> { return this.operations.get(id); }
  async getLatestFailedOperation(articleId: string) { return [...this.operations.values()].filter((item) => item.articleId === articleId && item.status === "failed").sort((a, b) => b.createdAt.localeCompare(a.createdAt))[0]; }
  async listPendingOperations() { return [...this.operations.values()].filter((item) => item.status === "pending"); }

  async completeOperation(id: string, status: Operation["status"], values?: Pick<Operation, "externalId" | "errorMessage">): Promise<Operation | undefined> {
    const existing = this.operations.get(id);
    if (!existing) return undefined;
    return this.withArticleLock(existing.articleId, () => {
      const operation = this.operations.get(id);
      if (!operation) return undefined;
      const updated = { ...operation, status, ...values, completedAt: new Date().toISOString() };
      this.operations.set(id, updated);
      return updated;
    });
  }
  async setOperationExternalId(id: string, externalId: string) { const operation = this.operations.get(id); if (!operation) return undefined; const updated = { ...operation, externalId }; this.operations.set(id, updated); return updated; }

  async deleteWechatDraft(articleId: string, operationId: string, deleteRemote: (draftId: string) => Promise<void>): Promise<DeleteWechatDraftResult> {
    if (this.activeDraftDeletes.has(articleId)) {
      return { status: "conflict", reason: "该文章正在执行删除微信草稿操作，请刷新后核对" };
    }
    this.activeDraftDeletes.add(articleId);
    try {
      return await this.withArticleLock(articleId, async () => {
        const article = this.articles.get(articleId);
        if (!article) return { status: "not_found" };
        const target = this.operations.get(operationId);
        if (!isSucceededWechatDraft(target, articleId)) return { status: "not_found" };

        const succeededDrafts = [...this.operations.values()].filter(
          (item) => item.articleId === articleId && item.provider === "wechat" && item.action === "draft" && item.status === "succeeded",
        );
        const latestCheck = checkLatestSucceededDraft(succeededDrafts, operationId);
        if (!latestCheck.ok) return latestCheck.result;

        if (!isArticleEligibleForDraftDelete(article)) {
          return { status: "conflict", reason: "当前文章状态不允许删除微信草稿，请刷新后核对" };
        }
        const hasPending = [...this.operations.values()].some(
          (item) => item.articleId === articleId && item.provider === "wechat" && item.status === "pending",
        );
        if (hasPending) {
          return { status: "conflict", reason: "该文章存在进行中的微信操作，请刷新后核对" };
        }

        const draftId = target.externalId.trim();
        await deleteRemote(draftId);

        const current = this.articles.get(articleId);
        if (!current || !isArticleEligibleForDraftDelete(current)) {
          return { status: "unconfirmed", reason: "微信草稿已删除，但本地文章状态未确认更新，请先核对微信草稿箱与本地状态，请勿自动重试" };
        }
        const updated: Article = { ...current, status: "uploaded", updatedAt: new Date().toISOString() };
        this.articles.set(articleId, updated);
        return { status: "deleted", article: updated, draftId };
      });
    } finally {
      this.activeDraftDeletes.delete(articleId);
    }
  }

  async recordAudit(_entry: AuditEntry) { /* 内存适配器不持久化审计，仅保证接口一致。 */ }
  async confirmPublish(id: string, publishId: string, publishedAt: string) {
    return this.withArticleLock(id, () => {
      const article = this.articles.get(id);
      if (!article) return undefined;
      const updated = { ...article, status: "published" as const, publishConfirmed: true, wechatPublishId: publishId, publishedAt, updatedAt: new Date().toISOString() };
      this.articles.set(id, updated);
      return updated;
    });
  }
  async listAiArticles(query: AiArticleQuery): Promise<AiArticlePage> {
    const all = [...this.articles.values()]
      .filter((article) => article.status === "published" && article.publishConfirmed && !article.archivedAt)
      .filter((article) => !query.q || `${article.title} ${article.digest ?? ""}`.toLowerCase().includes(query.q.toLowerCase()))
      .filter((article) => !query.source || article.source === query.source)
      .filter((article) => !query.from || (article.publishedAt ?? "") >= query.from)
      .filter((article) => !query.to || (article.publishedAt ?? "") <= query.to)
      .sort((a, b) => `${b.publishedAt ?? ""}${b.id}`.localeCompare(`${a.publishedAt ?? ""}${a.id}`));
    const cursor = query.cursor;
    const start = cursor ? Math.max(0, all.findIndex((article) => `${article.publishedAt ?? ""}|${article.id}` === decodeCursor(cursor)) + 1) : 0;
    const items = all.slice(start, start + query.limit);
    const hasMore = start + query.limit < all.length;
    return { items, hasMore, nextCursor: hasMore && items.at(-1)?.publishedAt ? encodeCursor(items.at(-1)!) : undefined };
  }
  async getAiArticle(id: string) { const article = this.articles.get(id); return article?.status === "published" && article.publishConfirmed && !article.archivedAt ? article : undefined; }
  async listDedupCandidates() { return [...this.articles.values()].filter((article) => !article.archivedAt); }
  async listPlanArticles(strategyId: string, seriesId: string, limit: number) { return [...this.articles.values()].filter((article) => article.strategyId === strategyId && article.seriesId === seriesId && !article.archivedAt).sort((a, b) => b.createdAt.localeCompare(a.createdAt)).slice(0, limit); }
}

type ArticleRow = QueryResultRow & {
  id: string; external_id: string | null; source: string | null; title: string; content: string;
  content_format: "html"; author: string | null; digest: string | null; cover_url: string | null;
  images: string[]; metadata: Record<string, unknown>; summary: string | null; outline: string[]; topics: string[]; keywords: string[]; content_hash: string | null; status: ArticleStatus; created_at: Date; updated_at: Date; archived_at: Date | null;
  published_at: Date | null; wechat_publish_id: string | null; publish_confirmed: boolean; strategy_id: string | null; series_id: string | null; brief_id: string | null; cover_asset_id: string | null;
};

function toArticle(row: ArticleRow): Article {
  return {
    id: row.id, externalId: row.external_id ?? undefined, source: row.source ?? undefined, title: row.title,
    content: row.content, contentFormat: row.content_format, author: row.author ?? undefined, digest: row.digest ?? undefined, summary: row.summary ?? undefined, outline: row.outline ?? [], topics: row.topics ?? [], keywords: row.keywords ?? [], contentHash: row.content_hash ?? contentHash(row.content),
    coverUrl: row.cover_url ?? undefined, coverAssetId: row.cover_asset_id ?? undefined, images: row.images ?? [], metadata: row.metadata ?? {}, status: row.status,
    createdAt: row.created_at.toISOString(), updatedAt: row.updated_at.toISOString(), archivedAt: row.archived_at?.toISOString(), publishedAt: row.published_at?.toISOString(), wechatPublishId: row.wechat_publish_id ?? undefined, publishConfirmed: row.publish_confirmed ?? false, strategyId: row.strategy_id ?? undefined, seriesId: row.series_id ?? undefined, briefId: row.brief_id ?? undefined,
  };
}

/** PostgreSQL 适配器：配置 DATABASE_URL 后自动启用，开发无数据库时仍可用内存适配器。 */
export class PgRepository implements ArticleRepository {
  private readonly pool: Pool;
  private readonly ready: Promise<void>;

  constructor(databaseUrl: string) {
    this.pool = new Pool({ connectionString: databaseUrl });
    this.ready = this.pool.query("SELECT 1").then(() => undefined);
  }

  async waitUntilReady() { await this.ready; }

  async createOrGet(input: UploadArticleInput): Promise<{ article: Article; created: boolean }> {
    await this.ready;
    const id = randomUUID();
    const result = await this.pool.query<ArticleRow>(
      `INSERT INTO articles (id, external_id, source, title, content, content_format, author, digest, cover_url, cover_asset_id, images, metadata, summary, outline, topics, keywords, content_hash, strategy_id, series_id, brief_id)
       VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12::jsonb,$13,$14::jsonb,$15::jsonb,$16::jsonb,$17,$18,$19,$20)
       ON CONFLICT (source, external_id) WHERE source IS NOT NULL AND external_id IS NOT NULL DO NOTHING
       RETURNING *`,
      [id, input.externalId ?? null, input.source ?? null, input.title, input.content, input.contentFormat, input.author ?? null, input.digest ?? null, input.coverUrl ?? null, input.coverAssetId ?? null, JSON.stringify(input.images ?? []), JSON.stringify(input.metadata ?? {}), input.summary ?? null, JSON.stringify(input.outline ?? []), JSON.stringify(input.topics ?? []), JSON.stringify(input.keywords ?? []), contentHash(input.content), input.strategyId ?? null, input.seriesId ?? null, input.briefId ?? null],
    );
    if (result.rows[0]) return { article: toArticle(result.rows[0]), created: true };
    const existing = await this.pool.query<ArticleRow>("SELECT * FROM articles WHERE source = $1 AND external_id = $2 LIMIT 1", [input.source, input.externalId]);
    if (!existing.rows[0]) throw new Error("幂等文章写入后无法读取记录");
    return { article: toArticle(existing.rows[0]), created: false };
  }

  async list(query: ArticleQuery): Promise<{ items: Article[]; total: number }> {
    await this.ready;
    const values: unknown[] = [];
    const clauses = [query.includeArchived ? "TRUE" : "status <> 'archived'"];
    if (query.status) { values.push(query.status); clauses.push(`status = $${values.length}`); }
    if (query.q) { values.push(`%${query.q}%`); clauses.push(`(title ILIKE $${values.length} OR digest ILIKE $${values.length})`); }
    const where = clauses.join(" AND ");
    const count = await this.pool.query<{ count: string }>(`SELECT count(*)::text AS count FROM articles WHERE ${where}`, values);
    values.push(query.pageSize, (query.page - 1) * query.pageSize);
    const rows = await this.pool.query<ArticleRow>(`SELECT * FROM articles WHERE ${where} ORDER BY created_at DESC LIMIT $${values.length - 1} OFFSET $${values.length}`, values);
    return { items: rows.rows.map(toArticle), total: Number(count.rows[0]?.count ?? 0) };
  }

  async get(id: string) { await this.ready; const result = await this.pool.query<ArticleRow>("SELECT * FROM articles WHERE id = $1", [id]); return result.rows[0] ? toArticle(result.rows[0]) : undefined; }
  async updateMedia(id: string, coverUrl?: string, images?: string[], coverAssetId?: string) { await this.ready; const result = await this.pool.query<ArticleRow>("UPDATE articles SET cover_url=COALESCE($2,cover_url), images=COALESCE($3::jsonb,images), cover_asset_id=COALESCE($4,cover_asset_id), updated_at=now() WHERE id=$1 RETURNING *", [id, coverUrl ?? null, images === undefined ? null : JSON.stringify(images), coverAssetId ?? null]); return result.rows[0] ? toArticle(result.rows[0]) : undefined; }
  // 归档判断单独绑定布尔参数，避免状态参数同时参与赋值与文本比较产生类型冲突。
  async updateStatus(id: string, status: ArticleStatus) { await this.ready; const result = await this.pool.query<ArticleRow>("UPDATE articles SET status = $2, updated_at = now(), archived_at = CASE WHEN $3 THEN now() ELSE NULL END WHERE id = $1 RETURNING *", [id, status, status === "archived"]); return result.rows[0] ? toArticle(result.rows[0]) : undefined; }
  async createOperation(articleId: string, action: Operation["action"]) {
    return (await this.createOrGetPendingOperation(articleId, action)).operation;
  }
  async createOrGetPendingOperation(articleId: string, action: Operation["action"]): Promise<{ operation: Operation; created: boolean }> {
    await this.ready;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const operation: Operation = { id: randomUUID(), articleId, provider: "wechat", action, status: "pending", createdAt: new Date().toISOString() };
      const inserted = await this.pool.query<Operation>(
        "INSERT INTO channel_operations (id, article_id, provider, action) VALUES ($1,$2,$3,$4) ON CONFLICT (article_id, provider, action) WHERE status = 'pending' DO NOTHING RETURNING id, article_id AS \"articleId\", provider, action, status, external_id AS \"externalId\", error_message AS \"errorMessage\", created_at AS \"createdAt\", completed_at AS \"completedAt\"",
        [operation.id, articleId, "wechat", action],
      );
      if (inserted.rows[0]) return { operation: inserted.rows[0], created: true };
      const existing = await this.pool.query<Operation>(
        "SELECT id, article_id AS \"articleId\", provider, action, status, external_id AS \"externalId\", error_message AS \"errorMessage\", created_at AS \"createdAt\", completed_at AS \"completedAt\" FROM channel_operations WHERE article_id = $1 AND provider = 'wechat' AND action = $2 AND status = 'pending' LIMIT 1",
        [articleId, action],
      );
      if (existing.rows[0]) return { operation: existing.rows[0], created: false };
    }
    throw new Error("渠道操作幂等写入后无法读取任务");
  }
  async getOperation(id: string) { await this.ready; const result = await this.pool.query<Operation>("SELECT id, article_id AS \"articleId\", provider, action, status, external_id AS \"externalId\", error_message AS \"errorMessage\", created_at AS \"createdAt\", completed_at AS \"completedAt\" FROM channel_operations WHERE id = $1", [id]); return result.rows[0]; }
  async getLatestFailedOperation(articleId: string) { await this.ready; const result = await this.pool.query<Operation>("SELECT id, article_id AS \"articleId\", provider, action, status, external_id AS \"externalId\", error_message AS \"errorMessage\", created_at AS \"createdAt\", completed_at AS \"completedAt\" FROM channel_operations WHERE article_id = $1 AND status = 'failed' ORDER BY created_at DESC LIMIT 1", [articleId]); return result.rows[0]; }
  async listPendingOperations() { await this.ready; const result = await this.pool.query<Operation>("SELECT id, article_id AS \"articleId\", provider, action, status, external_id AS \"externalId\", error_message AS \"errorMessage\", created_at AS \"createdAt\", completed_at AS \"completedAt\" FROM channel_operations WHERE status = 'pending' ORDER BY created_at ASC"); return result.rows; }
  async completeOperation(id: string, status: Operation["status"], values?: Pick<Operation, "externalId" | "errorMessage">) { await this.ready; const result = await this.pool.query<Operation>("UPDATE channel_operations SET status = $2, external_id = $3, error_message = $4, completed_at = now() WHERE id = $1 RETURNING id, article_id AS \"articleId\", provider, action, status, external_id AS \"externalId\", error_message AS \"errorMessage\", created_at AS \"createdAt\", completed_at AS \"completedAt\"", [id, status, values?.externalId ?? null, values?.errorMessage ?? null]); return result.rows[0]; }
  async setOperationExternalId(id: string, externalId: string) { await this.ready; const result = await this.pool.query<Operation>("UPDATE channel_operations SET external_id = $2 WHERE id = $1 RETURNING id, article_id AS \"articleId\", provider, action, status, external_id AS \"externalId\", error_message AS \"errorMessage\", created_at AS \"createdAt\", completed_at AS \"completedAt\"", [id, externalId]); return result.rows[0]; }

  async deleteWechatDraft(articleId: string, operationId: string, deleteRemote: (draftId: string) => Promise<void>): Promise<DeleteWechatDraftResult> {
    await this.ready;
    const client = await this.pool.connect();
    let inTransaction = false;
    let remoteDeleted = false;
    try {
      await client.query("BEGIN");
      inTransaction = true;
      let articleResult: { rows: ArticleRow[] };
      try {
        articleResult = await client.query<ArticleRow>("SELECT * FROM articles WHERE id = $1 FOR UPDATE NOWAIT", [articleId]);
      } catch (error) {
        if (isPgLockNotAvailable(error)) {
          await safeRollback(client);
          inTransaction = false;
          return { status: "conflict", reason: "该文章正在执行其他操作，请刷新后核对" };
        }
        throw error;
      }
      const articleRow = articleResult.rows[0];
      if (!articleRow) {
        await safeRollback(client);
        inTransaction = false;
        return { status: "not_found" };
      }
      const article = toArticle(articleRow);

      const targetResult = await client.query<Operation>(
        "SELECT id, article_id AS \"articleId\", provider, action, status, external_id AS \"externalId\", error_message AS \"errorMessage\", created_at AS \"createdAt\", completed_at AS \"completedAt\" FROM channel_operations WHERE id = $1 AND article_id = $2",
        [operationId, articleId],
      );
      const target = targetResult.rows[0];
      if (!isSucceededWechatDraft(target, articleId)) {
        await safeRollback(client);
        inTransaction = false;
        return { status: "not_found" };
      }

      const latestResult = await client.query<LatestDraftRow>(
        "SELECT id, external_id AS \"externalId\", completed_at AS \"completedAt\", completed_at::text AS \"completedAtText\" FROM channel_operations WHERE article_id = $1 AND provider = 'wechat' AND action = 'draft' AND status = 'succeeded' ORDER BY (completed_at IS NULL) DESC, completed_at DESC LIMIT 2",
        [articleId],
      );
      const latestCheck = checkPgLatestSucceededDraft(latestResult.rows, operationId);
      if (!latestCheck.ok) {
        await safeRollback(client);
        inTransaction = false;
        return latestCheck.result;
      }

      if (!isArticleEligibleForDraftDelete(article)) {
        await safeRollback(client);
        inTransaction = false;
        return { status: "conflict", reason: "当前文章状态不允许删除微信草稿，请刷新后核对" };
      }

      const pendingResult = await client.query<{ exists?: number }>(
        "SELECT 1 AS exists FROM channel_operations WHERE article_id = $1 AND provider = 'wechat' AND status = 'pending' LIMIT 1",
        [articleId],
      );
      if (pendingResult.rows.length > 0) {
        await safeRollback(client);
        inTransaction = false;
        return { status: "conflict", reason: "该文章存在进行中的微信操作，请刷新后核对" };
      }

      const draftId = target.externalId.trim();
      await deleteRemote(draftId);
      remoteDeleted = true;

      const updatedResult = await client.query<ArticleRow>(
        "UPDATE articles SET status = 'uploaded', updated_at = now() WHERE id = $1 AND status = 'draft_ready' AND archived_at IS NULL AND publish_confirmed = false AND published_at IS NULL AND wechat_publish_id IS NULL RETURNING *",
        [articleId],
      );
      const affected = updatedResult.rowCount ?? updatedResult.rows.length;
      if (affected !== 1 || !updatedResult.rows[0]) {
        await safeRollback(client);
        inTransaction = false;
        return { status: "unconfirmed", reason: "微信草稿已删除，但本地文章状态未确认更新，请先核对微信草稿箱与本地状态，请勿自动重试" };
      }
      await client.query("COMMIT");
      inTransaction = false;
      return { status: "deleted", article: toArticle(updatedResult.rows[0]), draftId };
    } catch (error) {
      if (inTransaction) {
        await safeRollback(client);
        inTransaction = false;
      }
      if (remoteDeleted) {
        const code = typeof error === "object" && error && "code" in error && typeof error.code === "string" ? error.code : undefined;
        console.error(JSON.stringify({ level: "error", message: "微信草稿远端已删除，但本地状态提交失败", articleId, operationId, ...(code ? { code } : {}) }));
        return { status: "unconfirmed", reason: "微信草稿删除已收到远端确认，但本地状态提交未确认，请先核对微信草稿箱与本地文章状态，请勿自动重试" };
      }
      throw error;
    } finally {
      client.release();
    }
  }
  async recordAudit(entry: AuditEntry) { await this.ready; await this.pool.query("INSERT INTO audit_logs (id, action, actor_type, actor_id, article_id, operation_id, success) VALUES ($1,$2,$3,$4,$5,$6,$7)", [randomUUID(), entry.action, entry.actorType, entry.actorId ?? null, entry.articleId ?? null, entry.operationId ?? null, entry.success ?? true]); }
  async confirmPublish(id: string, publishId: string, publishedAt: string) { await this.ready; const result = await this.pool.query<ArticleRow>("UPDATE articles SET status = 'published', publish_confirmed = true, wechat_publish_id = $2, published_at = $3, updated_at = now() WHERE id = $1 RETURNING *", [id, publishId, publishedAt]); return result.rows[0] ? toArticle(result.rows[0]) : undefined; }
  async listAiArticles(query: AiArticleQuery): Promise<AiArticlePage> {
    await this.ready;
    const values: unknown[] = [];
    const clauses = ["status = 'published'", "publish_confirmed = true", "archived_at IS NULL"];
    if (query.q) { values.push(`%${query.q}%`); clauses.push(`(title ILIKE $${values.length} OR digest ILIKE $${values.length})`); }
    if (query.source) { values.push(query.source); clauses.push(`source = $${values.length}`); }
    if (query.from) { values.push(query.from); clauses.push(`published_at >= $${values.length}`); }
    if (query.to) { values.push(query.to); clauses.push(`published_at <= $${values.length}`); }
    const cursor = query.cursor ? decodeCursor(query.cursor) : undefined;
    if (cursor) { const [publishedAt, id] = cursor.split("|"); values.push(publishedAt, id); clauses.push(`(published_at, id) < ($${values.length - 1}, $${values.length})`); }
    values.push(query.limit + 1);
    const rows = await this.pool.query<ArticleRow>(`SELECT * FROM articles WHERE ${clauses.join(" AND ")} ORDER BY published_at DESC, id DESC LIMIT $${values.length}`, values);
    const hasMore = rows.rows.length > query.limit;
    const items = rows.rows.slice(0, query.limit).map(toArticle);
    return { items, hasMore, nextCursor: hasMore && items.at(-1)?.publishedAt ? encodeCursor(items.at(-1)!) : undefined };
  }
  async getAiArticle(id: string) { await this.ready; const result = await this.pool.query<ArticleRow>("SELECT * FROM articles WHERE id = $1 AND status = 'published' AND publish_confirmed = true AND archived_at IS NULL", [id]); return result.rows[0] ? toArticle(result.rows[0]) : undefined; }
  async listDedupCandidates() { await this.ready; const result = await this.pool.query<ArticleRow>("SELECT * FROM articles WHERE archived_at IS NULL AND status IN ('uploaded','draft_ready','publish_pending','published') ORDER BY created_at DESC LIMIT 1000"); return result.rows.map(toArticle); }
  async listPlanArticles(strategyId: string, seriesId: string, limit: number) { await this.ready; const result = await this.pool.query<ArticleRow>("SELECT * FROM articles WHERE strategy_id=$1 AND series_id=$2 AND archived_at IS NULL ORDER BY created_at DESC LIMIT $3", [strategyId, seriesId, limit]); return result.rows.map(toArticle); }
}

function encodeCursor(article: Article) { return Buffer.from(`${article.publishedAt}|${article.id}`).toString("base64url"); }
function decodeCursor(cursor: string) { try { return Buffer.from(cursor, "base64url").toString("utf8"); } catch { return ""; } }

type LatestDraftRow = QueryResultRow & {
  id: string;
  externalId: string | null;
  completedAt: Date | string | null;
  completedAtText?: string | null;
};

function isArticleEligibleForDraftDelete(article: Pick<Article, "status" | "archivedAt" | "publishConfirmed" | "publishedAt" | "wechatPublishId">) {
  return (
    article.status === "draft_ready" &&
    !article.archivedAt &&
    !article.publishConfirmed &&
    !article.publishedAt &&
    !article.wechatPublishId
  );
}

function isSucceededWechatDraft(operation: Operation | undefined, articleId: string): operation is Operation & { externalId: string } {
  return Boolean(
    operation &&
    operation.articleId === articleId &&
    operation.provider === "wechat" &&
    operation.action === "draft" &&
    operation.status === "succeeded" &&
    typeof operation.externalId === "string" &&
    operation.externalId.trim().length > 0,
  );
}

function parseTimestampMs(value: Date | string | null | undefined): number | undefined {
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? undefined : value.getTime();
  if (typeof value === "string" && value.trim()) {
    const parsed = Date.parse(value);
    return Number.isNaN(parsed) ? undefined : parsed;
  }
  return undefined;
}

function checkLatestSucceededDraft(
  succeededDrafts: Operation[],
  operationId: string,
): { ok: true } | { ok: false; result: DeleteWechatDraftResult } {
  if (succeededDrafts.length === 0) return { ok: false, result: { status: "not_found" } };
  const stamped: Array<{ operation: Operation; completedMs: number }> = [];
  for (const operation of succeededDrafts) {
    const completedMs = parseTimestampMs(operation.completedAt);
    if (completedMs === undefined) {
      return { ok: false, result: { status: "conflict", reason: "无法确定该文章的最新微信草稿，请刷新后核对" } };
    }
    stamped.push({ operation, completedMs });
  }
  stamped.sort((a, b) => b.completedMs - a.completedMs);
  if (stamped.length >= 2 && stamped[0].completedMs === stamped[1].completedMs) {
    return { ok: false, result: { status: "conflict", reason: "存在并列的最新微信草稿，无法确定删除目标，请刷新后核对" } };
  }
  const latest = stamped[0].operation;
  if (latest.id !== operationId || !latest.externalId?.trim()) {
    return { ok: false, result: { status: "conflict", reason: "目标草稿不是该文章的最新微信草稿，请刷新后核对" } };
  }
  return { ok: true };
}

function checkPgLatestSucceededDraft(
  rows: LatestDraftRow[],
  operationId: string,
): { ok: true } | { ok: false; result: DeleteWechatDraftResult } {
  if (rows.length === 0) return { ok: false, result: { status: "not_found" } };
  const first = rows[0];
  const firstMs = parseTimestampMs(first.completedAt);
  if (firstMs === undefined) {
    return { ok: false, result: { status: "conflict", reason: "无法确定该文章的最新微信草稿，请刷新后核对" } };
  }
  if (rows.length >= 2) {
    const second = rows[1];
    const secondMs = parseTimestampMs(second.completedAt);
    if (secondMs === undefined) {
      return { ok: false, result: { status: "conflict", reason: "无法确定该文章的最新微信草稿，请刷新后核对" } };
    }
    const tied = first.completedAtText && second.completedAtText
      ? first.completedAtText === second.completedAtText
      : firstMs === secondMs;
    if (tied) {
      return { ok: false, result: { status: "conflict", reason: "存在并列的最新微信草稿，无法确定删除目标，请刷新后核对" } };
    }
  }
  if (first.id !== operationId || !first.externalId?.trim()) {
    return { ok: false, result: { status: "conflict", reason: "目标草稿不是该文章的最新微信草稿，请刷新后核对" } };
  }
  return { ok: true };
}

function isPgLockNotAvailable(error: unknown): boolean {
  return Boolean(error && typeof error === "object" && "code" in error && error.code === "55P03");
}

async function safeRollback(client: PoolClient) {
  try { await client.query("ROLLBACK"); } catch { /* 连接已断开时忽略回滚失败，交由上层按未确认处理。 */ }
}

export const repository: ArticleRepository = config.DATABASE_URL ? new PgRepository(config.DATABASE_URL) : new MemoryRepository();
export const repositoryKind = config.DATABASE_URL ? "postgresql" : "memory-development";
export const repositoryReady = repository instanceof PgRepository ? repository.waitUntilReady() : Promise.resolve();
