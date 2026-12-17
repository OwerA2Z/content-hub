import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRepository, PgRepository } from "../src/server/db/repository";

// 在构造适配器之前替换 Pool，连初始化 SELECT 1 也不访问真实数据库。
const { poolQuery, poolConnect } = vi.hoisted(() => ({ poolQuery: vi.fn(), poolConnect: vi.fn() }));
vi.mock("pg", () => ({ Pool: class { query = poolQuery; connect = poolConnect; } }));

describe("PgRepository.updateStatus", () => {
  beforeEach(() => poolQuery.mockReset().mockResolvedValue({ rows: [] }));
  it.each(["archived", "uploaded", "draft_ready", "publish_pending", "published", "sync_failed"] as const)(
    "%s 使用独立布尔参数控制归档时间",
    async (status) => {
      const repository = new PgRepository("postgresql://mock-only");
      await expect(repository.updateStatus("article-1", status)).resolves.toBeUndefined();
      expect(poolQuery).toHaveBeenCalledTimes(2);
      expect(poolQuery).toHaveBeenLastCalledWith(
        "UPDATE articles SET status = $2, updated_at = now(), archived_at = CASE WHEN $3 THEN now() ELSE NULL END WHERE id = $1 RETURNING *",
        ["article-1", status, status === "archived"],
      );
    },
  );
});

