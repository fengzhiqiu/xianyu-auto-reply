import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from common.services.item_service import ItemService
from common.services.xianyu_seller_item_client import SellerItemInfoManager


class SellerStockSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Mock()
        self.session.commit = AsyncMock()
        self.session.rollback = AsyncMock()
        self.service = ItemService(self.session)
        self.account = SimpleNamespace(account_id="seller", id=42, owner_id=27)
        self.manager = SellerItemInfoManager("seller", "")
        self.service._resolve_item_fetch_manager = AsyncMock(return_value=self.manager)
        self.service._resolve_account_fetch_user_id = Mock(return_value="seller")
        self.service._get_existing_item_map = AsyncMock(return_value={"first": object(), "last": object()})
        self.service.save_fetched_items = AsyncMock(return_value=(1, 0))

    async def test_short_seller_page_with_next_page_still_fetches_next_page(self):
        self.manager.get_item_list_info = AsyncMock(side_effect=[
            {"success": True, "items": [{"id": "first"}], "has_more": True},
            {"success": True, "items": [{"id": "last"}], "has_more": False},
        ])
        self.service._reconcile_seller_availability = AsyncMock()

        result = await self.service._fetch_all_items_from_account_impl(
            self.account, stop_when_page_all_existing=True
        )

        self.assertEqual(result["total_count"], 2)
        self.service._reconcile_seller_availability.assert_awaited_once_with(
            self.account, {"first", "last"}
        )

    async def test_partial_or_failed_snapshot_does_not_mark_goods_off_sale(self):
        self.service._reconcile_seller_availability = AsyncMock()
        for max_pages, second_page in ((1, None), (None, {"success": False, "message": "failed"})):
            self.manager.get_item_list_info = AsyncMock(side_effect=[
                {"success": True, "items": [{"id": "first"}], "has_more": True},
                second_page,
            ])
            await self.service._fetch_all_items_from_account_impl(self.account, max_pages=max_pages)
        self.service._reconcile_seller_availability.assert_not_awaited()

    async def test_missing_item_keeps_catalog_settings_and_hides_stale_stock(self):
        item = SimpleNamespace(
            id=1, item_id="missing", title="古文观止", price="0.50",
            metadata_json={
                "detail": json.dumps({"source": "seller", "quantity": 1, "item_status_desc": "在卖"}),
                "ai_context": {"description": "完整介绍"}, "multi_quantity_delivery": True,
            },
            ai_prompt="商品提示词", is_polished=False, created_at=None, updated_at=None,
        )
        result = Mock()
        result.scalars.return_value.all.return_value = [item]
        self.session.execute = AsyncMock(return_value=result)
        await self.service._reconcile_seller_availability(self.account, {"first"})
        view = self.service._serialize_item(item, "seller", has_card=True)

        self.assertEqual(view["item_status_desc"], "非在售")
        self.assertEqual(view["item_quantity"], "")
        self.assertTrue(view["multi_quantity_delivery"])
        self.assertEqual(view["ai_prompt"], "商品提示词")
        self.assertEqual(item.metadata_json["ai_context"], {"description": "完整介绍"})
        self.session.commit.assert_awaited_once()

    async def test_malformed_platform_response_is_not_a_complete_empty_snapshot(self):
        with patch("common.services.xianyu_seller_item_client.mtop_call",
                   AsyncMock(return_value={"success": True, "res": {"data": {"data": {}}}})):
            result = await self.manager.get_item_list_info(1, 20)
        self.assertFalse(result["success"])
