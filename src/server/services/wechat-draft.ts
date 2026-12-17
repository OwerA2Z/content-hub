import type { Article, AutoDraftResult } from "../../shared/contracts";
import { repository, type AuditEntry } from "../db/repository";
import { WechatApiError, wechatProvider } from "../channels/wechat";
import { mediaAssetRepository } from "../media-library";
import { isWechatConfigUnreadable, wechatSettings } from "../wechat-settings";
import { describeError, processChannelOperation } from "./channel-operations";

type Actor = Pick<AuditEntry, "actorType" | "actorId">;
type Preconditions = { ok: true } | { ok: false; status: number; code: string; reason: string };
export type DeleteWechatDraftServiceResult =
  | { ok: true }
  | { ok: false; status: number; code: string; message: string; details?: unknown };

class DraftDeleteError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
    public readonly details?: unknown,
  ) {
    super(message);
    this.name = "DraftDeleteError";
  }
}

/** 手动和自动提交共享校验顺序，保留手动接口的状态码与提示。 */
export async function checkDraftPreconditions(article: Article): Promise<Preconditions> {
  if (!article.coverAssetId && !article.coverUrl && !article.images[0]) return { ok: false, status: 400, code: "COVER_REQUIRED", reason: "创建微信公众号草稿前必须提供封面素材、coverUrl 或 images[0]" };
  if (article.coverAssetId) {
    const asset = await mediaAssetRepository.get(article.coverAssetId);
    if (!asset || asset.status !== "active") return { ok: false, status: 400, code: "MEDIA_ASSET_UNAVAILABLE", reason: "创建微信公众号草稿前必须提供有效的封面素材" };
  }
  const capabilities = await wechatProvider.getCapabilities();
  if (!capabilities.draft) return { ok: false, status: 403, code: "CHANNEL_CAPABILITY_UNAVAILABLE", reason: capabilities.reason ?? "当前公众号不支持此操作" };
  return { ok: true };
}

export async function submitDraftOperation(article: Article, actor: Actor, automatic = false) {
  const { operation, created } = await repository.createOrGetPendingOperation(article.id, "draft");
  if (created) {
    await repository.recordAudit({ ...actor, action: automatic ? "wechat.draft.auto" : "wechat.draft", articleId: article.id, operationId: operation.id });
    void processChannelOperation(operation.id, article.id, "draft");
  }
  return operation;
}

/** 仅新建文章触发；自动草稿失败不能推翻已完成的文章入库。 */
export async function maybeAutoDraft(article: Article, created: boolean, actor: Actor): Promise<AutoDraftResult> {
  const skipped = async (code: string, reason: string): Promise<AutoDraftResult> => {
    // 错误码写入 action，保留触发入库的操作者；完整原因仅通过响应返回。
    await repository.recordAudit({ action: `wechat.draft.auto_skipped:${code}`, actorType: "system", actorId: actor.actorId, articleId: article.id, success: false });
    return { status: "skipped", code, reason };
  };
  try {
    if (!(await wechatSettings.options()).autoDraft) return { status: "disabled" };
    if (!created) return { status: "not_new" };
    const check = await checkDraftPreconditions(article);
    if (!check.ok) return await skipped(check.code, check.reason);
    const operation = await submitDraftOperation(article, { actorType: "system", actorId: actor.actorId }, true);
    return { status: "submitted", operationId: operation.id };
  } catch {
    // 不回显底层异常（可能包含凭证或文件路径）；审计不可用也不能阻断入库响应。
    const reason = "自动草稿提交失败，请检查公众号配置与服务状态后手动上传";
    try { return await skipped("AUTO_DRAFT_ERROR", reason); }
    catch { return { status: "skipped", code: "AUTO_DRAFT_ERROR", reason }; }
  }
}

/** 同步删除文章最新成功的微信草稿，仅在远端确认并提交本地状态后返回成功。 */
export async function deleteWechatDraft(articleId: string, operationId: string): Promise<DeleteWechatDraftServiceResult> {
  const recordDeleteAudit = async (success: boolean) => {
    try {
      await repository.recordAudit({ action: "wechat.draft.delete", actorType: "api", articleId, operationId, success });
    } catch (auditError) {
      console.error(JSON.stringify({ level: "error", message: "记录微信草稿删除审计失败", articleId, operationId, error: describeError(auditError) }));
    }
  };

  try {
    const result = await repository.deleteWechatDraft(articleId, operationId, async (draftId) => {
      let credentials: { appId: string; appSecret: string };
      try {
        credentials = await wechatSettings.credentials();
      } catch (error) {
        console.error(JSON.stringify({ level: "error", message: "删除微信草稿读取公众号配置失败", articleId, operationId, error: describeError(error) }));
        throw new DraftDeleteError(503, "WECHAT_CONFIG_UNAVAILABLE", "微信公众号配置无法读取，请联系管理员检查配置");
      }
      const capabilities = await wechatProvider.getCapabilities();
      if (!capabilities.draft || !credentials.appId || !credentials.appSecret) {
        throw new DraftDeleteError(403, "CHANNEL_CAPABILITY_UNAVAILABLE", capabilities.reason ?? "当前公众号未配置可用草稿能力");
      }
      try {
        await wechatProvider.deleteDraft(draftId);
      } catch (error) {
        if (error instanceof WechatApiError && error.fromWechatErrcode) {
          console.error(JSON.stringify({ level: "error", message: "微信公众号拒绝删除草稿", articleId, operationId, errcode: error.code }));
          throw new DraftDeleteError(502, "WECHAT_DRAFT_DELETE_FAILED", `微信公众号拒绝删除草稿（错误码：${error.code}）`, { errcode: error.code });
        }
        if (isWechatConfigUnreadable(error)) {
          console.error(JSON.stringify({ level: "error", message: "删除微信草稿公众号配置不可读", articleId, operationId }));
          throw new DraftDeleteError(503, "WECHAT_CONFIG_UNAVAILABLE", "微信公众号配置无法读取，请联系管理员检查配置");
        }
        console.error(JSON.stringify({ level: "error", message: "微信公众号删除草稿结果未确认", articleId, operationId, error: describeError(error) }));
        throw new DraftDeleteError(503, "DRAFT_DELETE_UNCONFIRMED", "微信草稿删除结果未确认，请先核对微信草稿箱与本地文章状态，请勿自动重试");
      }
    });

    if (result.status === "deleted") {
      await recordDeleteAudit(true);
      return { ok: true };
    }
    await recordDeleteAudit(false);
    if (result.status === "not_found") {
      return { ok: false, status: 404, code: "DRAFT_NOT_FOUND", message: "未找到匹配的微信草稿" };
    }
    if (result.status === "conflict") {
      return { ok: false, status: 409, code: "DRAFT_CONFLICT", message: result.reason };
    }
    return { ok: false, status: 503, code: "DRAFT_DELETE_UNCONFIRMED", message: result.reason };
  } catch (error) {
    await recordDeleteAudit(false);
    if (error instanceof DraftDeleteError) {
      return {
        ok: false,
        status: error.status,
        code: error.code,
        message: error.message,
        ...(error.details === undefined ? {} : { details: error.details }),
      };
    }
    throw error;
  }
}