describe("MemoryRepository", () => {
  it("按 source + externalId 实现上传幂等", async () => {
    const repository = new MemoryRepository();
    const input = { title: "测试文章", content: "<p>正文</p>", contentFormat: "html" as const, source: "feed", externalId: "a-1" };
    const first = await repository.createOrGet(input);
    const second = await repository.createOrGet(input);
    expect(first.created).toBe(true);
    expect(second.created).toBe(false);
    expect(second.article.id).toBe(first.article.id);
  });

  it("同一文章同一动作复用进行中的操作，并原子区分新建与复用", async () => {
    const repository = new MemoryRepository();
    const { article } = await repository.createOrGet({ title: "文章", content: "<p>正文</p>", contentFormat: "html" });
    const [first, second] = await Promise.all([
      repository.createOrGetPendingOperation(article.id, "draft"),
      repository.createOrGetPendingOperation(article.id, "draft"),
    ]);
    expect(second.operation.id).toBe(first.operation.id);
    expect([first.created, second.created].filter(Boolean)).toHaveLength(1);
    const reused = await repository.createOperation(article.id, "draft");
    expect(reused.id).toBe(first.operation.id);
  });

  it("AI 只读取已确认发布文章并支持游标", async () => {
    const repository = new MemoryRepository();
    const first = await repository.createOrGet({ title: "已发布", content: "<p>正文</p>", contentFormat: "html" });
    const second = await repository.createOrGet({ title: "第二篇已发布", content: "<p>正文 2</p>", contentFormat: "html" });
    const draft = await repository.createOrGet({ title: "草稿", content: "<p>草稿</p>", contentFormat: "html" });
    await repository.confirmPublish(first.article.id, "wechat-publish-1", "2026-08-22T00:00:00.000Z");
    await repository.confirmPublish(second.article.id, "wechat-publish-2", "2026-08-23T00:00:00.000Z");
    const page = await repository.listAiArticles({ limit: 1 });
    expect(page.items.map((item) => item.id)).toEqual([second.article.id]);
    expect(page.hasMore).toBe(true);
    const nextPage = await repository.listAiArticles({ limit: 1, cursor: page.nextCursor });
    expect(nextPage.items.map((item) => item.id)).toEqual([first.article.id]);
    expect(nextPage.hasMore).toBe(false);
    expect(await repository.getAiArticle(draft.article.id)).toBeUndefined();
  });

  it("保存内容画像并生成稳定正文指纹", async () => {
    const repository = new MemoryRepository();
    const first = await repository.createOrGet({ title: "画像文章", content: "<p>正文</p>", contentFormat: "html", summary: "核心梗概", outline: ["背景", "结论"], topics: ["内容"], keywords: ["AI"] });
    const second = await repository.createOrGet({ title: "同正文", content: "<div>正文</div>", contentFormat: "html" });
    expect(first.article.summary).toBe("核心梗概");
    expect(first.article.outline).toEqual(["背景", "结论"]);
    expect(first.article.contentHash).toBe(second.article.contentHash);
  });
  it("可以为已有文章补充封面图片", async () => {
    const repository = new MemoryRepository();
    const { article } = await repository.createOrGet({ title: "待发布文章", content: "<p>正文</p>", contentFormat: "html" });
    const updated = await repository.updateMedia(article.id, "https://example.com/cover.jpg", ["https://example.com/cover.jpg"]);
    expect(updated?.coverUrl).toBe("https://example.com/cover.jpg");
    expect(updated?.images).toEqual(["https://example.com/cover.jpg"]);
  });

  it("deleteWechatDraft 校验最新草稿、并发互斥且不覆盖后写归档状态", async () => {
    const repository = new MemoryRepository();
    const { article } = await repository.createOrGet({ title: "并发测试", content: "<p>正文</p>", contentFormat: "html" });
    const opA = await repository.createOperation(article.id, "draft");
    await repository.completeOperation(opA.id, "succeeded", { externalId: "media-a" });
    await new Promise((resolve) => setTimeout(resolve, 10));
    const opB = await repository.createOperation(article.id, "draft");
    await repository.completeOperation(opB.id, "succeeded", { externalId: "media-b" });
    await repository.updateStatus(article.id, "draft_ready");

    // 旧稿 A 被拒绝
    const remoteCalls: string[] = [];
    const oldResult = await repository.deleteWechatDraft(article.id, opA.id, async (id) => { remoteCalls.push(id); });
    expect(oldResult.status).toBe("conflict");
    expect(remoteCalls).toEqual([]);

    // 并发两次删除 B + 归档竞争：仅一次外呼，另一次冲突，后写归档不被覆盖
    let releaseRemote!: () => void;
    const remoteGate = new Promise<void>((resolve) => { releaseRemote = resolve; });
    const firstDelete = repository.deleteWechatDraft(article.id, opB.id, async (id) => {
      remoteCalls.push(id);
      await remoteGate;
    });
    const secondDelete = repository.deleteWechatDraft(article.id, opB.id, async (id) => {
      remoteCalls.push(id);
    });
    const archiveDuringDelete = repository.updateStatus(article.id, "archived");
    expect((await secondDelete).status).toBe("conflict");
    releaseRemote();
    expect((await firstDelete).status).toBe("deleted");
    expect((await archiveDuringDelete)?.status).toBe("archived");
    expect((await repository.get(article.id))?.status).toBe("archived");
    expect(remoteCalls).toEqual(["media-b"]);
    // 历史创建任务记录保持原值
    expect((await repository.getOperation(opA.id))?.externalId).toBe("media-a");
    expect((await repository.getOperation(opB.id))?.externalId).toBe("media-b");
  });

  it("deleteWechatDraft 在最新成功稿缺失 externalId 或时间并列时拒绝，不回退旧稿", async () => {
    const repository = new MemoryRepository();
    const { article } = await repository.createOrGet({ title: "无ID新稿", content: "<p>正文</p>", contentFormat: "html" });
    const opA = await repository.createOperation(article.id, "draft");
    await repository.completeOperation(opA.id, "succeeded", { externalId: "media-a" });
    await new Promise((resolve) => setTimeout(resolve, 10));
    const opB = await repository.createOperation(article.id, "draft");
    await repository.completeOperation(opB.id, "succeeded", { externalId: undefined });
    await repository.updateStatus(article.id, "draft_ready");

    const remote = vi.fn();
    expect((await repository.deleteWechatDraft(article.id, opA.id, remote)).status).toBe("conflict");
    expect(remote).not.toHaveBeenCalled();

    // 并列 completedAt 拒绝
    const { article: tiedArticle } = await repository.createOrGet({ title: "并列稿", content: "<p>正文</p>", contentFormat: "html" });
    const op1 = await repository.createOperation(tiedArticle.id, "draft");
    await repository.completeOperation(op1.id, "succeeded", { externalId: "m-1" });
    const op2 = await repository.createOperation(tiedArticle.id, "draft");
    await repository.completeOperation(op2.id, "succeeded", { externalId: "m-2" });
    const opsMap = (repository as unknown as { operations: Map<string, { completedAt?: string }> }).operations;
    const sameTs = "2026-12-17T08:00:00.000Z";
    opsMap.get(op1.id)!.completedAt = sameTs;
    opsMap.get(op2.id)!.completedAt = sameTs;
    await repository.updateStatus(tiedArticle.id, "draft_ready");
    expect((await repository.deleteWechatDraft(tiedArticle.id, op2.id, remote)).status).toBe("conflict");
    expect(remote).not.toHaveBeenCalled();
  });
});

