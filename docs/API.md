# 前端接口契约（v0.1）

后端：`http://127.0.0.1:3000`，所有路径以 `/api` 开头，JSON，无鉴权（只绑本机）。
开发时 Vite 把 `/api` 代理到 3000。

## 概览

`GET /api/overview`

```json
{
  "total_items": 128, "active_items": 120, "sold_items": 8,
  "today_items": 14, "today_runs": 6, "alerts_today": 3,
  "avg_score": 61.2, "active_watches": 2,
  "by_verdict": {"强烈推荐": 4, "值得看": 12, "观望": 30, "放弃": 8},
  "last_run": {"started_at": "2026-11-15T10:40:00", "status": "ok"},
  "best": {"title": "...", "price": 2100, "score": 88},
  "trend": [{"day": "2026-11-14", "n": 60, "avg_price": 2480.2, "min_price": 2100}],
  "top": [<item 对象，见下>]
}
```

## 关注（watch）

`GET /api/watches` → 数组，每项：

```json
{
  "id": 1, "name": "vivo X200 Pro", "keyword": "16+512 国行", "account_id": null,
  "sort": "newest", "pages": 2, "page_size": 30,
  "personal_only": true, "free_shipping": true,
  "min_price": null, "max_price": null, "min_score": 60, "interval_sec": 300,
  "enabled": true, "use_llm": true, "notify": true, "note": "", "ai_criteria": "",
  "created_at": "...", "last_run_at": "...", "next_run_at": "...",
  "item_count": 42, "last_run": {<run 对象>} | null
}
```

- `POST /api/watches` body = 商品名/商品属性/筛选/间隔等（`name` 必填，`keyword` 可空）。
  `name` 只用于闲鱼模糊搜索；`keyword` 是商品属性（空格/逗号分隔），搜索时拼在名称后面，
  本地评分只判定这些属性：写了别的规格（2K↔1080P、144Hz↔60Hz、16寸↔13.3寸）或一项都没命中
  不进商品库（仍评分写库，避免反复入队）；漏写 -8/项（上限 -16）。
  `ai_criteria` 只给过线后的 AI 复核看，不参与规则打分；改过会把该关注下已有 AI 复核标成过期。
- `POST /api/watches/generate-criteria` body `{"name","keyword","note"}` → `{"criteria":"..."}`：
  用当前 AI 配置按商品名生成一份分析标准，不落库。无 Key 时 400。
- `PATCH /api/watches/{id}` 局部更新。若 `keyword`（商品属性）发生变化，会自动把本关注下
  不再命中新属性的旧商品移除：只删本关注的评分/快照/告警/AI 对话，独占旧商品连同 `items`
  和聊天记录删除，仍被其他关注引用的商品只解除本关注关联。响应额外带
  `pruned: {"removed": 3, "removed_links": 7, "deleted_items": 2, "kept_shared": 1}`。
- `DELETE /api/watches/{id}` → 204。删除关注的同时清理该关注已保存的商品：只删本关注的评分/快照/告警/AI 对话；独占商品连同 `items` 和聊天记录删除，仍被其他关注引用的商品只解除本关注关联并保留。关注不存在返回 404，扫描/复核进行中返回 409。
- `POST /api/watches/{id}/run` → `{"started": true}`（后台异步跑，进度看 `/api/events`）。
- `GET /api/watches/{id}/items/summary` → `{"items": 42, "exclusive": 10, "shared": 32}`：
  该关注下保存的商品总数，以及其中只属于这个关注、可以彻底删除的数量。
- `DELETE /api/watches/{id}/items` → `{"deleted_items": 10, "deleted_links": 55, "kept_shared": 32}`：
  清空该关注保存的商品。只会删除本关注的评分/快照/告警/AI 对话；商品如果还属于其他关注就保留，
  只有没有任何关注再引用的商品才从 `items` 删除（同时删除聊天记录）。扫描/复核进行中返回 409。

`POST /api/preview` body 同创建关注，返回试抓结果（不落库）：

