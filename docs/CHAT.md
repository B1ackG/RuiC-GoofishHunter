# 给卖家发消息与会话自动化

> 状态：手动发消息、自动发开场白、监听回复、AI 回复建议均已实现。
> **真实发送默认全部关闭**；监听是只读操作，默认开启；AI 回复建议只生成草稿，默认开启。
> 自动化私聊可能违反闲鱼规则，可能被限流、限制私聊或封号。请先用自己的小号验证，保守使用。

## 功能地图（模仿 BossHunter）

| BossHunter | GooFishHunter | 默认 |
| --- | --- | --- |
| `executor/sender.py` 自动打招呼 | `Pipeline.auto_send_greetings()`：高分/AI buy 商品 → AI 个性化开场白 → 自动发送 | 关 |
| `executor/monitor.py` 监听 HR 回复 | `Pipeline.monitor_replies()`：只读抓 IM 会话 → 指纹去重 → 新回复提醒 | 开 |
| `monitor._generate_auto_reply` AI 回复 | `messaging.generate_reply_suggestion()`：结合聊天记录生成建议草稿，**不自动发送** | 关 |

调用链：

```
Scheduler._auto_send_loop → Pipeline.auto_send_greetings
  → repo.auto_send_candidates（高分、在售、有数字卖家 ID、没联系过）
  → messaging.generate_greeting（AI 或固定模板）
  → Pipeline.send_message → BrowserHub.send_chat → messages 审计

Scheduler._monitor_loop → Pipeline.monitor_replies
  → BrowserHub.read_im_inbox（只读会话列表）
  → BrowserHub.read_im_conversation（只读完整会话）
  → repo.chat_message_add（fingerprint 去重）
  → notify.send（新回复提醒）
  → Pipeline.generate_suggestions（可选，AI 草稿）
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
- 最新规则分 ≥ `chat_auto_send_min_score`（默认 85）；
- 可选要求 AI 结论为 `buy`（默认要求）；
- `messages` 表里从来没给这个商品发过消息。

话术来源：

1. `chat_greeting_template` 非空：直接用固定模板，不调 AI；
2. 否则调用 `messaging.generate_greeting`，结合商品标题/描述/成色/规格、卖家画像、市场价中位数、AI 复核意见生成 40–90 字开场白。

真实发送仍受 `contact_enabled` 总开关控制；每日受 `chat_auto_send_daily_limit` 限制；成功/失败全部进 `messages` 审计。

## 3. 监听卖家回复（只读，默认开）

每个监听周期：

1. 打开 `https://www.goofish.com/im`，只读抓取会话列表；
2. 取前 `chat_monitor_max_conversations` 个带 `itemId + peerUserId` 的会话；
3. 逐个打开会话页，只读抓取消息气泡；
4. 只保留卖家消息，用 `sha1(item_id|seller_id|text)` 去重；
5. 新消息写入 `chat_messages(role=observed, state=new)`，并通过已配置的通知渠道提醒。

**首次运行只建立基线**：历史消息照常入库，但标成 `seen`，避免开机刷屏。之后只把新出现的文本标为 `new`。

> 注意：闲鱼 IM 的类名带哈希，前端改版会导致选择器失效。提供了只读探测脚本校准，见下文。

## 4. AI 回复建议（只读草稿，默认开）

`chat_auto_reply_enabled` 默认开启，监听循环会把 `state=new` 的卖家消息交给 AI：

- 上下文 = 监听到的卖家消息 + `messages` 表里我方已发送的话术，按时间正序；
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
| `chat_monitor_max_conversations` | `10` | 每轮最多翻几个会话 |
| `chat_monitor_lookback_hours` | `72` | 预留：历史会话回看窗口 |
| `chat_auto_reply_enabled` | `1` | AI 自动生成回复建议（只读草稿） |
| `chat_auto_send_enabled` | `0` | 自动给高分商品发开场白（写操作） |
| `chat_auto_send_min_score` | `85` | 触发自动发送的最低规则分 |
| `chat_auto_send_require_buy` | `1` | 是否要求 AI 结论为 buy |
| `chat_auto_send_daily_limit` | `10` | 每天最多自动发几条 |
| `chat_auto_send_interval_sec` | `300` | 两条自动发送之间的最小间隔 |
| `chat_auto_reply_send_enabled` | `0` | 预留：采纳后是否允许程序代发（当前 UI 不启用） |
| `chat_greeting_template` | 空 | 固定开场白；非空时优先用它 |
| `chat_reply_style` | 空 | AI 回复风格偏好 |

内部基线标记：`chat_monitor_baseline_v1`（首次监听后置 1，不需要用户配置）。

## 6. 探测与校准 IM 选择器

`read_im_inbox` / `read_im_conversation` 使用多套 fallback 选择器，但闲鱼 DOM 会变。怀疑监听抓不到时：

```bash
# 先停掉本地服务，独占浏览器 profile
.venv/Scripts/python scripts/probe_im.py
# 或指定一个已知会话
.venv/Scripts/python scripts/probe_im.py --item 1101689613531 --seller 1086438692
# 桌面形态
.venv/Scripts/python scripts/probe_im.py --mode desktop
```

脚本只导航、只截图、只 `evaluate`，**绝不点击发送**。产物在 `~/.ruic-goofish-hunter/shots/im_probe_*`：

- `im_inbox_*.png/.html`：会话列表页；
- `im_conversation_*.png/.html`：单个会话页；
- `im_probe_*.json`：页面文本、风控/登录标记、选择器提取结果。

根据 `extracted` 是否为空、HTML 里的真实类名，调整 `session.py` 的 `JS_EXTRACT_IM_LIST` / `JS_EXTRACT_IM_MESSAGES`。

## 7. 风控与安全边界

- 监听和发送都复用 `session_lock(account)`，不能和扫描抢浏览器；
- 验证码/滑块/风控文案 → 立即停机、`start_cooldown`、账号标 `risk`；
- 登录墙 → 账号标 `expired`；
- 发送失败不自动重试，`unconfirmed` 明确提示去闲鱼确认；
- 自动发送每轮最多 1 条、每日有上限、两次之间有最小间隔；
- 所有真实发送都进 `messages` 表；监听到的消息和 AI 草稿进 `chat_messages` 表，可审计。
