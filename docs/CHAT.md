# 给卖家发消息（唯一的写操作）

> 状态：代码与只读探测已完成；**首次真实发送由用户在界面上点**，实现者不代发。
> 自动化私聊可能违反闲鱼规则，可能被限流、限制私聊或封号。总开关默认关，且每次发送都要求手动二次确认。

## 会话页与实测结论

会话页 URL（不使用任何 WebSocket 逆向或第三方 IM 库）：

```
https://www.goofish.com/im?itemId={item_id}&peerUserId={seller_id}
```

- `item_id`：`items.item_id`。
- `seller_id`：`items.seller_id`，即详情 `sellerDO.sellerId` 的**明文数字 ID**；列表卡里的加密 ID 不可用，缺失时后端直接报 `no_seller`。

只读探测脚本：`scripts/probe_chat.py`（`--mode mobile|desktop`，可选 `--item-id`、`--seller-id`），
产物在 `~/.ruic-goofish-hunter/shots/chat_probe_*.png / .html`。探测只打开页面、截图、dump 候选选择器，
**绝不点发送**；需要独占浏览器 profile，跑之前先停掉本地服务。

2026-11-24 实测（无头 + 移动端仿真，即线上默认模式）：

| 结论 | 实测 |
| --- | --- |
| 页面可打开 | 会话对象与商品卡片正常加载，无「打开闲鱼 App」遮罩、无登录墙、无验证码 |
| 输入框 | `textarea`，placeholder 命中「请输入…」；`CHAT_INPUT_SELECTORS` 用多套 fallback |
| 发送按钮 | 在 `.sendbox-bottom--O2c5fyIe`（类名哈希会变，另有 `[class*='sendbox-bottom'] button` 兜底）内，文案是「发 送」（中间有空格）；**填字前 disabled，填字后才可点** |
| 发送方式 | 优先点按钮；按钮不可用时 `keyboard.press("Enter")` 兜底（页面自带提示「按Enter键发送或点击发送按钮发送」） |
| 回读确认 | 以会话区消息文本/条数变化为主，网络 ret 为辅；超时记 `unconfirmed`，不重试 |

`BrowserHub.send_chat(..., dry_run=True)` 已用真实会话 URL 验证：能定位输入框、填入文本、找到可用的发送按钮，且不点发送。

## 分层与调用链

```
ItemDrawer.vue（发给卖家 → 预览可编辑 → 二次确认）
  → POST /api/items/{id}/contact   (text, request_id, watch_id)
  → Pipeline.send_message()        (校验/幂等/并发守卫/风控/审计)
  → BrowserHub.send_chat()         (临时页 → 填充 → 点击 → 回读)
  → repo.message_add()             (messages 表，成功失败全留痕)
```

- 聊天动作使用 `ctx.new_page()` 临时页并在 `finally` 关闭，**不污染每账号唯一常驻页**；
  全程持 `session_lock(account)`，避免与扫描抢浏览器。
- 移动端 H5 不可用时可开 `contact_desktop_fallback=1` 拉起可见桌面窗，用完回滚到默认无头模式。
- 页面出现验证码 / 滑块 / 风控文案 → 立即停机、`start_cooldown`、账号标 `risk`；登录墙 → 账号标 `expired`。
- 发送前软节流 3–5 秒（`contact_pace_sec`），只降低风控概率，不阻断用户。
- **永不自动重试**：`unconfirmed` 明确提示「可能已发出，去闲鱼确认，别重复发」。

## 设置项（SQLite `settings` 表）

| key | 默认 | 说明 |
| --- | --- | --- |
| `contact_enabled` | `0` | 总开关，关时接口直接 403，不进浏览器、不落库 |
| `contact_pace_sec` | `4` | 发送前软节流秒数 |
| `contact_desktop_fallback` | `0` | 允许在移动端 H5 不可用时拉起可见桌面窗 |
| `contact_max_len` | `500` | 单条话术字数上限 |

前端入口：设置 → 「AI 与阈值」→「允许给卖家发消息」（默认关，标红「写操作」）。

## 首次真实发送建议

1. 确认账号状态不是 `risk`、冷却已过；两个关注最好保持暂停，避免和扫描抢会话。
2. 选一个自己发布的商品、或发给自己的另一个号，用「你好，还在吗」这类短句。
3. 在商品详情抽屉里点「发给卖家」→ 编辑 → 下一步 → 确认发送（真实发送、无法撤回）。
4. 对照 `/api/logs`、`messages` 表与闲鱼 App 里的会话确认结果。
5. 若返回 `unconfirmed`，**不要立刻再点一次**，先去闲鱼确认是否已发出。

发送频率建议（软提示，程序不强制）：操作间隔 3–5 秒、每条间隔 30 秒以上、连续不超过 10 条。
