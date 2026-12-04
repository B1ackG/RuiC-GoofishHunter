# 接口笔记：搜索、详情与风控边界

这份笔记记录闲鱼网页端接口的调用方式、参数编码和踩过的坑。
所有结论都来自本机真实页面调试（2026-11-15），代码在 `hunter/goofish/`。

## 1. 端点

主机：`https://h5api.m.goofish.com/h5/<api>/1.0/`

| 用途 | API | 关键参数 |
|---|---|---|
| 搜索 | `mtop.taobao.idlemtopsearch.pc.search` | `data` 为 JSON 字符串，含关键词、分页、筛选 |
| 详情 | `mtop.taobao.idle.pc.detail` | `{"itemId":"..."}` |
| 卖家头部 | `mtop.idle.web.user.page.head` | `{"userId":"..."}` |
| 卖家商品 | `mtop.idle.web.xyh.item.list` | `{"userId":"...","pageNumber":1,"needGroupInfo":true}` |
| 卖家评价 | `mtop.idle.web.trade.rate.list` | `{"userId":"...","pageNumber":1,"rowsPerPage":20}` |

卖家商品/评价只在 AI 复核前用 `soft_call` 补，失败当没有，不挡打分。结果缓存在 `sellers.profile_json`，默认 24 小时。

## 2. 搜索请求体

```json
{
  "pageNumber": 1,
  "keyword": "vivo x200 pro",
  "fromFilter": true,
  "rowsPerPage": 30,
  "sortField": "create",
  "sortValue": "desc",
  "propValueStr": {
    "searchFilter": "priceRange:2000,3000;quickFilter:filterPersonal,filterFreePostage;"
  },
  "searchReqFromPage": "pcSearch",
  "extraFilterValue": "{}",
  "userPositionJson": "{}"
}
```

筛选条件的编码规则（逐项在页面里核对过）：

| 条件 | `searchFilter` 片段 |
|---|---|
| 个人闲置 | `quickFilter:filterPersonal;` |
| 包邮 | `quickFilter:filterPersonal,filterFreePostage;` |
| 最低价 2000 | `priceRange:2000,undefined;quickFilter:...;` |
| 价格 2000–3000 | `priceRange:2000,3000;quickFilter:...;` |
| 最新发布 | `sortField=create, sortValue=desc, fromFilter=true` |
| 价格升序 | `sortField=price, sortValue=asc` |

多个条件用 `;` 连接，`priceRange` 排在 `quickFilter` 前面。空条件是空字符串，仍然带 `propValueStr` 字段。

参数拼装实现：`hunter/goofish/query.py`（有单测逐字锁住格式）。

## 3. 列表卡字段

搜索结果 `data.resultList[]`，每条的 `data.item.main` 下：

| 位置 | 字段 |
|---|---|
| `exContent` | `itemId`、`title`、`price`（富文本节点数组）、`area`、`userNickName`、`picUrl`、`oriPrice` |
| `clickParam.args` | `seller_id`、`publishTime`（毫秒）、`wantNum`、`tag`（如 `freeship/credit-6`）、`cCatId`、`id` |
| `targetUrl` | `fleamarket://...`，需替换成 `https://www.goofish.com/...` |

价格是 `[{text:"¥"},{text:"2700"}]` 这样的节点数组，拼起来再转数字。

## 4. 详情里被低估的字段

`data.itemDO` 除了标题/价格，还有：

- `itemLabelExtList`：**结构化标签**，`propertyText` 是「成色 / 存储容量 / 运行内存 / 版本 / 拆修和功能 / 品牌 / 型号」，`valueText` 是值。
  成色、规格、版本、拆修这些不用从描述里猜，直接读。
- `desc`：卖家原文描述，风险词主要从这里扫。
- `gmtCreate`、`wantCnt`、`browseCnt`、`collectCnt`、`soldCnt`、`quantity`、`bargained`、`transportFee`、`itemStatusStr`、`imageInfos`。

`data.sellerDO` 有：

- `userRegDay`（注册天数）、`itemCount`（在售数）、`replyRatio24h`、`newGoodRatioRate`
- `zhimaAuth`、`identityTags`（实名认证）、`levelTags`、`city`、`sellerItems`
- `idleFishCreditTag.trackParams.sellerLevel`（信用等级数字）

卖家主页头部接口补充：`ylzTags` 里的 `卖家信用极好/优秀` 文案、`ipLocation`、评价总数。

在售列表走 `data.cardList[].cardData`（`id` / `title` / `priceInfo.price` / `itemStatus` 0=在售 1=已售，`nextPage` 表示还有没有下一页）。
评价同样是 `cardList[].cardData`（`feedback` / `rate` 1 好评 0 中评 -1 差评 / `rateTagList[0].text` 区分评价了卖家还是买家）。

## 4.1 预热停留与指纹

冷启动会先打开首页停一两秒并轻滚一下，再让页面自己发一次搜索。不要一开浏览器就直调 mtop。

抓取指纹写在 `{account}.fp.json`，不进 Playwright `storage_state`（后者会把扩展快照里的 env 冲掉）。扫码是桌面窗、扫描是移动端 UA，桌面指纹不能套到无头移动端上。扩展导入时只有 User-Agent 看起来像手机才会当成扫描指纹。

## 5. 返回码与处理

`ret` 形如 `["SUCCESS::调用成功"]`。

| 返回 | 含义 | 处理 |
|---|---|---|
| `RGV587_ERROR::SM` | 风控拦截 | 停止该轮，冷却后再试 |
| `FAIL_SYS_USER_VALIDATE` | 要过验证 | 停止，提示人工处理 |
| `FAIL_SYS_TRAFFIC_LIMIT` | 限流 | 停止并降低频率 |
| `FAIL_SYS_TOKEN_EXOIRED` / `TOKEN_EMPTY` | token 过期 | 刷新页面重取 `_m_h5_tk` 后重试一次 |
| `FAIL_BIZ_*` | 业务参数错误 | 记录，不重试 |
| `TIMEOUT::接口超时` | 见第 6 节 | — |

## 6. 三条硬约束（实测）

1. **裸 HTTP 直连会被拦**：带 cookie 手算 `sign` 直接 POST，返回 `RGV587_ERROR::SM`。
   可靠做法是页面驱动：导航 `/search?q=…`、拦截页面自己发出的请求；直调只作兜底。
2. **无头要移动端仿真 + 页面驱动**：无头上下文要带移动端 UA、`is_mobile`/`has_touch`，
   桌面 UA 的登录页会判「非法访问」。页面内直调在 2026-11-15 复测已失效
   （请求缺少签名参数，稳定 `TIMEOUT::接口超时`），不要把它当主路径。
3. **`type` 必须小写 `post`**：传 `POST` / `ORIGINALJSON` 会得到 `UNEXCEPT_REQUEST::错误的请求类型`。

## 7. 调用姿势

```js
await window.lib.mtop.request({
  api: 'mtop.taobao.idlemtopsearch.pc.search',
  v: '1.0', type: 'post', dataType: 'json',
  data: { /* 上面那份 JSON */ }
})
// → {ret: ['SUCCESS::调用成功'], data: {resultList: [...30 条...]}}
```

单次调用约 0.3–0.8 秒。30 条详情 + 30 条搜索约 20–40 秒；详情缓存后一轮 3–4 秒。

## 8. 自保策略

- 每次调用间隔 0.35 秒 + 抖动
- 详情并发 3
- 同时最多 2 个关注在跑
- 命中验证码/限流立即停止，不换号硬刚
- 每个账号一个浏览器 profile，跨进程文件锁防止并发抢占