describe("PgRepository.createOrGetPendingOperation", () => {
  beforeEach(() => {
    poolQuery.mockReset().mockResolvedValue({ rows: [] });
  });

  it("通过部分唯一索引原子区分新建与复用 pending 任务", async () => {
    const op = {
      id: "op-1", articleId: "art-1", provider: "wechat", action: "draft",
      status: "pending", createdAt: "2026-12-17T08:00:00.000Z",
    };
    poolQuery
      .mockResolvedValueOnce({ rows: [] }) // SELECT 1
      .mockResolvedValueOnce({ rows: [op] }) // 首次 INSERT RETURNING -> 新建
      .mockResolvedValueOnce({ rows: [] }) // 二次 INSERT DO NOTHING -> 冲突
      .mockResolvedValueOnce({ rows: [op] }); // 二次 SELECT -> 复用
    const repo = new PgRepository("postgresql://mock-only");

    const first = await repo.createOrGetPendingOperation("art-1", "draft");
    const second = await repo.createOrGetPendingOperation("art-1", "draft");

    expect(first).toEqual({ operation: op, created: true });
    expect(second).toEqual({ operation: op, created: false });
    expect(poolQuery.mock.calls[3][0]).toContain("provider = 'wechat'");
    expect(poolQuery.mock.calls[3][1]).toEqual(["art-1", "draft"]);
  });
});

