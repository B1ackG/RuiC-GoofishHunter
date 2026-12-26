# 给卖家发消息与会话自动化

> 状态：手动发消息、自动发开场白、监听回复、AI 回复建议均已实现。
> **真实发送默认全部关闭**；监听是只读操作，默认开启；AI 回复建议只生成草稿，默认开启。
> 自动化私聊可能违反闲鱼规则，可能被限流、限制私聊或封号。请先用自己的小号验证，保守使用。

## 功能地图（模仿 BossHunter）

| BossHunter | GooFishHunter | 默认 |
| --- | --- | --- |
| `executor/sender.py` 自动打招呼 | `Pipeline.auto_send_greetings()`：合成分过线的商品 → AI 个性化开场白 → 自动发送 | 关 |
| `executor/monitor.py` 监听 HR 回复 | `Pipeline.monitor_replies()`：只读抓 IM 会话 → 指纹去重 → 新回复提醒 | 开 |
| `monitor._generate_auto_reply` AI 回复 | `messaging.generate_reply_suggestion()`：结合聊天记录生成建议草稿，**不自动发送** | 关 |

调用链：

```
Scheduler._auto_send_loop → Pipeline.auto_send_greetings
  → repo.auto_send_candidates（高分、在售、有数字卖家 ID、没联系过）
  → messaging.generate_greeting（AI 或固定模板）
  → Pipeline.send_message → BrowserHub.send_chat → messages 审计

Scheduler._monitor_loop → Pipeline.monitor_replies
  → BrowserHub.read_im_inbox（只读，解析 /im 页面的 IM WebSocket 会话列表帧）
  → repo.chat_message_add（sha1(item|seller|messageId) 去重）
  → notify.send（新回复提醒）
  → Pipeline.generate_suggestions（可选，AI 草稿）
  → BrowserHub.read_im_conversation（可选，仅补 1 个会话的上下文）
```

## 1. 手动发消息（原有能力）

会话页 URL：

```
https://www.goofish.com/im?itemId={item_id}&peerUserId={seller_id}
```

- `item_id`：`items.item_id`。
- `seller_id`：`items.seller_id`，即详情 `sellerDO.sellerId` 的**明文数字 ID**；列表卡里的加密 ID 不可用。
- `BrowserHub.send_chat(..., dry_run=True)` 只填不发，用于探测。
- 发送前软节流、发送后回读确认；`unconfirmed` 绝不自动重试。

2026-11-24 实测（无头 + 移动端仿真）：

| 结论 | 实测 |
| --- | --- |
| 输入框 | `textarea`，placeholder 命中「请输入…」；多套 fallback |
| 发送按钮 | `.sendbox-bottom--O2c5fyIe` 内，文案「发 送」；填字前 disabled |
| 发送方式 | 优先点按钮；不可用时 `Enter` 兜底 |
| 回读确认 | 输入框清空 + 消息文本出现在会话区；超时记 `unconfirmed` |

## 2. 自动发送开场白（写操作，默认关）

开启后，每个调度周期**最多发 1 条**，由 `chat_auto_send_interval_sec` 保证发送间隔。候选条件：

- 商品在售（`sold_at IS NULL`）；
- 卖家 ID 是明文数字；
- 最新合成分 ≥ `chat_auto_send_min_score`（默认 85）；规格写错 / 属性全未命中的不进候选；
- 关注仍启用，商品和对应评分在最近 24 小时内更新，AI 评分未标记过期。
- `send_ledger` 中没有这个商品的历史发送或预占记录。

话术来源：

1. `chat_greeting_template` 非空：直接用固定模板，不调 AI；
2. 否则调用 `messaging.generate_greeting`，结合商品标题/描述/成色/规格、卖家画像、市场价中位数、AI 复核意见生成 40–90 字开场白。

真实发送受 `contact_enabled` 总开关控制。生成话术后，在事务中按 `chat_auto_send_daily_limit` 预占当天的额度，实际点击前再次检查开关、关注、卖家、评分和额度。确认成功、结果未知和中断未完成的自动发送都占用额度，明确未发送的失败不计入额度。

`messages` 保存聊天审计详情。`send_ledger` 仅保存请求编号、商品编号、状态和时间。清理商品时保留后者，避免重置当日额度或重复联系。升级时自动导入仍存在的历史记录，升级前已经删除的联系记录无法恢复。进程中断后不会自动重发，请在闲鱼中人工核对。

回读确认要求输入框已清空且会话中与全文一致的我方消息数量增加。页面结构变化或超长消息可能导致无法确认。点击超时后不会再补按回车。聊天截图默认关闭，调试时可在进程环境中设置 `HUNTER_CHAT_SCREENSHOTS=1`。

## 3. 监听卖家回复（只读，默认开）

每个监听周期只打开 **1 个页面**（`https://www.goofish.com/im`），解析页面自身 IM WebSocket 推来的会话列表帧，不再逐个打开会话页：

1. 会话列表帧里每个会话都带 `itemId`、`itemSellerId`、`itemTitle`、最后一条消息的文本 / 发送者 / 时间 / `messageId`；
2. 只看「最后一条是卖家发的」会话，用 `modifyTime` 和已入库的 `raw.ts` 比较，没变化就跳过；最后一条是我方消息时也会入库（`direction=me, state=seen`），不提醒、不产生未读，供会话页展示和 AI 上下文使用；
3. 新消息写入 `chat_messages(role=observed, state=new)`，用 `sha1(item|seller|messageId)` 去重，并通过已配置的通知渠道提醒；
4. 有 `unread` 时即使时间没变也会重读，避免漏掉同一毫秒的连发。

