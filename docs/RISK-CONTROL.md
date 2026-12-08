# 风控预算与节奏

> 风控不看你在算什么，只看你在多久之内开了多少个页面。
> 本文把「评分」还原成它在网络上的真实形状，并给出分层方案：先收敛分母，再管住总量，再修饰节奏，最后才谈队列和止损。

参考实现：`D:\Tool\BossHunter`（求职 Agent，保守发送 + 页面预算）、`D:\Tool\ai-goofish-monitor`（同类闲鱼监控，任务熔断 + 账号轮换）。两个项目的取舍见第 2 节，照抄不得的地方见第 6 节。

---

## 0. 暴露面只有一个数字

评分本身是本地算术，不产生请求。但「给一条待评分商品打分」在 `pipeline.py:321` 的 `_score_one` 里必须先有详情：

```
没详情 / 详情超过 detail_ttl_hours(24h)
  → api.detail()  →  session.page_detail()
  → 新开 page → goto goofish.com/item?id=…（整页导航）
  → 拦 DETAIL 响应 → 立即 page.close()
```

一条待评分 = 一次页面打开。2 页 × 30 条 = 60 条待评分 = **60 次「开页→关页」**，按当前 `_throttle` 1.2s + `uniform(0.8, 2.0)` 是 3–5 分钟内打完。

所以整个系统的风控暴露面可以归约成一个数字：**单位时间内打开的商品详情页数**。所有优化都在压这个数，或者让它看起来不像机器开的。

---

## 1. 两个参考项目里真正值得抄的机制

### 1.1 BossHunter

| 机制 | 位置 | 做法 | 能解决什么 |
|---|---|---|---|
| `RequestThrottle` | `src/bosshunter/throttle.py:12` | 高斯延迟（mean=(min+max)/2，σ=(max-min)/4）+ 5% 概率再加 2–5s（模拟犹豫）+ 滑动窗口突发惩罚：15s 内 ≥3 次加 1.2–2.8s，45s 内 ≥6 次加 4–7s | 现在 `uniform(0.8,2.0)` 的方差太小，检测方看间隔分布几乎是一条直线；高斯 + 长尾才有「人味」 |
| `PlatformAccessGuard` | `src/bosshunter/platform_safety.py:25` | 日预算（全站 1100 页 / 搜索 60 页 / 详情 900 页）+ `reserve()` **导航前预扣** + `lock()` 写库的持久安全锁（带过期分钟数） | 现在只有「最小间隔」，没有「总量上限」；`reserve` 预扣保证失败也记账，不会因为异常少算 |
| `SendWindowChecker` | `throttle.py:105` | 只在配置的时间窗内动作，窗外直接返回 `outside_window` | 凌晨 3 点还在开商品页，是最便宜的一条破绽 |
| `ProgressiveBackoff` | `throttle.py:179` | 连续错误 1/2/3 次 → 暂停 60s / 120s / 30min | 现在的退避只有「命中风控后 15m/1h/4h/12h」，没有「未命中但一直失败」的中间档 |
| `should_take_day_off(0.05)` | `throttle.py:205` | 5% 概率整天不跑 | 完全等距的「每天同一时刻全量重扫」是机器特征 |
| `CityYieldTracker` | `collection/city_yield.py:30` | 预热 10 分钟后，每 5 分钟看一次窗口内新增；<5 条判定 `low_yield`，直接放弃该城市 | 低产关注仍在每轮全量扫，是纯浪费预算 |
| `browse_before_greet` | `executor/sender.py:793` | 发送前先「浏览」15–30 秒 | 现在详情页收到响应就 `close()`，生命周期可能只有 1–2 秒 |
| `scoring_run_store` | `src/bosshunter/scoring_run_store.py` | 评分任务有 `remaining_job_ids`、`paused` 可恢复、进程重启自动标 paused | 直接对应本项目的雪球问题 |

### 1.2 ai-goofish-monitor

| 机制 | 位置 | 做法 | 能解决什么 |
|---|---|---|---|
| `FailureGuard` | `src/failure_guard.py:155` | 任务级熔断：连续失败 3 次 → 暂停 24h，同一天最多通知一次，检测到 cookie 文件更新自动恢复 | 比账号级冷却更细：单个关注坏了不该让整个账号停摆，反之账号被冷却时也不该让每个关注各撞一次 |
| 风控即终止 | `src/scraper.py:1325` | 命中 `FAIL_SYS_USER_VALIDATE` → 长休眠 3–60s 后**安全退出**，不做轮换重试 | 与本项目 PROTOCOL 第 8 节一致，值得在代码里再确认一遍没有隐式重试 |
| 搜索层筛选 | `src/scraper.py:797` | 新发布时长、省/市/区三级区域，在搜索阶段就缩小结果集 | **减少分母永远比节流有效**，本项目缺发布时间筛选 |
| `RotationPool` | `src/rotation.py:14` | 账号 / 代理池 + 黑名单 TTL 300s | 见第 6 节：明确不抄 |