```json
{"count": 30, "median": 2580, "minimum": 2100, "maximum": 3400,
 "filter": "quickFilter:filterPersonal,filterFreePostage;",
 "items": [{"item_id": "...", "title": "...", "price": 2400, "area": "江苏",
            "seller_nick": "...", "publish_at": "...", "tags": ["包邮"], "pic": "http://..."}]}
```

## 商品

`GET /api/items?watch_id=1&min_score=60&search=&limit=40&offset=0&order=score|new|publish|price|discount&feedback=&include_gone=&ai=none|stale|done`

- 默认 `order=score`：按合成分（规则分 + 未过期 `ai_delta`）排序。`order=ai` 仍接受，但已退化为分数排序。
- `order=publish`：卖家发布时间优先（`publish_at` 倒序）；没有发布时间的条目用「第一次被发现」的时间兜底。
  和 `new` 的区别：`new` 按猎手第一次扫到的时间，`publish` 按卖家实际发布时间。
- `ai=` 筛选：`none`（没复核或没有 `ai_delta`）、`stale`（复核过期）、`done`（未过期且有 `ai_delta`）。
- 规格写错（`match_state=conflict`）或关注属性一项都没命中（`miss`）默认不返回，和已售一样。

默认只返回在售商品（`sold_at IS NULL`）；`include_gone=1` 连已售/下架一起返回。
手动标成「已成交」的商品也算不在售（`sold_reason="已成交"`、`sold_source="feedback"`），
`feedback=deal` 时会自动按 `include_gone=1` 返回，否则永远是空列表。

返回 `{"items": [...], "total": 120, "hidden": 8}`，`hidden` 是被收起来的已售/下架条数
（`include_gone=1` 时恒为 0）。item 列为商品行 + 评分列：

```json
{
  "item_id": "1094...", "title": "...", "price": 2400, "price_display": "¥2400",
  "area": "江苏", "seller_id": "...", "seller_nick": "...", "publish_at": "2026-11-15 09:20",
  "first_seen_at": "...", "last_seen_at": "...", "pics_json": ["url"], "tags_json": ["包邮"],
  "labels_json": {"成色": "几乎全新", "存储容量": "512GB"}, "spec_key": "16+512",
  "want_cnt": 3, "transport_fee": 0, "status": "在线", "link": "https://www.goofish.com/item?id=...",
  "sold_at": null, "sold_reason": null, "sold_source": null, "status_checked_at": "2026-11-24T10:20:00",
  "feedback": null, "feedback_note": null,
  "score": 82, "verdict": "强烈推荐", "discount_pct": 18.4, "market_median": 2600,
  "market_count": 9, "flags_json": ["包邮"], "reasons_json": ["比同规格下四分位低 18.4%（...）"],
  "breakdown_json": {"价格": 23.5, "成色": 9.9, "卖家": 5.4, "风险": -2},
  "llm": {"ai_delta": 6, "summary": "...", "ask_seller": "...",
          "product_model": "vivo X200 Pro 16+512", "retail_price": 5299,
          "retail_discount_pct": 58.5, "retail_bonus": 2} | null,
  "match_state": "ok"
}
```

`status` 是详情接口原始文案；`sold_at` 非空表示已售/下架（`sold_reason` 为「已售出 / 已下架」，
`sold_source` 为 `auto` 自动复核或 `manual` 人工标记）。

注意：数据库列名就是 `pics_json` / `labels_json` / `flags_json` / `reasons_json` / `breakdown_json`，
但值已经解码成数组/对象（不是字符串）。

`GET /api/items/{item_id}?watch_id=1` →
`{"item": {...}, "scores": [...], "selected_score": {...}, "snapshots": [...], "seller": {...},
"messages": [...], "chat": [...], "followups": [...], "market": {...}, "price_track": {...},
"competitors": [...], "prompt_version": "hunter-adj-10"}`

- `selected_score`：传 `watch_id` 时取该关注下的评分；该关注没给这条打过分则为 `null`
  （不会退回别的关注）。不传时取分数最高的那条。