**为什么不逐个开会话页**：实测连续打开 3 个 `im?itemId=...&peerUserId=...` 就会弹 1374×915 的全屏验证码，监听会被自己的读取动作打死。所以监听阶段只读列表帧，成本固定为 1 次页面加载。

**基线**：某个会话第一次被监听到时，历史消息照常入库但标成 `seen`，避免刚开启就把几天的旧消息全推一遍。只有「已经监听到过这个会话」或「我们主动发过消息 + 消息在 6 小时内」的回复才算 `new`。

**补全上下文**（可选）：检测到新回复且 `chat_auto_reply_enabled=1` 时，会像人一样停 6–12 秒，再打开 **最多 1 个** 会话页把历史补齐（只补库、不重复提醒）。**双方消息都会入库**（`direction=seller|me`，按消息真实时间写 `created_at`），这样会话页能看到自己发过的话，AI 也不会误以为自己还没回复。补全途中撞上验证码会记一条 warn 并结束本轮，不会把整轮监听判失败。

> 注意：闲鱼 IM 的类名带哈希，DOM 只作兜底（`JS_EXTRACT_IM_MESSAGES`）。真正的数据来源是 WebSocket 帧，页面改版时优先用 `scripts/probe_im_ws.py` 重新校准，见下文。

## 4. AI 回复建议（只读草稿，默认开）

`chat_auto_reply_enabled` 默认开启，监听循环会把 `state=new` 的卖家消息交给 AI：

- 上下文 = 监听到的双方消息（卖家 + 我方，含手动在闲鱼发的） + `messages` 表里我方已发送的话术，按消息时间正序，同一句话按文本去重；
- 复用 `scoring/llm.py` 的 OpenAI 兼容网关（同一个 Base URL / Key / Model）；
- 生成 30–100 字口语化回复建议，写入 `chat_messages(role=suggestion, state=draft)`；
- **绝不自动发送**。在「会话」页可以采纳并编辑，确认后手动发送。

也支持在会话页点「AI 建议」按需生成单条草稿。

## 5. 设置项

| key | 默认 | 说明 |
| --- | --- | --- |
| `contact_enabled` | `0` | 所有真实发送的总开关（写操作） |
| `contact_pace_sec` | `4` | 点击发送前的软节流秒数 |
| `contact_desktop_fallback` | `0` | 移动端不可用时是否允许桌面窗 |
| `contact_max_len` | `500` | 单条话术字数上限 |
| `chat_monitor_enabled` | `1` | 监听卖家回复（只读） |
| `chat_monitor_interval_sec` | `300` | 监听周期（秒） |
| `chat_monitor_max_conversations` | `10` | 每轮最多看列表里前几个会话（按最后消息时间倒序） |
| `chat_monitor_lookback_hours` | `72` | 预留：历史会话回看窗口 |
| `chat_auto_reply_enabled` | `1` | AI 自动生成回复建议（只读草稿） |
| `chat_auto_send_enabled` | `0` | 自动给高分商品发开场白（写操作） |
| `chat_auto_send_min_score` | `85` | 触发自动发送的最低合成分 |
| `chat_auto_send_daily_limit` | `10` | 每天最多自动发几条 |
| `chat_auto_send_interval_sec` | `300` | 两条自动发送之间的最小间隔 |
| `chat_auto_reply_send_enabled` | `0` | 预留：采纳后是否允许程序代发（当前 UI 不启用） |
| `chat_greeting_template` | 空 | 固定开场白；非空时优先用它 |
| `chat_reply_style` | 空 | AI 回复风格偏好 |

内部基线标记：`chat_monitor_baseline_v1`（首次成功监听后置 1，仅作兼容；真正的基线按会话判断）。

## 6. 探测与校准 IM 数据

监听主要依赖页面自身的 IM WebSocket 帧，抓不到时先跑只读探测（**先停掉本地服务**，独占浏览器 profile）：

```bash
# 看会话列表帧：打印 final_url / 帧数量，产物在 ~/.ruic-goofish-hunter/shots/im_ws_*.json
.venv/Scripts/python scripts/probe_im_ws.py
# 看单个会话页的消息帧
.venv/Scripts/python scripts/probe_im_ws.py --item 1101689613531 --seller 1086438692
# 桌面形态（通常会被判「非法访问」，只用于排查）
.venv/Scripts/python scripts/probe_im_ws.py --item 1101689613531 --seller 1086438692 --mode desktop
```

产物里重点看：

- `frames[].body.body.userConvs`：会话列表（`singleChatConversation.extension` 里有 `itemId` / `itemSellerId`）；
- `frames[].body.body.userMessageModels`：会话消息历史（`content.custom.summary` 是文本）；
- `final_url` 落在 `passport.goofish.com` 说明登录态失效。

DOM 兜底选择器失效时用老的 DOM 探测校准（只导航、只截图）：

```bash
.venv/Scripts/python scripts/probe_im.py
.venv/Scripts/python scripts/probe_im.py --item 1101689613531 --seller 1086438692
```

根据 `extracted` 是否为空、HTML 里的真实类名，调整 `JS_EXTRACT_IM_LIST` / `JS_EXTRACT_IM_MESSAGES`。

## 7. 风控与安全边界

- 监听和发送都复用 `session_lock(account)`，不能和扫描抢浏览器；
- 验证码/滑块/风控文案 → 立即停机、`start_cooldown`、账号标 `risk`；
- 登录墙 → 账号标 `expired`；
- 发送失败不自动重试，`unconfirmed` 明确提示去闲鱼确认；
- 自动发送每轮最多 1 条、每日有上限、两次之间有最小间隔；
- 所有真实发送都进 `messages` 表；监听到的消息和 AI 草稿进 `chat_messages` 表，可审计。
