# 微信公众号删除草稿官方接口约束

- 核对时间：2026-12-17
- 接口名称：`draft_delete`（删除草稿）
- HTTP 方法与路径：`POST /cgi-bin/draft/delete?access_token=ACCESS_TOKEN`
  - 与当前 `src/server/channels/wechat.ts:120-127` 中的 `WechatProvider.call<T>` 调用方式完全兼容（基于 `config.WECHAT_API_BASE_URL` 拼接 `access_token` query 并发送 JSON Body）。

## 请求参数
- Query：`access_token`（服务端获取并按 `AppID + AppSecret` 缓存的凭证）
- JSON Body：
  ```json
  {
    "media_id": "<要删除的草稿 media_id>"
  }
  ```

## 返回值
- 成功：
  ```json
  {
    "errcode": 0,
    "errmsg": "ok"
  }
  ```
- 失败：`errcode` 非 `0`（例如 `40007` 表示非法 `media_id` 等），可复用现有 `WechatApiError`（`src/server/channels/wechat.ts:21-27, 125`）。
  - 注意：`WechatProvider.call` 判断条件为 `if (!response.ok || body.errcode)`，当 `errcode === 0` 时为 falsy，可正常返回。

## 关键业务约束
1. **不可撤销**：调用成功后，微信公众号草稿箱中对应图文草稿会被永久清除。
2. **单次单条**：一次请求只能删除一条 `media_id` 对应的草稿。
3. **服务端调用与白名单**：必须在服务端发起，且受公众号 IP 白名单与账号草稿权限约束（与 `draft/add` 一致）。
4. **安全脱敏**：遵循 `src/server/routes/channels.ts:43-45` 与 `src/server/services/channel-operations.ts:6-23` 约定，错误响应与日志不得回显微信原始 `errmsg` 敏感内容或含 `access_token`/`secret` 的 URL。
