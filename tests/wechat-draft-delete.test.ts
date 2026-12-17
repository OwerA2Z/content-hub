import { afterEach, describe, expect, it, vi } from "vitest";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { randomUUID } from "node:crypto";
import { app } from "../src/server/app";
import { config } from "../src/server/config";
import { repository } from "../src/server/db/repository";
import { tokenStore } from "../src/server/tokens";
import { wechatProvider } from "../src/server/channels/wechat";
import { wechatSettings } from "../src/server/wechat-settings";
import { mediaError } from "../src/server/media-storage";

let appServer: Server | undefined;
let wechatServer: Server | undefined;
const originalWechatBaseUrl = config.WECHAT_API_BASE_URL;

afterEach(async () => {
  config.WECHAT_API_BASE_URL = originalWechatBaseUrl;
  vi.restoreAllMocks();
  if (appServer) {
    await new Promise<void>((resolve) => appServer!.close(() => resolve()));
    appServer = undefined;
  }
  if (wechatServer) {
    await new Promise<void>((resolve) => wechatServer!.close(() => resolve()));
    wechatServer = undefined;
  }
});

async function startApp() {
  appServer = createServer(app);
  await new Promise<void>((resolve) => appServer!.listen(0, "127.0.0.1", resolve));
  const addr = appServer.address();
  if (!addr || typeof addr === "string") throw new Error("应用测试服务未监听");
  return `http://127.0.0.1:${addr.port}`;
}

interface WechatMockCall {
  path: string;
  query: string;
  body: unknown;
}

async function startWechatStub(
  onDelete: (mediaId: string, req: IncomingMessage, res: ServerResponse) => void | Promise<void>,
) {
  const calls: WechatMockCall[] = [];
  wechatServer = createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (chunk: Buffer) => chunks.push(chunk));
    req.on("end", () => {
      const url = new URL(req.url ?? "/", "http://127.0.0.1");
      const raw = Buffer.concat(chunks).toString("utf8");
      let parsed: unknown;
      try { parsed = raw ? JSON.parse(raw) : undefined; } catch { parsed = raw; }
      calls.push({ path: url.pathname, query: url.search, body: parsed });
      if (url.pathname === "/cgi-bin/token") {
        res.writeHead(200, { "content-type": "application/json" });
        res.end(JSON.stringify({ access_token: "stub-access-token-secret", expires_in: 7200 }));
        return;
      }
      if (url.pathname === "/cgi-bin/draft/delete") {
        const mediaId = parsed && typeof parsed === "object" && "media_id" in parsed ? String((parsed as { media_id: unknown }).media_id) : "";
        void Promise.resolve(onDelete(mediaId, req, res));
        return;
      }
      res.writeHead(404, { "content-type": "application/json" });
      res.end(JSON.stringify({ errcode: 404, errmsg: "not found" }));
    });
  });
  await new Promise<void>((resolve) => wechatServer!.listen(0, "127.0.0.1", resolve));
  const addr = wechatServer.address();
  if (!addr || typeof addr === "string") throw new Error("微信替身未监听");
  config.WECHAT_API_BASE_URL = `http://127.0.0.1:${addr.port}`;
  return {
    calls,
    deleteCalls: () => calls.filter((item) => item.path === "/cgi-bin/draft/delete"),
  };
}