---

## 2. 对照：当前实现的位置

| 能力 | 现状 | 差距 |
|---|---|---|
| 最小调用间隔 | `_throttle` 固定 1.2s + `uniform(0,0.15)` 抖动（`session.py:1163`） | 方差不足，没有突发惩罚 |
| 页面级间隔 | `page_detail` 前 `uniform(0.8,2.0)`（`session.py:786`） | 有，但导航后无停留 |
| 每日预算 | 无 | 缺 |
| 预扣记账 | 无 | 缺 |
| 持久安全锁 | `accounts.cooldown_until` + 内存 `_cooldown_until` | 有冷却，但没有「预算」维度；锁只管「被打之后」 |
| 评分队列 | `pending` 每轮现算全量（`pipeline.py:268`） | 无断点、无优先级，冷却后必然补课 |
| 失败熔断 | 无（只有风控退避） | 缺关注级熔断 |
| 低产止损 | 无 | 缺 |
| 时段窗 | 无（只有通知静默时段） | 缺 |
| 观测 | run 里有 found/new/scored/alerted | 没有 detail 调用数、预算余额、间隔分布 |

---

## 3. 方案：五层，从分母到节奏

每层都能独立上线，但收益递减：L0 最狠，L1 最稳，L2 只是锦上添花。

### L0 收敛分母——让「需要评分」变少

这是唯一能从根上解决问题的层。现在 `pending` 的判定是「没分就抓详情」，等于把「先便宜后精细」的原则只用在了 AI 层，没有用到网络层。

**做三件事：**

1. **搜索层加发布时间筛选。**本项目已有 `priceRange` / `quickFilter` 的请求体拼装经验（`query.py:33`）。在页面上点一次「新发布 1 天」抓下 `searchFilter` 的值，固化进 `SearchQuery`，新增 `publish_days: Optional[int]`。老货（>7 天）本来就会被新鲜度打到 -25 以下，没必要为它花一次详情。
2. **卡片级预分。**新增 `scoring/prefilter.py`：只用卡片字段（标题、价格、想要人数、发布时长、以及本地属性判定）算一个 0–100 的粗分：

   ```
   预分 = 50
        + 价格粗分（对 p25 的偏离，样本不足记 0）
        + 新鲜度粗分（复用 rules.py 的档位表）
        - 标题风险词（进水/有锁/非原装/空盒/配件…）
        - 属性不匹配（复用 parsers 的归一化与三态判定）
   ```

   预分低于 `prefilter_floor`（默认 45，低于「观望」下限）的直接不入详情队列，只入库当**卡片档**记录，界面标注「未抓详情」。

3. **风险词先说 no。**命中「进水 / 有锁 / 非原装 / 空盒 / 驱动板」这类硬伤的，标题里就能判，不需要开详情验证——反正结论都是放弃。

**预期**：新关注首轮详情量 60 → 12–18。这一层单独上线，风控频率就能降一个量级。

**取舍**：预分必然有漏判（详情里才有的成色标签、卖家信息拿不到）。所以预分不过线的条目**不丢弃**，保留在库里，价格降了或后续预算宽裕时可以补抓。

### L1 预算——给「打开页面」这件事装上水表

照 `PlatformAccessGuard` 的形状做，实现在 `hunter/goofish/budget.py`：

```python
def reserve(kind: str, account: str = "", *, limit: int | None = None) -> None:
    """导航前先记账。配额用尽抛 BudgetExhausted。"""
    cursor = conn.execute(
        """INSERT INTO page_access(day, account, kind, count) VALUES (?, ?, ?, 1)
           ON CONFLICT(day, account, kind) DO UPDATE SET count = count + 1
           WHERE count < ?""",
        (day, account, kind, cap),
    )
    if cursor.rowcount == 0:
        raise BudgetExhausted("detail", used, cap)
```

- **表**：`page_access(day, account, kind, count)`，主键 `(day, account, kind)`，一条 UPSERT 同时完成「判断 + 记账」，不需要先读后写。
- **不带单独的锁表**：`accounts.cooldown_until` 已经是持久锁（重启后继续生效），再建一张 `safety_lock` 只是把同一个状态存两遍。风控冷却复用现有的 `account_risk_bump`。
- **三类配额**（环境变量）：`HUNTER_DAILY_SEARCH_BUDGET=200`、`HUNTER_DAILY_DETAIL_BUDGET=300`、`HUNTER_DAILY_SELLER_BUDGET=40`，按账号 + **本地**自然日计数（不用 SQLite 的 UTC 日期，否则北京的凌晨会被算成前一天）。
- **预扣制**：`reserve()` 写在 `hunter/goofish/api.py` 的 `search_page` / `detail` / `detail_probe` / `seller_head` 里，**导航之前**调用。异常路径也记账——宁可少做一次，不要因为失败而漏算。
- **记账坏了就放行**：表还没建、库被锁时返回而不是拦死。预算是保护措施，不该成为新的故障点；真正的兜底仍然是调用间隔和风控退避。
- **耗尽不报错**：抛 `BudgetExhausted`，`_collect` / `_score_all` / `_sweep_status` / `recheck_status` 各自优雅收尾，本轮正常结束，下一轮自然继续。

