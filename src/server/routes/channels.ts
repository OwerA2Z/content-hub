import { Router, type RequestHandler } from "express";
import { z } from "zod";
import { repository } from "../db/repository";
import { wechatProvider } from "../channels/wechat";
import { requireAdminOrScopes, requireScopes } from "../http/middleware";
import { requireAdminSession } from "../auth";
import { sendError } from "../http/errors";
import { processChannelOperation } from "../services/channel-operations";
import { checkDraftPreconditions, deleteWechatDraft, submitDraftOperation } from "../services/wechat-draft";
import { wechatSettings } from "../wechat-settings";

const uuidParamSchema = z.string().uuid();

// 删除草稿接口只接受标准 Bearer Token，避免公共解析器把裸 Authorization 值当作 Token。
const requireBearerAuthorization: RequestHandler = (req, res, next) => {
  const authorization = (req.header("authorization") ?? "").trim();
  if (!/^Bearer\s+\S+$/i.test(authorization)) {
    return sendError(res, 401, "INSUFFICIENT_SCOPE", "需要权限：wechat:draft_delete");
  }
  return next();
};

export function createChannelsRouter() {
  const router = Router();
  // 凭证接口仅接受管理员会话，普通集成 Token 即使具备草稿权限也不能读取或修改配置。
  router.get("/channels/wechat/settings", requireAdminSession, async (_req, res, next) => {
    res.set("Cache-Control", "no-store");
    try { return res.json({ data: await wechatSettings.info() }); } catch (error) { return next(error); }
  });
  router.put("/channels/wechat/settings", requireAdminSession, async (req, res, next) => {
    res.set("Cache-Control", "no-store");
    const parsed = z.object({ appId: z.string().trim().regex(/^wx[a-zA-Z0-9]{16}$/, "AppID 格式应为 wx 开头的 18 位字符"), appSecret: z.string().trim().max(256).optional() }).safeParse(req.body);
    if (!parsed.success) return sendError(res, 400, "INVALID_WECHAT_SETTINGS", parsed.error.issues[0].message);
    try {
      const data = await wechatSettings.save(parsed.data);
      await repository.recordAudit({ action: "wechat.settings.update", actorType: "admin", actorId: res.locals.adminUsername });
      return res.json({ data });
    } catch (error) { return next(error); }
  });
  router.put("/channels/wechat/options", requireAdminSession, async (req, res, next) => {
    res.set("Cache-Control", "no-store");
    const parsed = z.object({ autoDraft: z.boolean() }).strict().safeParse(req.body);
    if (!parsed.success) return sendError(res, 400, "INVALID_WECHAT_OPTIONS", "autoDraft 必须为布尔值");
    try {
      const data = await wechatSettings.saveOptions(parsed.data);
      await repository.recordAudit({ action: "wechat.options.update", actorType: "admin", actorId: res.locals.adminUsername });
      return res.json({ data });
    } catch (error) { return next(error); }
  });
  router.post("/channels/wechat/test", requireAdminSession, async (_req, res) => {
    res.set("Cache-Control", "no-store");
    try { await wechatProvider.testConnection(); return res.json({ data: { connected: true } }); }
    catch (error) {
      // 微信错误可能包含请求数据，只保留错误码，不返回原始响应或含密钥的请求地址。
      const code = error && typeof error === "object" && "code" in error ? String(error.code) : undefined;
      return sendError(res, 400, "WECHAT_CONNECTION_FAILED", `连接失败${code ? `（${code}）` : ""}，请检查凭证、服务器网络及公众号 IP 白名单`);
    }
  });
  router.get("/channels/wechat/capabilities", requireAdminSession, async (_req, res, next) => {
    try { return res.json({ data: await wechatProvider.getCapabilities() }); } catch (error) { return next(error); }
  });
  // 具体的 retry 路由必须先于参数化 action 路由，否则会被 action=retry 截获。
  router.post("/articles/:id/wechat/retry", requireAdminSession, async (req, res, next) => {
    try {
      const articleId = String(req.params.id);
      const article = await repository.get(articleId);
      if (!article) return sendError(res, 404, "NOT_FOUND", "文章不存在");
      const failed = await repository.getLatestFailedOperation(articleId);
      if (!failed) return sendError(res, 409, "NO_FAILED_OPERATION", "没有可重试的微信操作");
      // 重试必须与首次提交执行相同能力校验，防止无凭证时误走开发模拟链路。
      const capabilities = await wechatProvider.getCapabilities();
      if (failed.action === "draft" ? !capabilities.draft : !capabilities.publish) return sendError(res, 403, "CHANNEL_CAPABILITY_UNAVAILABLE", capabilities.reason ?? "当前公众号不支持此操作");
      const { operation, created } = await repository.createOrGetPendingOperation(articleId, failed.action);
      if (created) void processChannelOperation(operation.id, articleId, failed.action, failed.externalId);
      return res.status(202).json({ data: operation });
    } catch (error) { return next(error); }
  });
  router.post("/articles/:id/wechat/:action", async (req, res, next) => {
    const requiredScope = String(req.params.action) === "draft" ? ["wechat:draft"] as const : ["wechat:publish"] as const;
    return requireAdminOrScopes(requiredScope)(req, res, next);
  }, async (req, res, next) => {
    try {
      const action = z.enum(["draft", "publish"]).parse(String(req.params.action));
      const draftId = z.object({ draftId: z.string().trim().min(1).optional() }).parse(req.body ?? {}).draftId;
      const article = await repository.get(String(req.params.id));
      if (!article) return sendError(res, 404, "NOT_FOUND", "文章不存在");
      if (action === "draft") {
        const check = await checkDraftPreconditions(article);
        if (!check.ok) return sendError(res, check.status, check.code, check.reason);
        const operation = await submitDraftOperation(article, { actorType: res.locals.authActorType ?? "admin", actorId: res.locals.adminUsername });
        return res.status(202).json({ data: operation });
      }
      const capabilities = await wechatProvider.getCapabilities();
      if (!capabilities.publish) return sendError(res, 403, "CHANNEL_CAPABILITY_UNAVAILABLE", capabilities.reason ?? "当前公众号不支持此操作");
      const { operation, created } = await repository.createOrGetPendingOperation(article.id, action);
      if (created) {
        await repository.recordAudit({ action: `wechat.${action}`, actorType: res.locals.authActorType ?? "admin", actorId: res.locals.adminUsername, articleId: article.id, operationId: operation.id });
        void processChannelOperation(operation.id, article.id, action, draftId);
      }
      return res.status(202).json({ data: operation });
    } catch (error) { return next(error); }
  });
  router.delete(
    "/articles/:id/wechat/drafts/:operationId",
    requireBearerAuthorization,
    requireScopes(["wechat:draft_delete"]),
    async (req, res, next) => {
      try {
        const articleId = String(req.params.id);
        const operationId = String(req.params.operationId);
        if (!uuidParamSchema.safeParse(articleId).success || !uuidParamSchema.safeParse(operationId).success) {
          return sendError(res, 400, "INVALID_DRAFT_TARGET", "文章或创建任务 ID 格式错误");
        }
        const result = await deleteWechatDraft(articleId, operationId);
        if (!result.ok) return sendError(res, result.status, result.code, result.message, result.details);
        return res.status(200).json({ data: { deleted: true } });
      } catch (error) { return next(error); }
    },
  );
  router.get("/operations/:id", requireAdminOrScopes(["operations:read"]), async (req, res, next) => {
    try { const operation = await repository.getOperation(String(req.params.id)); if (!operation) return sendError(res, 404, "NOT_FOUND", "操作不存在"); return res.json({ data: operation }); } catch (error) { return next(error); }
  });
  return router;
}