- `market` / `competitors` 都基于 `selected_score`；`selected_score=null` 时分别为 `null` 和 `[]`。
- `followups`：该商品在选中关注下的「卖家回复 ↔ AI 再判断」对话，按时间正序。
- `price_track`：`{"samples","first_price","current_price","min_price","max_price","drop_count",
  "rise_count","list_days","want_from","want_to","points":[{"day","price"}]}`。
- `competitors`：同规格、近 30 天在售的竞品明细（最多 6 条），字段同商品行；只用于 AI 参照，
  不参与规则分。

`scores[]` 每项：`{"watch_id", "score", "verdict", "market_median", "market_p25", "market_p75",
"market_min", "market_max", "market_basis", "market_count", "discount_pct", "match_state",
"breakdown_json", "flags_json", "reasons_json", "llm_json", "llm", "llm_verdict", "llm_confidence",
"llm_ai_score", "llm_stale", "llm_at"}`。

`match_state` 为 `ok | absent | conflict | miss`。`llm_stale=true` 表示价格/描述/成色/卖家信息变过，
旧复核不可靠且不再并进总分；`prompt_version` 与 `/api/health` 不一致时也视为旧版复核。
`llm_ai_score` 存并进总分的 `ai_delta`（不是 0–100 的独立 AI 分）；`llm_verdict` 是旧结论残留，不参与排序。

`llm` 里的一手价字段：`product_model`（识别出的型号）、`retail_price`（同配置全新参考价）、
`retail_price_basis`（口径）、`retail_price_source`（`field`=模型直接填的数字，`basis`=从口径文字兜底提取，
`web`=联网查价）、`retail_price_url`（联网查价的来源链接）、`retail_confidence`、`retail_discount_pct`
（后端按 `(retail_price - 现价) / retail_price` 重算，负值表示标价高于一手价）、`retail_bonus`（对 `ai_delta` 的修正，
-6 ~ +6）、`retail_used`（false 表示只展示不计分）、`retail_note`（不计分原因）。
`ai_delta_base` 是折扣修正前的模型原始加减分，`llm_ai_score` / `ai_delta` 是裁剪后并进总分的值。
`attr_match` 是 AI 对关注属性的终判（`ok|absent|conflict|miss`）；`conflict` / `miss` 会覆盖规则初筛并隐藏商品库。`attr_note` 是一句话说明。

`POST /api/items/{item_id}/feedback` body `{"feedback": "good|bad|deal|", "note": ""}`。
标 `deal` 会同时把商品收起（`sold_source="feedback"`）；改成其它值或清空会恢复在售，
但平台已经判定已售/下架的不受影响。

`POST /api/items/{item_id}/status` body `{"sold": true, "reason": "已售出"}` — 人工标记已售 / 恢复在售
（`sold=false` 时无条件清除标记；若原本标的是「已成交」，反馈也一并清掉）。

`POST /api/items/{item_id}/adjudicate?watch_id=1` → `{"llm": {...}, "watch_id": 1}`

手动让 AI 复核这一条（默认模式）。不带 `watch_id` 时取该商品分数最高的那条评分。
prompt 会带上同规格竞品、价格轨迹、热度、卖家信用、该卖家近期在售/评价（有缓存或抓得到时）、
该关注的 `ai_criteria` 和规则分构成；
`llm_vision_enabled=1` 时还会下载最多 `llm_max_images` 张实拍图，以 OpenAI 兼容的
`image_url`（data URL）一起发送。模型不支持图片（HTTP 400/422）时自动退回纯文字，
响应里 `llm.vision_fallback=true` 且 `images_used=0`。
AI 未配置、没有规则分或正在复核时返回 400。LLM 自身失败会以 `llm.error` 返回（HTTP 200），
前端展示错误但不会丢失已有结论。

`POST /api/items/{item_id}/followup` body `{"text": "卖家回复原文", "watch_id": 1}` →
`{"llm": {...}, "watch_id": 1, "followups": [...]}`