默认值怎么定：单个关注首轮约 60 条待评分。300/天意味着**即使 5 个关注同时首轮全量，也要摊到 2 天**。这个「不够用」是故意的——预算的意义就是逼系统做取舍。

### L2 节奏——把间隔做成分布，把停留做出来

1. **换掉 `_throttle`。**`session.py:1163` 的固定间隔改成高斯采样 + 突发惩罚 + 5% 长停顿，参数按本项目调小：

   ```python
   mean, std = 1.8, 0.5
   if random.random() < 0.05:       # 5% 走神
       base += random.uniform(3.0, 8.0)
   burst = 1.5 if 最近15s ≥3 次 else 6.0 if 最近45s ≥6 次 else 0
   ```

2. **详情页停留。**`page_detail` 拿到响应后不要立刻 `close()`：`sleep(uniform(2.5, 5.0))` + 滚 1–2 次（`mouse.wheel` 或 `window.scrollBy`）再关。**请求数一个不加**，但页面生命周期从 1s 变成 5s，这是性价比最高的一条行为修饰。

3. **时段窗。**`HUNTER_ACTIVE_HOURS=08:00-24:00`，窗外只做 AI 复核和展示，不打网关。凌晨的自然人流量本来就低，异常的绝对量更容易被注意。

### L3 队列——断点续评，禁止补课

雪球的根因在 `pipeline.py:268`：`pending` 每轮从「未评分」重新算，所以命中风控跳过的那批，下一轮必然一次性补回来。

**改成持久队列：**

```
score_queue(item_id, watch_id, priority, state, attempts, reason, enqueued_at)
state: pending | done | skipped
```

每轮流程（`pipeline._score_all`）：

1. `_enqueue()`：把「没评过分」和「本轮新上/降价」的条目放进队列，同时算一个 `priority`（只卡片字段：价格相对 p25 的位置、发布时长；不联网）；
2. `queue_prune()`：本轮搜索结果里已经不存在的条目置 `skipped`，别让它们永远占队头；
3. `queue_pick(limit=per_round_details)`：按 `priority DESC, enqueued_at ASC` 取**前 N 条**，N 默认 12（`settings.per_round_details`）；
4. 消费完 N 条就结束本轮，不管队列还剩多少；
5. 命中风控/登录失效 → 当前条留在 `pending`，剩余**保持 pending**，本轮结束；
6. **冷却恢复后的第一轮同样只做 N 条**——这一条是雪球的直接解药，`test_risk_does_not_catch_up_on_next_round` 盯着它。

两个必须守住的细节：

- **单轮抓不到任何结果时不清队列**。搜索被预算截断或页面抽风时 `cards` 为空，那不是「商品下架了」，只是这一轮没看见它们；照常清空会把积压整块丢掉。
- **本轮没轮到的条目不许先算分**。旧逻辑里「没有分」的条目一定会被抓详情；现在它们会留在队列里，此时不能拿列表卡片上那几个字段凑一个分数出来——那等于把没验证过的东西推给人。缓存重算只认「已经评过分」的条目。

失败重试有上限（`queue_fail`，3 次）——没有上限的话，一条坏数据会永远排在队头，把每轮的详情额度吃掉一个。

**收益**：预算不变的前提下，一轮的请求量从「积压量」变成一个常数。积压只会让队列变长，不会让某一轮的密度变高。

### L4 止损——低产就降频，坏了就停

1. **关注级熔断**（借 `FailureGuard`）：单个关注连续 3 轮抛异常 → `next_run_at` 推后 24h，当天只提醒一次。别让一个坏关注每分钟撞一次墙。
2. **低产降频**（借 `CityYieldTracker`）：连续 3 轮 `new=0` 且累计详情调用 >30 → `interval_sec ×= 2`（上限 4 倍），界面标「低产关注，已自动降频」。
3. **strikes 改衰减**：现在 `_risk_clear` 在成功跑完一轮就清零（`pipeline.py:208`），等于「刚出冷却 → 跑一轮成功 → 清零 → 又放开试探」。改成每成功一轮 `strikes -= 1`（下限 0），让账号带着历史分慢慢恢复。
4. **并发降到 1**：`scheduler.py:14` 的 `max_parallel=2` 建议默认改 1。单账号的配额是固定的，两个关注并发只是把同一个配额切得更碎，同时把突发密度翻倍。需要覆盖更多关键词时，靠缩短单轮时长（L0 + L3）来实现，不靠并发。

