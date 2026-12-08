"""闲鱼数据接口：搜索 / 详情 / 卖家主页。

每次真正打开页面前都会先扣一次预算（见 hunter/goofish/budget.py）：
间隔决定「多快」，预算决定「一天一共多少」。配额用尽抛 BudgetExhausted，
由调用方优雅收尾，不换路径继续打网关。
"""
from __future__ import annotations

from typing import Optional

from hunter.goofish import budget, parsers
from hunter.goofish.query import SearchQuery
from hunter.goofish.session import (
    SELLER_HEAD_API,
    SELLER_ITEM_API,
    SELLER_RATE_API,
    BrowserHub,
)
from hunter.models import ItemCard, ItemDetail, SellerInfo


class GoofishAPI:
    def __init__(self, hub: BrowserHub, account: str) -> None:
        self.hub = hub
        self.account = account

    async def search_page(self, query: SearchQuery, page: int = 1) -> list[ItemCard]:
        # 页面驱动：让闲鱼页面自己发搜索、我们只拦响应。
        # 前端改签名方式时直调会静默失效，这条路仍可用。
        budget.reserve("search", self.account)
        payload = await self.hub.page_search(
            self.account,
            query.keyword,
            personal_only=query.personal_only,
            free_shipping=query.free_shipping,
            page_no=page,
        )
        return parsers.parse_search_page(payload, page)

    async def detail(self, item_id: str) -> Optional[ItemDetail]:
        budget.reserve("detail", self.account)
        payload = await self.hub.page_detail(self.account, str(item_id))
        if payload is None:
            # 页面没发出详情请求就当没有。直调 mtop 会稳定 TIMEOUT，
            # 再升成风控会把整号打进冷却。
            return None
        return parsers.parse_detail(payload)

    async def detail_probe(self, item_id: str) -> tuple[Optional[ItemDetail], str]:
        """在售状态复核：只走页面驱动，带回原始返回码。

        拿不到响应就当作「这次判断不了」，下一轮再说。
        复核和评分共用同一本详情页预算——都是「打开一个商品页」。
        """
        budget.reserve("detail", self.account)
        payload = await self.hub.page_detail(self.account, str(item_id), wait_ms=15_000)
        if payload is None:
            return None, ""
        ret_text = " ".join(str(part) for part in (payload.get("ret") or []))
        return parsers.parse_detail(payload), ret_text

    async def seller_head(self, seller_id: str) -> Optional[SellerInfo]:
        budget.reserve("seller", self.account)
        payload = await self.hub.soft_call(self.account, SELLER_HEAD_API, {"userId": str(seller_id)})
        return parsers.parse_seller_head(payload) if payload else None

    async def seller_profile(self, seller_id: str, *, pages: int = 2) -> Optional[dict]:
        """只给过线/AI 复核的商品补在售列表和评价，失败当没有。"""
        pages = max(1, min(int(pages or 2), 3))
        listings: list[dict] = []
        ratings: list[dict] = []
        fetched = False
        more_items = True
        more_rates = True
        for page in range(1, pages + 1):
            if more_items:
                payload = await self.hub.soft_call(
                    self.account,
                    SELLER_ITEM_API,
                    {"needGroupInfo": True, "pageNumber": page, "userId": str(seller_id)},
                )
                if payload is not None:
                    fetched = True
                    batch, more_items = parsers.parse_seller_items(payload)
                    listings.extend(batch)
                else:
                    more_items = False
            if more_rates:
                payload = await self.hub.soft_call(
                    self.account,
                    SELLER_RATE_API,
                    {"pageNumber": page, "userId": str(seller_id), "rowsPerPage": 20},
                )
                if payload is not None:
                    fetched = True
                    batch, more_rates = parsers.parse_seller_ratings(payload)
                    ratings.extend(batch)
                else:
                    more_rates = False
            if not more_items and not more_rates:
                break
        if not fetched:
            return None
        stats = parsers.seller_reputation(ratings)
        return {
            "listings": listings[:40],
            "ratings": ratings[:40],
            "summary": parsers.seller_story(listings, ratings, stats),
            **stats,
        }