async function createArticleWithDrafts(mediaIds: string[]) {
  const { article } = await repository.createOrGet({
    title: `草稿删除测试-${Date.now()}`,
    content: "<p>保留的正文内容</p>",
    contentFormat: "html",
    coverUrl: "https://example.com/cover.png",
    images: ["https://example.com/cover.png"],
  });
  const opIds: string[] = [];
  for (const mediaId of mediaIds) {
    const op = await repository.createOperation(article.id, "draft");
    await repository.completeOperation(op.id, "succeeded", { externalId: mediaId });
    opIds.push(op.id);
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  await repository.updateStatus(article.id, "draft_ready");
  return { article, opIds };
}

describe("DELETE /api/v1/articles/:id/wechat/drafts/:operationId", () => {
  it("用例 2：拒绝缺失、裸值、错权、已撤销、默认静态 Token 与管理员 Cookie，静态显式加权后通过", async () => {
    const url = await startApp();
    const stub = await startWechatStub((_mediaId, _req, res) => {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ errcode: 0, errmsg: "ok" }));
    });
    vi.spyOn(wechatSettings, "credentials").mockResolvedValue({ appId: "wx1111111111111111", appSecret: "app-secret-value-123" });

    // 获取管理员 Cookie（若已初始化则登录）
    const init = await fetch(`${url}/api/v1/setup/initialize`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ username: "draft-admin", password: "test-admin-password" }),
    });
    const cookie = init.status === 201
      ? init.headers.get("set-cookie")!.split(";")[0]
      : (await fetch(`${url}/api/v1/auth/login`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ username: "draft-admin", password: "test-admin-password" }),
        })).headers.get("set-cookie")!.split(";")[0];

    const { article, opIds } = await createArticleWithDrafts(["media-auth-1"]);
    const target = `${url}/api/v1/articles/${article.id}/wechat/drafts/${opIds[0]}`;

    const draftOnly = await tokenStore.create("仅建稿", ["wechat:draft"]);
    const publishOnly = await tokenStore.create("仅发布", ["wechat:publish"]);
    const revokedToken = await tokenStore.create("已撤销删稿", ["wechat:draft_delete"]);
    await tokenStore.revoke(revokedToken.info.id);
    const downgraded = await tokenStore.create("撤权删稿", ["wechat:draft_delete"]);
    await tokenStore.updateScopes(downgraded.info.id, ["articles:read"]);
    const validDelete = await tokenStore.create("裸值测试", ["wechat:draft_delete"]);

    const deniedHeaders: Array<Record<string, string>> = [
      {}, // 缺失
      { authorization: validDelete.secret }, // 裸值无 Bearer 前缀
      { authorization: "Bearer invalid-token-secret" }, // 错误 Token
      { authorization: `Bearer ${revokedToken.secret}` }, // 已撤销
      { authorization: `Bearer ${draftOnly.secret}` }, // 仅创建
      { authorization: `Bearer ${publishOnly.secret}` }, // 仅发布
      { authorization: `Bearer ${downgraded.secret}` }, // 撤掉删除权
      { authorization: `Bearer ${config.API_TOKEN}` }, // 默认静态 Token
      { cookie }, // 仅管理员 Cookie
      { cookie, authorization: `Bearer ${draftOnly.secret}` }, // 无权 Token + 有效管理员 Cookie
    ];

    for (const headers of deniedHeaders) {
      const response = await fetch(target, { method: "DELETE", headers });
      expect(response.status).toBe(401);
      expect(await response.json()).toEqual({
        error: { code: "INSUFFICIENT_SCOPE", message: "需要权限：wechat:draft_delete" },
      });
    }
    expect(stub.deleteCalls()).toHaveLength(0);
    expect((await repository.get(article.id))?.status).toBe("draft_ready");

    // 验证静态配置显式加入 wechat:draft_delete 后通过鉴权
    const originalEnvScopes = process.env.API_TOKEN_SCOPES;
    process.env.API_TOKEN_SCOPES = "articles:read,wechat:draft_delete";
    vi.resetModules();
    try {
      const { requireScopes } = await import("../src/server/http/middleware");
      let passed = false;
      const middleware = requireScopes(["wechat:draft_delete"]);
      await middleware(
        { header: (name: string) => name.toLowerCase() === "authorization" ? `Bearer ${config.API_TOKEN}` : undefined } as never,
        { locals: {}, status: () => ({ json: () => undefined }) } as never,
        () => { passed = true; },
      );
      expect(passed).toBe(true);
    } finally {
      if (originalEnvScopes === undefined) delete process.env.API_TOKEN_SCOPES;
      else process.env.API_TOKEN_SCOPES = originalEnvScopes;
      vi.resetModules();
    }
  });

  it("用例 3：连续建 A、B 两稿，凭仅删稿 Token 删除 B，文章回退 uploaded 且保留正文、素材与历史，并允许再建稿", async () => {
    const url = await startApp();
    const deletedMediaIds: string[] = [];
    const stub = await startWechatStub((mediaId, _req, res) => {
      deletedMediaIds.push(mediaId);
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ errcode: 0, errmsg: "ok" }));
    });
    vi.spyOn(wechatSettings, "credentials").mockResolvedValue({ appId: "wx2222222222222222", appSecret: "app-secret-value-222" });

    const { article, opIds } = await createArticleWithDrafts(["media-A", "media-B"]);
    const [opA, opB] = opIds;
    const deleteToken = await tokenStore.create("仅删除草稿", ["wechat:draft_delete"]);
    const readToken = await tokenStore.create("独立只读", ["articles:read"]);
    const auditSpy = vi.spyOn(repository, "recordAudit");

    const response = await fetch(`${url}/api/v1/articles/${article.id}/wechat/drafts/${opB}`, {
      method: "DELETE",
      headers: { authorization: `Bearer ${deleteToken.secret}` },
    });
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ data: { deleted: true } });
    expect(deletedMediaIds).toEqual(["media-B"]);
    expect(stub.deleteCalls()).toHaveLength(1);
    expect(auditSpy).toHaveBeenCalledWith(expect.objectContaining({
      action: "wechat.draft.delete",
      actorType: "api",
      articleId: article.id,
      operationId: opB,
      success: true,
    }));

    // 独立读权限回查文章状态、正文、素材与历史创建任务
    const articleRes = await fetch(`${url}/api/v1/articles/${article.id}`, {
      headers: { authorization: `Bearer ${readToken.secret}` },
    });
    expect(articleRes.status).toBe(200);
    const articleBody = await articleRes.json() as { data: { status: string; content: string; coverUrl: string } };
    expect(articleBody.data.status).toBe("uploaded");
    expect(articleBody.data.content).toBe("<p>保留的正文内容</p>");
    expect(articleBody.data.coverUrl).toBe("https://example.com/cover.png");
    expect((await repository.getOperation(opA))?.externalId).toBe("media-A");
    expect((await repository.getOperation(opB))?.externalId).toBe("media-B");

    // 删除后允许再次创建新草稿 C
    const opC = await repository.createOperation(article.id, "draft");
    await repository.completeOperation(opC.id, "succeeded", { externalId: "media-C" });
    await repository.updateStatus(article.id, "draft_ready");
    expect((await repository.get(article.id))?.status).toBe("draft_ready");
  });

  it("用例 4：防误删完整矩阵（400/404/409）且全部不调用微信", async () => {
    const url = await startApp();
    const stub = await startWechatStub((_mediaId, _req, res) => {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ errcode: 0, errmsg: "ok" }));
    });
    vi.spyOn(wechatSettings, "credentials").mockResolvedValue({ appId: "wx3333333333333333", appSecret: "app-secret-value-333" });

    const deleteToken = await tokenStore.create("防误删", ["wechat:draft_delete"]);
    const headers = { authorization: `Bearer ${deleteToken.secret}` };

    // 400 非法 UUID
    for (const [artId, opId] of [["not-a-uuid", randomUUID()], [randomUUID(), "bad-op-id"]]) {
      const res = await fetch(`${url}/api/v1/articles/${artId}/wechat/drafts/${opId}`, { method: "DELETE", headers });
      expect(res.status).toBe(400);
      expect((await res.json()).error.code).toBe("INVALID_DRAFT_TARGET");
    }

    // 404：未知文章、其他文章任务、无草稿记录、非成功草稿、publish 任务
    const { article: art1, opIds: [opA, opB] } = await createArticleWithDrafts(["m-a", "m-b"]);
    const { article: art2, opIds: [art2Op] } = await createArticleWithDrafts(["m-2"]);
    const failedOp = await repository.createOperation(art2.id, "draft");
    await repository.completeOperation(failedOp.id, "failed", { errorMessage: "失败" });
    const pendingDraftOp = await repository.createOperation(art2.id, "draft");
    const pubOp = await repository.createOperation(art2.id, "publish");
    await repository.completeOperation(pubOp.id, "succeeded", { externalId: "pub-1" });

    for (const [artId, opId] of [
      [randomUUID(), opB], // 未知文章
      [art1.id, art2Op], // 错配其他文章任务
      [art1.id, randomUUID()], // 无草稿记录
      [art2.id, failedOp.id], // 失败草稿任务
      [art2.id, pendingDraftOp.id], // 进行中草稿任务
      [art2.id, pubOp.id], // publish 任务
    ]) {
      const res = await fetch(`${url}/api/v1/articles/${artId}/wechat/drafts/${opId}`, { method: "DELETE", headers });
      expect(res.status).toBe(404);
      expect((await res.json()).error.code).toBe("DRAFT_NOT_FOUND");
    }

    // 409：B 有效时传 A
    const oldDraftRes = await fetch(`${url}/api/v1/articles/${art1.id}/wechat/drafts/${opA}`, { method: "DELETE", headers });
    expect(oldDraftRes.status).toBe(409);
    expect((await oldDraftRes.json()).error.code).toBe("DRAFT_CONFLICT");

    // 409：各种文章非法状态 + 在途任务
    const invalidStatuses = ["published", "publish_pending", "archived", "sync_failed", "uploaded"] as const;
    for (const status of invalidStatuses) {
      const { article, opIds: [opId] } = await createArticleWithDrafts([`media-${status}`]);
      await repository.updateStatus(article.id, status);
      const res = await fetch(`${url}/api/v1/articles/${article.id}/wechat/drafts/${opId}`, { method: "DELETE", headers });
      expect(res.status).toBe(409);
      expect((await res.json()).error.code).toBe("DRAFT_CONFLICT");
    }

    // 409：已确认发布但状态被覆盖回 draft_ready
    const { article: pubOverwritten, opIds: [pubOverOp] } = await createArticleWithDrafts(["media-pub-over"]);
    await repository.confirmPublish(pubOverwritten.id, "wechat-pub-123", new Date().toISOString());
    await repository.updateStatus(pubOverwritten.id, "draft_ready");
    const pubOverRes = await fetch(`${url}/api/v1/articles/${pubOverwritten.id}/wechat/drafts/${pubOverOp}`, { method: "DELETE", headers });
    expect(pubOverRes.status).toBe(409);
    expect((await pubOverRes.json()).error.code).toBe("DRAFT_CONFLICT");

    // 409：存在同文章微信在途任务
    const { article: withPending, opIds: [withPendingOp] } = await createArticleWithDrafts(["media-with-pending"]);
    await repository.createOperation(withPending.id, "publish");
    const pendingRes = await fetch(`${url}/api/v1/articles/${withPending.id}/wechat/drafts/${withPendingOp}`, { method: "DELETE", headers });
    expect(pendingRes.status).toBe(409);
    expect((await pendingRes.json()).error.code).toBe("DRAFT_CONFLICT");

    expect(stub.deleteCalls()).toHaveLength(0);
  });

  it("用例 5：并发删除仅一次外呼、重放与新建 C 后重放旧 B 均返回 409，与归档竞争不覆盖后写状态", async () => {
    const url = await startApp();
    let releaseFirst!: () => void;
    const gate = new Promise<void>((resolve) => { releaseFirst = resolve; });
    const stub = await startWechatStub(async (_mediaId, _req, res) => {
      await gate;
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ errcode: 0, errmsg: "ok" }));
    });
    vi.spyOn(wechatSettings, "credentials").mockResolvedValue({ appId: "wx4444444444444444", appSecret: "app-secret-value-444" });

    const { article, opIds: [opB] } = await createArticleWithDrafts(["media-concurrent-B"]);
    const deleteToken = await tokenStore.create("并发删稿", ["wechat:draft_delete"]);
    const archiveToken = await tokenStore.create("归档权限", ["articles:archive"]);
    const headers = { authorization: `Bearer ${deleteToken.secret}` };

    const req1 = fetch(`${url}/api/v1/articles/${article.id}/wechat/drafts/${opB}`, { method: "DELETE", headers });
    await new Promise((resolve) => setTimeout(resolve, 30));
    const req2 = fetch(`${url}/api/v1/articles/${article.id}/wechat/drafts/${opB}`, { method: "DELETE", headers });
    const archiveReq = fetch(`${url}/api/v1/articles/${article.id}/archive`, {
      method: "POST",
      headers: { authorization: `Bearer ${archiveToken.secret}` },
    });

    const res2 = await req2;
    expect(res2.status).toBe(409);
    expect((await res2.json()).error.code).toBe("DRAFT_CONFLICT");

    releaseFirst();
    const [res1, archiveRes] = await Promise.all([req1, archiveReq]);
    expect(res1.status).toBe(200);
    expect(archiveRes.status).toBe(200);
    expect(stub.deleteCalls()).toHaveLength(1);
    expect((await repository.get(article.id))?.status).toBe("archived");

    // 恢复为新草稿 C 后重放 B，应返回 409 且不影响 C
    const { article: replayArt, opIds: [replayOpB] } = await createArticleWithDrafts(["media-replay-B"]);
    const firstReplay = await fetch(`${url}/api/v1/articles/${replayArt.id}/wechat/drafts/${replayOpB}`, { method: "DELETE", headers });
    expect(firstReplay.status).toBe(200);
    // 成功后直接重放 B -> 409
    const secondReplay = await fetch(`${url}/api/v1/articles/${replayArt.id}/wechat/drafts/${replayOpB}`, { method: "DELETE", headers });
    expect(secondReplay.status).toBe(409);
    // 新建 C 后重放旧 B -> 409 且 C 不受影响
    await new Promise((resolve) => setTimeout(resolve, 10));
    const opC = await repository.createOperation(replayArt.id, "draft");
    await repository.completeOperation(opC.id, "succeeded", { externalId: "media-replay-C" });
    await repository.updateStatus(replayArt.id, "draft_ready");
    const replayAfterC = await fetch(`${url}/api/v1/articles/${replayArt.id}/wechat/drafts/${replayOpB}`, { method: "DELETE", headers });
    expect(replayAfterC.status).toBe(409);
    expect((await repository.get(replayArt.id))?.status).toBe("draft_ready");
    expect(stub.deleteCalls()).toHaveLength(2);
  });

  it("用例 6：失败保护（无凭证、配置不可读、微信非零码、缺 errcode、超时、本地提交失败）且响应与日志脱敏，审计失败不翻转结果", async () => {
    const url = await startApp();
    let mode: "ok" | "wechat_err" | "missing_errcode" | "invalid_json" = "wechat_err";
    const stub = await startWechatStub((_mediaId, _req, res) => {
      if (mode === "wechat_err") {
        res.writeHead(200, { "content-type": "application/json" });
        res.end(JSON.stringify({ errcode: 40007, errmsg: "raw-secret-errmsg-do-not-leak" }));
        return;
      }
      if (mode === "missing_errcode") {
        res.writeHead(200, { "content-type": "application/json" });
        res.end(JSON.stringify({ errmsg: "ok" }));
        return;
      }
      if (mode === "invalid_json") {
        res.writeHead(502, { "content-type": "text/plain" });
        res.end("bad gateway");
        return;
      }
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ errcode: 0, errmsg: "ok" }));
    });

    const deleteToken = await tokenStore.create("失败保护", ["wechat:draft_delete"]);
    const headers = { authorization: `Bearer ${deleteToken.secret}` };
    const { article, opIds: [opId] } = await createArticleWithDrafts(["media-fail-1"]);
    const target = `${url}/api/v1/articles/${article.id}/wechat/drafts/${opId}`;
    const errorLogs: string[] = [];
    const errorSpy = vi.spyOn(console, "error").mockImplementation((...args) => {
      errorLogs.push(args.map((arg) => String(arg)).join(" "));
    });

    // 1. 无凭证 -> 403 CHANNEL_CAPABILITY_UNAVAILABLE
    const credSpy = vi.spyOn(wechatSettings, "credentials").mockResolvedValue({ appId: "", appSecret: "" });
    const noCredRes = await fetch(target, { method: "DELETE", headers });
    expect(noCredRes.status).toBe(403);
    expect((await noCredRes.json()).error.code).toBe("CHANNEL_CAPABILITY_UNAVAILABLE");
    expect(stub.deleteCalls()).toHaveLength(0);
    expect((await repository.get(article.id))?.status).toBe("draft_ready");

    // 2. 配置不可解密 -> 503 WECHAT_CONFIG_UNAVAILABLE
    credSpy.mockRejectedValueOnce(mediaError(503, "WECHAT_CONFIG_UNREADABLE", "无法解密"));
    const unreadableRes = await fetch(target, { method: "DELETE", headers });
    expect(unreadableRes.status).toBe(503);
    expect((await unreadableRes.json()).error.code).toBe("WECHAT_CONFIG_UNAVAILABLE");
    expect(stub.deleteCalls()).toHaveLength(0);

    // 3. 微信非零码 -> 502 WECHAT_DRAFT_DELETE_FAILED，不泄露 errmsg/secret/access_token
    credSpy.mockResolvedValue({ appId: "wx5555555555555555", appSecret: "super-secret-do-not-leak" });
    mode = "wechat_err";
    const errRes = await fetch(target, { method: "DELETE", headers });
    expect(errRes.status).toBe(502);
    const errText = await errRes.text();
    const errJson = JSON.parse(errText) as { error: { code: string; message: string; details?: { errcode?: number } } };
    expect(errJson.error.code).toBe("WECHAT_DRAFT_DELETE_FAILED");
    expect(errJson.error.details?.errcode).toBe(40007);
    expect(errText).not.toContain("raw-secret-errmsg-do-not-leak");
    expect(errText).not.toContain("super-secret-do-not-leak");
    expect(errText).not.toContain("stub-access-token-secret");
    expect((await repository.get(article.id))?.status).toBe("draft_ready");

    // 4. 缺 errcode -> 503 DRAFT_DELETE_UNCONFIRMED
    mode = "missing_errcode";
    const missingCodeRes = await fetch(target, { method: "DELETE", headers });
    expect(missingCodeRes.status).toBe(503);
    expect((await missingCodeRes.json()).error.code).toBe("DRAFT_DELETE_UNCONFIRMED");
    expect((await repository.get(article.id))?.status).toBe("draft_ready");

    // 5. 超时/非 JSON -> 503 DRAFT_DELETE_UNCONFIRMED
    mode = "invalid_json";
    const badGwRes = await fetch(target, { method: "DELETE", headers });
    expect(badGwRes.status).toBe(503);
    expect((await badGwRes.json()).error.code).toBe("DRAFT_DELETE_UNCONFIRMED");
    expect((await repository.get(article.id))?.status).toBe("draft_ready");

    // 6. 模拟远端成功但本地提交未确认 -> 503 DRAFT_DELETE_UNCONFIRMED，不得返回 200
    const repoSpy = vi.spyOn(repository, "deleteWechatDraft").mockResolvedValueOnce({
      status: "unconfirmed",
      reason: "微信草稿删除已收到远端确认，但本地状态提交未确认，请先核对微信草稿箱与本地文章状态，请勿自动重试",
    });
    const unconfirmedRes = await fetch(target, { method: "DELETE", headers });
    expect(unconfirmedRes.status).toBe(503);
    expect((await unconfirmedRes.json()).error.code).toBe("DRAFT_DELETE_UNCONFIRMED");
    repoSpy.mockRestore();

    // 7. 审计写入失败不翻转删除成功结果
    mode = "ok";
    vi.spyOn(repository, "recordAudit").mockRejectedValueOnce(new Error("audit down access_token=leaked-tok"));
    const okRes = await fetch(target, { method: "DELETE", headers });
    expect(okRes.status).toBe(200);
    expect(await okRes.json()).toEqual({ data: { deleted: true } });
    expect((await repository.get(article.id))?.status).toBe("uploaded");

    // 核对全部日志脱敏，无密钥、原始 errmsg 或未脱敏 access_token
    const joinedLogs = errorLogs.join("\n");
    expect(joinedLogs).not.toContain("raw-secret-errmsg-do-not-leak");
    expect(joinedLogs).not.toContain("super-secret-do-not-leak");
    expect(joinedLogs).not.toContain("stub-access-token-secret");
    expect(joinedLogs).not.toContain("leaked-tok");
    errorSpy.mockRestore();
  });

  it("回归 P1：可控延迟双提交建稿只外呼一次、在途拒删、完成后删除再重放 409 且不再外呼；发布与重试双提交亦不重复派发", async () => {
    const url = await startApp();
    const deletedMediaIds: string[] = [];
    const stub = await startWechatStub((mediaId, _req, res) => {
      deletedMediaIds.push(mediaId);
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ errcode: 0, errmsg: "ok" }));
    });
    vi.spyOn(wechatSettings, "credentials").mockResolvedValue({ appId: "wx6666666666666666", appSecret: "app-secret-value-666" });

    // 先准备已有历史草稿 A 的文章
    const { article, opIds: [opA] } = await createArticleWithDrafts(["media-prev-A"]);
    const draftToken = await tokenStore.create("双提交建稿", ["wechat:draft"]);
    const deleteToken = await tokenStore.create("双提交删稿", ["wechat:draft_delete"]);
    const publishToken = await tokenStore.create("双提交发布", ["wechat:publish"]);

    // 1. 建稿可控延迟双提交：返回同一 operationId，但仅外呼一次 createDraft
    let releaseDraft!: () => void;
    const draftGate = new Promise<void>((resolve) => { releaseDraft = resolve; });
    const createDraftSpy = vi.spyOn(wechatProvider, "createDraft").mockImplementation(async () => {
      await draftGate;
      return { externalId: "media-double-B" };
    });

    const [draftRes1, draftRes2] = await Promise.all([
      fetch(`${url}/api/v1/articles/${article.id}/wechat/draft`, {
        method: "POST",
        headers: { authorization: `Bearer ${draftToken.secret}`, "content-type": "application/json" },
        body: JSON.stringify({}),
      }),
      fetch(`${url}/api/v1/articles/${article.id}/wechat/draft`, {
        method: "POST",
        headers: { authorization: `Bearer ${draftToken.secret}`, "content-type": "application/json" },
        body: JSON.stringify({}),
      }),
    ]);
    expect(draftRes1.status).toBe(202);
    expect(draftRes2.status).toBe(202);
    const opB1 = (await draftRes1.json() as { data: { id: string } }).data.id;
    const opB2 = (await draftRes2.json() as { data: { id: string } }).data.id;
    expect(opB2).toBe(opB1);
    await vi.waitFor(() => expect(createDraftSpy).toHaveBeenCalledTimes(1));

    // 在途期间：删旧稿 A 返回 409，删在途任务 B 返回 404，均不触发微信删除外呼
    const delAWhilePending = await fetch(`${url}/api/v1/articles/${article.id}/wechat/drafts/${opA}`, {
      method: "DELETE",
      headers: { authorization: `Bearer ${deleteToken.secret}` },
    });
    expect(delAWhilePending.status).toBe(409);
    expect((await delAWhilePending.json()).error.code).toBe("DRAFT_CONFLICT");

    const delBWhilePending = await fetch(`${url}/api/v1/articles/${article.id}/wechat/drafts/${opB1}`, {
      method: "DELETE",
      headers: { authorization: `Bearer ${deleteToken.secret}` },
    });
    expect(delBWhilePending.status).toBe(404);
    expect((await delBWhilePending.json()).error.code).toBe("DRAFT_NOT_FOUND");
    expect(stub.deleteCalls()).toHaveLength(0);

    // 放行建稿，等待任务完成；确认只外呼了一次建稿
    releaseDraft();
    await vi.waitFor(async () => expect((await repository.getOperation(opB1))?.status).toBe("succeeded"));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(createDraftSpy).toHaveBeenCalledTimes(1);
    expect((await repository.get(article.id))?.status).toBe("draft_ready");

    // 删除完成后再重放同一 DELETE -> 首次 200、重放 409，且不再产生任何外呼
    const delB = await fetch(`${url}/api/v1/articles/${article.id}/wechat/drafts/${opB1}`, {
      method: "DELETE",
      headers: { authorization: `Bearer ${deleteToken.secret}` },
    });
    expect(delB.status).toBe(200);
    expect(await delB.json()).toEqual({ data: { deleted: true } });
    expect(deletedMediaIds).toEqual(["media-double-B"]);
    expect((await repository.get(article.id))?.status).toBe("uploaded");

    const replayDelB = await fetch(`${url}/api/v1/articles/${article.id}/wechat/drafts/${opB1}`, {
      method: "DELETE",
      headers: { authorization: `Bearer ${deleteToken.secret}` },
    });
    expect(replayDelB.status).toBe(409);
    expect((await replayDelB.json()).error.code).toBe("DRAFT_CONFLICT");
    expect(stub.deleteCalls()).toHaveLength(1);
    expect(createDraftSpy).toHaveBeenCalledTimes(1);

    // 2. 发布入口双提交：返回同一任务且仅外呼一次 publish
    vi.spyOn(wechatProvider, "getCapabilities").mockResolvedValue({ provider: "wechat", draft: true, publish: true });
    let releasePublish!: () => void;
    const publishGate = new Promise<void>((resolve) => { releasePublish = resolve; });
    const publishSpy = vi.spyOn(wechatProvider, "publish").mockImplementation(async () => {
      await publishGate;
      return { externalId: "pub-double-1" };
    });
    vi.spyOn(wechatProvider, "getPublishStatus").mockResolvedValue("succeeded");

    const [pubRes1, pubRes2] = await Promise.all([
      fetch(`${url}/api/v1/articles/${article.id}/wechat/publish`, {
        method: "POST",
        headers: { authorization: `Bearer ${publishToken.secret}`, "content-type": "application/json" },
        body: JSON.stringify({ draftId: "media-double-B" }),
      }),
      fetch(`${url}/api/v1/articles/${article.id}/wechat/publish`, {
        method: "POST",
        headers: { authorization: `Bearer ${publishToken.secret}`, "content-type": "application/json" },
        body: JSON.stringify({ draftId: "media-double-B" }),
      }),
    ]);
    expect(pubRes1.status).toBe(202);
    expect(pubRes2.status).toBe(202);
    const pubOp1 = (await pubRes1.json() as { data: { id: string } }).data.id;
    const pubOp2 = (await pubRes2.json() as { data: { id: string } }).data.id;
    expect(pubOp2).toBe(pubOp1);
    await vi.waitFor(() => expect(publishSpy).toHaveBeenCalledTimes(1));
    releasePublish();
    await vi.waitFor(async () => expect((await repository.getOperation(pubOp1))?.status).toBe("succeeded"));
    expect(publishSpy).toHaveBeenCalledTimes(1);

    // 3. 重试入口双提交：返回同一任务且仅外呼一次 createDraft
    const init = await fetch(`${url}/api/v1/setup/initialize`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ username: "draft-admin", password: "test-admin-password" }),
    });
    const cookie = init.status === 201
      ? init.headers.get("set-cookie")!.split(";")[0]
      : (await fetch(`${url}/api/v1/auth/login`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ username: "draft-admin", password: "test-admin-password" }),
        })).headers.get("set-cookie")!.split(";")[0];

    const { article: retryArt } = await repository.createOrGet({
      title: "重试双提交",
      content: "<p>正文</p>",
      contentFormat: "html",
      coverUrl: "https://example.com/cover.png",
    });
    const failedOp = await repository.createOperation(retryArt.id, "draft");
    await repository.completeOperation(failedOp.id, "failed", { errorMessage: "network error" });

    let releaseRetry!: () => void;
    const retryGate = new Promise<void>((resolve) => { releaseRetry = resolve; });
    createDraftSpy.mockClear();
    createDraftSpy.mockImplementation(async () => {
      await retryGate;
      return { externalId: "media-retry-1" };
    });

    const [retryRes1, retryRes2] = await Promise.all([
      fetch(`${url}/api/v1/articles/${retryArt.id}/wechat/retry`, { method: "POST", headers: { cookie } }),
      fetch(`${url}/api/v1/articles/${retryArt.id}/wechat/retry`, { method: "POST", headers: { cookie } }),
    ]);
    expect(retryRes1.status).toBe(202);
    expect(retryRes2.status).toBe(202);
    const retryOp1 = (await retryRes1.json() as { data: { id: string } }).data.id;
    const retryOp2 = (await retryRes2.json() as { data: { id: string } }).data.id;
    expect(retryOp2).toBe(retryOp1);
    await vi.waitFor(() => expect(createDraftSpy).toHaveBeenCalledTimes(1));
    releaseRetry();
    await vi.waitFor(async () => expect((await repository.getOperation(retryOp1))?.status).toBe("succeeded"));
    expect(createDraftSpy).toHaveBeenCalledTimes(1);
  });
});