### L5 观测——没有指标就是盲调

每轮 run 记录并展示：`search_calls / detail_calls / seller_calls / budget_left / risk_hits / 间隔中位数与标准差`。

界面「运行」页加一条今日预算进度条。四个核心指标：

| 指标 | 看什么 |
|---|---|
| detail 调用/天 | 是否贴着预算上限跑 |
| 风控次数/周 | 方案是否真的有效 |
| detail → 过线率 | 预分门槛是否合理（目标 >25%） |
| 间隔标准差 | 节奏是否还是直线 |

---

## 4. 落地顺序

| 阶段 | 内容 | 验收 |
|---|---|---|
| 1 ✅ | L1 预算 + L3 队列 + 禁止补课（已实现） | 构造 60 条积压，单轮 detail ≤ 12；冷却恢复后首轮 ≤ 12（`test_risk_does_not_catch_up_on_next_round`） |
| 2 | L2 节奏（高斯 + 突发惩罚 + 停留） | 间隔 P10 ≥ 1.2s、标准差 ≥ 0.4s；页面生命周期中位数 ≥ 3s |
| 3 | L0 预分 + 发布时间筛选 | 新关注首轮 detail 下降 ≥ 60%，detail→过线率 ≥ 25% |
| 4 | L4 止损 + L5 观测 | 低产关注 3 轮内自动降频；预算条可见 |
| 5 | 可选：真实 Chrome CDP | 见第 6 节，先评估再动 |

阶段 1 是必须的，它同时解决「量大就炸」和「越炸越容易炸」两个问题；阶段 2、3 是锦上添花但成本很低；阶段 4、5 可以慢慢来。

---

## 5. 配置项（新增）

| 变量 | 默认 | 说明 |
|---|---|---|
| `HUNTER_DAILY_DETAIL_BUDGET` | `300` | 每日详情页配额（环境变量，进程级） |
| `HUNTER_DAILY_SEARCH_BUDGET` | `200` | 每日搜索页配额 |
| `HUNTER_DAILY_SELLER_BUDGET` | `40` | 每日卖家主页配额 |
| `settings.per_round_details` | `12` | 单轮最多抓几条详情（库里的设置，可在线调） |
| `HUNTER_PREFILTER_FLOOR` | `45` | 卡片预分门槛，低于此值不抓详情（阶段 3） |
| `HUNTER_ACTIVE_HOURS` | `08:00-24:00` | 允许访问网关的时段（阶段 2） |
| `HUNTER_JITTER_MEAN` / `_STD` | `1.8` / `0.5` | 调用间隔的分布（阶段 2） |

日预算放环境变量、单轮条数放库设置，是刻意的：**单轮条数是调度策略**（改完下一轮就生效），
**日预算是账号级油门**（跟进程一起启动、重启才换），两者不该混在一个地方改。

`detail_ttl_hours` 建议 24h → 72h：价格或描述变化本身就会触发重抓（`_persist` 的 `price_changed`），24h 全量刷新等于每天人为制造一次波峰。

---

## 6. 明确不抄的部分

**账号轮换 / 代理池（`rotation.py`）。** 这是 `ai-goofish-monitor` 的核心卖点之一，但和本项目 PROTOCOL 第 8 节「命中验证码/限流立即停止，不换号硬刚」直接冲突。理由不是道德，是有效性：闲鱼的风控是账号 + 设备指纹 + 行为三维打分，换 IP 解决不了行为维度；换号会把风险扩散到多个账号，而一个账号被打的代价（登录态失效、需要重新扫码）远高于收益。`HUNTER_PROXY` 保留给用户自建出口，不做自动轮换。

**多任务并发扫描。** 见 L4 第 4 条。并发在单账号场景下是负优化。

**用真实 Chrome 的 CDP 接入（BossHunter 的做法）。** 指纹层面确实更真——它就是用户自己的浏览器。但本项目 PROTOCOL 第 6 节实测过：桌面 UA 的登录页会判「非法访问」，必须走移动端仿真。直接照搬会把已经验证过的移动端路径推倒重来，风险大于收益。**只有页面驱动整体失效时，才作为备选方案评估。**

**UI 点击式筛选（`ai-goofish-monitor` 的做法）。** 本项目已经用请求体直接拼筛选参数（`query.py`），这条路更快也更稳。参考它是为了知道「闲鱼支持哪些筛选维度」，不是为了改回点击式。

---

## 7. 一句话总结

不要试图「更聪明地绕过风控」，要把「必须打开多少页面」这件事本身降下来：
**预分砍掉 70% 的详情、预算封住每天的绝对量、队列封住每一轮的密度、分布和停留让节奏像人、熔断让坏情况不扩大。**