把卖家在闲鱼里的回复交给 AI，结合上一轮结论、竞品、实拍图和历史对话重新判断；
只读分析，不会给卖家发任何消息。`text` 1–2000 字；成功后有合法 `ai_delta` 时才覆盖原复核并重算合成分，
失败会保留旧复核并把错误写进对话。对话存在 `ai_followups` 表，详情接口按关注返回。

`POST /api/items/{item_id}/contact` body
`{"text": "想问卖家的话", "request_id": "<uuid>", "watch_id": 1}`

给卖家发一句话（本项目唯一的写操作，默认关闭）。前端在详情抽屉里做「预览可编辑 + 二次确认」，
确认后才调用；`request_id` 为幂等键，同一请求重放不会发出第二条。后端用已登录的浏览器打开
`https://www.goofish.com/im?itemId={item_id}&peerUserId={seller_id}`，填入文字、点发送并回读确认；
失败不自动重试。每次尝试（成功/失败/被拦）都会写入 `messages` 表。

- 需要先在设置里把 `contact_enabled` 打开，否则 403 `disabled`。
- 错误码：`403 disabled` · `409 busy`（正在发送/正在扫描） · `404 item_missing` ·
  `400 no_seller|empty|too_long` · `401 login` · `429 risk`（风控冷却中） ·
  `502 no_input|click_failed` · `504 timeout`。
- 回读没确认到消息时返回 HTTP 200 + `{"ok": false, "code": "unconfirmed"}`：
  **消息可能已经发出去了**，前端提示去闲鱼确认，不要重试。
- 成功返回 `{"ok": true, "message": {...}}`；重复 `request_id` 返回 `duplicate: true`，不重复发送。

`GET /api/items/{item_id}` 附带 `messages`：该商品最近 5 条发送记录
（`status = sent|unconfirmed|failed|blocked`、`reason`、`created_at` 等）；
另带 `chat`：最近 60 条监听到的消息与 AI 建议草稿。

## 会话（监听 / AI 建议 / 自动发送）

- `GET /api/chat/conversations?limit=50` →
  `{"items": [{item_id, seller_id, seller_nick, title, link, last_at, last_text, last_direction,
  new_count, contacted}], "unseen": 3, "monitor_enabled": true, "auto_suggest": false,
  "contact_enabled": false, "auto_send_enabled": false}`
- `GET /api/chat/messages?item_id=...&limit=60` →
  `{"item": {...}, "messages": [{id, item_id, seller_id, seller_nick, account, direction,
  role, text, state, reply_to, model, created_at, raw}], "audit": [...]}`
- `POST /api/chat/mark-read` body `{"item_id": "..."}`（空字符串表示全部已读）→
  `{"ok": true, "unseen": 0}`
- `POST /api/chat/suggest` body `{"item_id": "..."}` →
  `{"ok": true, "suggestion_id": 12, "text": "..."}`；只生成草稿，不发送。AI 未配置/失败返回 502。
- `POST /api/chat/reply` body `{"item_id", "text", "suggestion_id", "request_id", "watch_id"}` →
  复用 `contact` 的发送链路与错误码，仍受 `contact_enabled` 控制；成功后把该商品新回复标为已读。
- `POST /api/chat/monitor/run` → 立即触发一轮只读监听，返回
  `{"inbox": 5, "conversations": 3, "new": 1, "failed": 0}` 或 `{"skipped": true, "reason": "..."}`。
- `POST /api/chat/auto-send/preview?limit=5` → 预览自动发送候选与 AI 开场白，**绝不发送**：
  `{"items": [{item_id, title, price, seller_id, score, greeting}], "count": 3}`。
- `POST /api/chat/auto-send/run` → 手动触发一轮自动发送（每轮最多 1 条，仍受总开关/额度/风控约束）。

`POST /api/items/review` body `{"item_ids": ["1094..."], "limit": 8}`

