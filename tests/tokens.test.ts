import { describe, expect, it } from "vitest";
import { MemoryTokenStore } from "../src/server/tokens";
import { TOKEN_SCOPES, TOKEN_SCOPE_LABELS } from "../src/shared/scopes";

describe("Token 权限管理", () => {
  it("支持 wechat:draft_delete 独立授权、撤权且不隐含其他权限", async () => {
    expect(TOKEN_SCOPES).toContain("wechat:draft_delete");
    expect(TOKEN_SCOPES).toHaveLength(16);
    expect(TOKEN_SCOPE_LABELS["wechat:draft_delete"]).toBe("删除微信草稿");

    const store = new MemoryTokenStore();
    const deleteOnly = await store.create("仅删草稿", ["wechat:draft_delete"]);
    const legacyDraft = await store.create("仅建草稿", ["wechat:draft"]);

    expect(await store.verify(deleteOnly.secret, ["wechat:draft_delete"])).toBe(true);
    expect(await store.verify(deleteOnly.secret, ["wechat:draft"])).toBe(false);
    expect(await store.verify(deleteOnly.secret, ["wechat:publish"])).toBe(false);
    expect(await store.verify(deleteOnly.secret, ["operations:read"])).toBe(false);
    expect(await store.verify(legacyDraft.secret, ["wechat:draft_delete"])).toBe(false);

    // 撤掉删除权限后立即生效
    const removed = await store.updateScopes(deleteOnly.info.id, ["articles:read"]);
    expect(removed?.scopes).toEqual(["articles:read"]);
    expect(await store.verify(deleteOnly.secret, ["wechat:draft_delete"])).toBe(false);

    // 编辑回全量 16 项权限成功
    const all = await store.updateScopes(deleteOnly.info.id, TOKEN_SCOPES);
    expect(all?.scopes).toEqual([...TOKEN_SCOPES]);
    expect(await store.verify(deleteOnly.secret, ["wechat:draft_delete"])).toBe(true);
  });

  it("生成的 token 按 scope 校验权限，撤销后立即失效", async () => {
    const store = new MemoryTokenStore();
    const created = await store.create("AI读取", ["articles:read", "dedup:check"]);
    expect(created.secret).toBeTruthy();
    expect(await store.verify(created.secret, ["articles:read"])).toBe(true);
    expect(await store.verify(created.secret, ["articles:read", "dedup:check"])).toBe(true);
    expect(await store.verify(created.secret, ["articles:write"])).toBe(false);
    expect((await store.list())[0]?.prefix).toBe(created.info.prefix);
    expect(await store.revoke(created.info.id)).toBe(true);
    expect(await store.verify(created.secret, ["articles:read"])).toBe(false);
    expect(await store.updateScopes(created.info.id, ["articles:write"])).toBeUndefined();
    await expect(store.create("非法权限", ["unknown:scope" as never])).rejects.toThrow("未知权限");
  });

  it("仅允许删除已撤销记录，删除后凭证仍然无效", async () => {
    const store = new MemoryTokenStore();
    const created = await store.create("待清理", ["articles:read"]);
    expect(await store.deleteRevoked(created.info.id)).toBe(false);
    expect(await store.verify(created.secret, ["articles:read"])).toBe(true);
    await store.revoke(created.info.id);
    expect(await store.deleteRevoked(created.info.id)).toBe(true);
    expect(await store.list()).toEqual([]);
    expect(await store.verify(created.secret, ["articles:read"])).toBe(false);
    expect(await store.deleteRevoked(created.info.id)).toBe(false);
    expect(await store.deleteRevoked("missing")).toBe(false);
  });

  it("编辑 Token 权限后立即按新 scope 校验", async () => {
    const store = new MemoryTokenStore();
    const created = await store.create("可编辑", ["articles:read"]);
    const updated = await store.updateScopes(created.info.id, ["articles:write", "dedup:check"]);
    expect(updated?.scopes).toEqual(["articles:write", "dedup:check"]);
    expect(updated?.prefix).toBe(created.info.prefix);
    expect(await store.verify(created.secret, ["articles:read"])).toBe(false);
    expect(await store.verify(created.secret, ["articles:write"])).toBe(true);
    await expect(store.updateScopes(created.info.id, [])).rejects.toThrow("至少需要一个有效权限");
    await expect(store.updateScopes("missing", ["articles:read"])).resolves.toBeUndefined();
  });
});