describe("PgRepository.deleteWechatDraft", () => {
  const now = new Date("2026-12-17T08:00:00.000Z");
  const sampleRow = {
    id: "art-1", external_id: null, source: null, title: "标题", content: "<p>正文</p>",
    content_format: "html" as const, author: null, digest: null, cover_url: null,
    images: [], metadata: {}, summary: null, outline: [], topics: [], keywords: [],
    content_hash: "hash", status: "draft_ready" as const, created_at: now, updated_at: now,
    archived_at: null, published_at: null, wechat_publish_id: null, publish_confirmed: false,
    strategy_id: null, series_id: null, brief_id: null, cover_asset_id: null,
  };

  beforeEach(() => {
    poolQuery.mockReset().mockResolvedValue({ rows: [] });
    poolConnect.mockReset();
  });

  it("同连接开启事务、FOR UPDATE NOWAIT 锁行、校验并提交后释放连接", async () => {
    const clientQuery = vi.fn()
      .mockResolvedValueOnce({ rows: [] }) // BEGIN
      .mockResolvedValueOnce({ rows: [sampleRow] }) // SELECT ... FOR UPDATE NOWAIT
      .mockResolvedValueOnce({ rows: [{ id: "op-b", articleId: "art-1", provider: "wechat", action: "draft", status: "succeeded", externalId: "media-b", createdAt: now, completedAt: now }] })
      .mockResolvedValueOnce({ rows: [{ id: "op-b", externalId: "media-b", completedAt: now, completedAtText: "2026-12-17 08:00:00.200+00" }, { id: "op-a", externalId: "media-a", completedAt: new Date("2026-12-17T07:59:00.000Z"), completedAtText: "2026-12-17 07:59:00.000+00" }] })
      .mockResolvedValueOnce({ rows: [] }) // pending check
      .mockResolvedValueOnce({ rowCount: 1, rows: [{ ...sampleRow, status: "uploaded" }] }) // conditional UPDATE
      .mockResolvedValueOnce({ rows: [] }); // COMMIT
    const release = vi.fn();
    poolConnect.mockResolvedValue({ query: clientQuery, release });

    const repo = new PgRepository("postgresql://mock-only");
    const remote = vi.fn().mockResolvedValue(undefined);
    const result = await repo.deleteWechatDraft("art-1", "op-b", remote);

    expect(result.status).toBe("deleted");
    expect(remote).toHaveBeenCalledTimes(1);
    expect(remote).toHaveBeenCalledWith("media-b");
    expect(clientQuery.mock.calls[0][0]).toBe("BEGIN");
    expect(clientQuery.mock.calls[1]).toEqual(["SELECT * FROM articles WHERE id = $1 FOR UPDATE NOWAIT", ["art-1"]]);
    expect(clientQuery.mock.calls[2][1]).toEqual(["op-b", "art-1"]);
    expect(clientQuery.mock.calls[5][0]).toContain("WHERE id = $1 AND status = 'draft_ready'");
    expect(clientQuery.mock.calls[6][0]).toBe("COMMIT");
    expect(release).toHaveBeenCalledTimes(1);
  });

  it("55P03 行锁冲突映射为 conflict，回滚并释放连接且不调远端", async () => {
    const clientQuery = vi.fn()
      .mockResolvedValueOnce({ rows: [] }) // BEGIN
      .mockRejectedValueOnce(Object.assign(new Error("could not obtain lock"), { code: "55P03" }))
      .mockResolvedValueOnce({ rows: [] }); // ROLLBACK
    const release = vi.fn();
    poolConnect.mockResolvedValue({ query: clientQuery, release });

    const repo = new PgRepository("postgresql://mock-only");
    const remote = vi.fn();
    const result = await repo.deleteWechatDraft("art-1", "op-b", remote);

    expect(result.status).toBe("conflict");
    expect(remote).not.toHaveBeenCalled();
    expect(clientQuery.mock.calls.at(-1)?.[0]).toBe("ROLLBACK");
    expect(release).toHaveBeenCalledTimes(1);
  });

  it("远端成功但本地 COMMIT 失败时返回 unconfirmed 并释放连接", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const clientQuery = vi.fn()
      .mockResolvedValueOnce({ rows: [] }) // BEGIN
      .mockResolvedValueOnce({ rows: [sampleRow] })
      .mockResolvedValueOnce({ rows: [{ id: "op-b", articleId: "art-1", provider: "wechat", action: "draft", status: "succeeded", externalId: "media-b", createdAt: now, completedAt: now }] })
      .mockResolvedValueOnce({ rows: [{ id: "op-b", externalId: "media-b", completedAt: now, completedAtText: "2026-12-17 08:00:00.200+00" }] })
      .mockResolvedValueOnce({ rows: [] })
      .mockResolvedValueOnce({ rowCount: 1, rows: [{ ...sampleRow, status: "uploaded" }] })
      .mockRejectedValueOnce(Object.assign(new Error("connection lost"), { code: "57P01" })) // COMMIT 失败
      .mockResolvedValueOnce({ rows: [] }); // ROLLBACK
    const release = vi.fn();
    poolConnect.mockResolvedValue({ query: clientQuery, release });

    const repo = new PgRepository("postgresql://mock-only");
    const remote = vi.fn().mockResolvedValue(undefined);
    const result = await repo.deleteWechatDraft("art-1", "op-b", remote);

    expect(result.status).toBe("unconfirmed");
    expect(remote).toHaveBeenCalledTimes(1);
    expect(release).toHaveBeenCalledTimes(1);
    errorSpy.mockRestore();
  });
});