手动批量 AI 复核当前列表：只挑「没 `ai_delta` 或复核过期」的条目，一批最多 12 条（默认 8），
逐条调用大模型并写回合成分，完成后通过 `/api/events` 推送 `items_changed`。
不访问闲鱼；无 Key 时返回 400。返回 `{"started": true, "queued": 4}`；
全部都有最新复核时返回 `{"started": false, "queued": 0, "reason": "..."}`。

`POST /api/items/recheck?limit=15` → `{"started": true, "queued": 15, "remaining": 45}`

后台复核在售状态。单批默认 15 条（上限 15），每账号每日默认 60 条
（`recheck_batch_limit` / `recheck_daily_budget`），已复核过的 12 小时内不会重复计入。
有扫描在跑或上一次复核未结束时返回 409；当日额度用完返回 429。
这样避免连着点把几百条详情一次性打出去。完成后通过 `/api/events` 推送 `items_changed`。

## 运行 / 账号 / 设置

- `GET /api/runs?limit=30` → `[{"id","watch_id","watch_name","keyword","started_at","finished_at","found","new_items","scored","alerted","status","error","stats"}]`
- `GET /api/accounts` → `[{"id","name","status","last_ok_at","last_error","logged_in","has_state","risk_strikes","cooldown_remaining"}]`
- `POST /api/accounts/{name}/login` → 打开扫码窗口，返回 `{"started": true}`
- `GET /api/accounts/{name}/status` → `{"pending": bool, "logged_in": bool, "detail": "..."}`
- `POST /api/accounts/{name}/import` body `{"path": "/abs/path.json"}`
- `GET /api/settings` → 键值对 + `has_llm_key`（密钥不回传）；`llm_auto="0"` 为纯手动，`"1"` 才在闲时（没有扫描/评分时）自动复核**目前在跑的关注**下所有从未复核的在售商品（全部复核，按分数从高到低，每次最多 `llm_top_n` 条；结论过期的商品不自动重跑，留给手动复核）；`contact_enabled="0"` 时禁止发消息。`search_provider` 默认 `deepseek`（复用 `has_llm_key`），`has_search_key` 只对博查/Tavily/Serper 有意义。推送只看合成分是否过线，不再用独立 AI 结论拦截。打开自动复核且该关注开了 AI 时，扫描阶段不推，等复核并进总分后再看门槛。`notify_channels` 可含 `desktop`（Windows 当前桌面系统通知 + 提示音）。
- `POST /api/notify/test` → 按当前渠道试发一条；没勾渠道返回 400。`{"ok": true, "results": {"desktop": true}}`
- `llm_competitor_n`：每次复核带几条同规格竞品进 prompt（1–8，默认 6）
- `llm_vision_enabled="1"`：是否把实拍图发给多模态模型；`llm_max_images` 控制张数（0–5，默认 3）
- `seller_profile_pages="2"` / `seller_profile_ttl_hours="24"` / `seller_profile_budget="8"`：
  AI 复核前补卖家在售/评价的页数、缓存时长、每次闲时自动复核上限。手动点复核不受预算限制。
- `recheck_batch_limit="15"` / `recheck_daily_budget="60"`：手动复核单批与每日额度
- `PUT /api/settings` body `{"values": {...}}`
- `GET /api/sellers/{seller_id}`
- `GET /api/health` → 另含 `pid`、`restarting`、`contact`、`chat_monitor`、`chat_unseen`
- `POST /api/system/restart` → `{"ok": true, "restarting": true}`，关掉当前进程再拉起新的 `hunter serve`（改过 Python 后用这个）

## 实时日志

`GET /api/events` → SSE，`data: {"ts":"10:41:02","level":"info|ok|warn|error|score","msg":"...","watch":"...","run":3,"score":82}`

商品库会在收到 `items_changed: true` 的事件后自动刷新（在售复核完成、扫描归档了已售商品时会带这个字段）。

EventSource 会自动重连；页面打开后先补发最近 50 条。

`GET /api/logs?limit=200` → 同样的数组（用于首屏）。
