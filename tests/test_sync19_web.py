"""Run with the backend-web and common source roots. All persistence is ephemeral."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.services import order_full_sync_store as store
from app.services.auth import AuthService
from app.core.security import decode_token
from app.services.login_session_service import (
    load_login_session_user,
    revoke_login_sessions,
)
from app.services.chat_new.im_client import GoofishImClient, ImRequestRejected
from common.db.login_session_schema import ensure_login_session_schema
from common.db.order_full_sync_schema import ensure_order_full_sync_schema
from common.models.user import User
from common.models.xy_account import XYAccount
from common.models.xy_order import XYOrder
from common.services.order_service import OrderService
from common.services.order_sync_result import OrderSyncResult, order_sync_outcome
from common.services.order_sync_lock import run_with_order_sync_lock, OrderSyncLockError


class SyncWeb(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def test_upgrade_preserves_users_twice(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("CREATE TABLE xy_users(id INTEGER PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO xy_users VALUES (12)"))
            for _ in range(2):
                await ensure_login_session_schema(conn)
                await ensure_order_full_sync_schema(conn)
            self.assertEqual(
                (await conn.execute(text("SELECT * FROM xy_users"))).one(), (12, None)
            )

    async def test_revoke_access_refresh_and_relogin(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(User.__table__.create)
        async with self.sessions() as session:
            user = User(
                id=1, username="local", email="x@example.org", password_hash="test"
            )
            session.add(user)
            await session.commit()
            auth = AuthService(session)
            access, refresh = (
                auth.create_access_token(user),
                auth.create_refresh_token(user),
            )
            for token in (access, refresh):
                await load_login_session_user(session, decode_token(token))
            await revoke_login_sessions(session, access)
            for token in (access, refresh):
                with self.assertRaises(ValueError):
                    await load_login_session_user(session, decode_token(token))
            fresh = auth.create_access_token(user)
            await load_login_session_user(session, decode_token(fresh))
            user.password_hash = "changed"
            await session.commit()
            with self.assertRaises(ValueError):
                await load_login_session_user(session, decode_token(fresh))

    async def test_receipt_owner_claim_and_replay(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(XYAccount.__table__.create)
            await ensure_order_full_sync_schema(conn)
        async with self.sessions.begin() as session:
            session.add(
                XYAccount(
                    id=1,
                    account_id="123",
                    owner_id=1,
                    cookie="dummy",
                    login_method="test",
                    status="active",
                )
            )
        with patch.object(store, "async_session_maker", self.sessions):
            with self.assertRaises(store.OrderFullSyncUnavailable):
                await store.register_order_full_sync(1, 2, "bad")
            with self.assertRaises(store.OrderFullSyncReceiptMissing):
                await store.register_order_full_sync(1, 1, "missing", recover_only=True)
            first = await store.register_order_full_sync(1, 1, "one")
            job = store.OrderFullSyncJob(1, 1, first["task_id"])
            for request in ("one", "two"):
                self.assertEqual(
                    (await store.register_order_full_sync(1, 1, request))["task_id"],
                    job.task_id,
                )
            self.assertTrue(await store.claim_order_full_sync(job, "worker"))
            self.assertFalse(await store.claim_order_full_sync(job, "other"))
            result = OrderSyncResult(total_fetched=2)
            self.assertFalse(
                await store.save_order_full_sync(job, "other", result, finished=True)
            )
            self.assertTrue(
                await store.save_order_full_sync(job, "worker", result, finished=True)
            )
            replay = await store.register_order_full_sync(
                1, 1, "two", recover_only=True
            )
            self.assertEqual(
                (replay["state"], replay["total_fetched"]), ("completed", 2)
            )

    async def test_pagination_and_partial_failure(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(XYOrder.__table__.create)
        async with self.sessions() as session:
            session.add(
                XYOrder(
                    id=1, owner_id=1, account_id="a", order_no="old", status="completed"
                )
            )
            await session.commit()
            service = OrderService(session)
            service._XIANYU_ORDER_PAGE_SIZE = 1
            service._parse_sold_order_item = lambda row: row
            account = SimpleNamespace(account_id="a", owner_id=1, cookie="dummy")

            def page(number):
                return dict(
                    total_count=2, items=[dict(order_no=number)], next_page=False
                )

            for full, last, count, state in [
                (False, page("new"), 1, "completed"),
                (True, page("new"), 2, "completed"),
                (True, page("old"), 1, "partial"),
                (True, {}, 1, "partial"),
            ]:
                service._fetch_sold_orders_page = AsyncMock(
                    side_effect=[page("old"), last]
                )
                service._upsert_order = AsyncMock(return_value="unchanged")
                result = OrderSyncResult()
                await service._fetch_xianyu_orders_impl(
                    account, force_full_scan=full, progress=result
                )
                self.assertEqual(service._upsert_order.await_count, count)
                self.assertEqual(order_sync_outcome(result.as_dict())[0], state)

    async def test_im_rejects_stale_credentials(self):
        client = GoofishImClient("a", "unb=123")
        client.token = "old"
        for code, expected in [(401, 2), (403, 1)]:
            client._connect_once = AsyncMock(
                side_effect=ImRequestRejected("denied", code)
            )
            client._mark_cached_token_expired = AsyncMock(return_value=True)
            self.assertFalse(await client.connect())
            self.assertEqual(client._connect_once.await_count, expected)
            if code == 401:
                self.assertIn(
                    ("old", client.device_id),
                    client._connect_once.await_args.kwargs["rejected_credentials"],
                )

    async def test_lock_loss_cancels_worker(self):
        stopped = asyncio.Event()

        async def work():
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with (
            patch("common.services.order_sync_lock.DistributedLock") as lock,
            patch("common.services.order_sync_lock._RENEW_INTERVAL", 0),
        ):
            lock.return_value.acquire = AsyncMock(return_value=True)
            lock.return_value.extend = AsyncMock(return_value=False)
            lock.return_value.release = AsyncMock()
            with self.assertRaises(OrderSyncLockError) as error:
                await asyncio.wait_for(run_with_order_sync_lock("a", work), 2)
            self.assertTrue(error.exception.lease_lost)
            self.assertTrue(stopped.is_set())
            lock.return_value.release.assert_awaited_once()

    async def test_dashboard_owner_date_and_orphan_filter(self):
        from datetime import datetime
        from app.services import order_trend_service as trend

        today = datetime(2026, 12, 19, 10)
        async with self.engine.begin() as conn:
            for model in (XYAccount, XYOrder):
                await conn.run_sync(model.__table__.create)
        async with self.sessions.begin() as session:
            session.add(
                XYAccount(
                    id=1,
                    account_id="a",
                    owner_id=1,
                    cookie="dummy",
                    login_method="test",
                    status="active",
                )
            )
            for i, (owner, account) in enumerate(
                [(1, "a"), (2, "a"), (1, "deleted")], 1
            ):
                session.add(
                    XYOrder(
                        id=i,
                        owner_id=owner,
                        account_id=account,
                        order_no=str(i),
                        amount=3,
                        status="completed",
                        placed_at=today,
                    )
                )
        with patch.object(trend, "async_session_maker", self.sessions):
            result = await trend.OrderTrendService()._load_trend(
                owner_id=1, today=today.date(), days=2
            )
            self.assertEqual(
                [(d["amount"], d["count"]) for d in result["trend"]], [(0, 0), (3, 1)]
            )

    async def test_im_never_replays_sends_or_cancels_after_failed_send(self):
        client = GoofishImClient("a", "unb=123")
        client._reconnect_with_new_token = AsyncMock(return_value=True)
        for error in (ImRequestRejected("rejected", 400), TimeoutError()):
            for kind in ("text", "image"):
                client._send_and_wait = AsyncMock(side_effect=error)
                with patch(
                    "common.services.after_sales.cancel", new_callable=AsyncMock
                ) as cancel:
                    with self.assertRaises(type(error)):
                        if kind == "text":
                            await client.send_text_message("42", "456", "test")
                        else:
                            await client.send_image_message(
                                "42", "456", "https://example.invalid/a.jpg", 10, 10
                            )
                    cancel.assert_not_awaited()
                    client._send_and_wait.assert_awaited_once()
        client._send_and_wait = AsyncMock(
            side_effect=[ImRequestRejected("expired", 400), {"ok": True}]
        )
        self.assertEqual(
            await client._send_and_wait_with_retry(lambda: ("mid", {})), {"ok": True}
        )
        self.assertEqual(client._send_and_wait.await_count, 2)

    async def test_subscription_and_signed_file_revoked(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from urllib.parse import parse_qs, urlsplit
        from starlette.websockets import WebSocketState
        from app.services import (
            chat_subscription_access as chat,
            face_screenshot_access as face,
        )

        async with self.engine.begin() as conn:
            for model in (XYAccount, User):
                await conn.run_sync(model.__table__.create)
        async with self.sessions.begin() as session:
            user = User(
                id=1, username="local", email="x@example.org", password_hash="test"
            )
            session.add(user)
            session.add(
                XYAccount(
                    id=1,
                    account_id="a",
                    owner_id=1,
                    cookie="dummy",
                    login_method="test",
                    status="active",
                )
            )
        ws = SimpleNamespace(
            close=AsyncMock(), application_state=WebSocketState.CONNECTED
        )
        with (
            TemporaryDirectory() as directory,
            patch.object(face, "STATIC_ROOT", Path(directory)),
            patch.object(chat, "async_session_maker", self.sessions),
        ):
            name = "face_verify_a_20261219_100000.jpg"
            path = face.face_screenshot_path(name)
            path.parent.mkdir(parents=True)
            path.write_bytes(b"fake")
            link = face.sign_face_screenshot_url(
                face.FACE_URL_PREFIX + name, user, "a", account_pk=1
            )
            token = parse_qs(urlsplit(link).query)["token"][0]
            async with self.sessions() as session:
                access = AuthService(session).create_access_token(user)
                self.assertEqual(
                    await face.authorize_face_screenshot(session, name, token), path
                )
                with self.assertRaises(ValueError):
                    await face.authorize_face_screenshot(session, name, access)
                self.assertTrue(await chat.require_chat_subscription(ws, "a", access))
                self.assertFalse(
                    await chat.require_chat_subscription(ws, "other", access)
                )
                await revoke_login_sessions(session, access)
                self.assertFalse(await chat.require_chat_subscription(ws, "a", access))
                with self.assertRaises(ValueError):
                    await face.authorize_face_screenshot(session, name, token)

    async def test_full_worker_preserves_delivery_and_rating_on_sparse_platform_data(
        self,
    ):
        from app.services import order_full_sync_service as jobs
        from sqlalchemy import event, select
        from uuid import uuid4

        async with self.engine.begin() as conn:
            for model in (XYAccount, XYOrder):
                await conn.run_sync(model.__table__.create)
            await ensure_order_full_sync_schema(conn)
        async with self.sessions.begin() as session:
            session.add(
                XYAccount(
                    id=1,
                    account_id="a",
                    owner_id=1,
                    cookie="dummy",
                    login_method="test",
                    status="active",
                )
            )
            session.add(
                XYOrder(
                    id=1,
                    owner_id=1,
                    account_id="a",
                    order_no="old",
                    status="completed",
                    delivery_content="original",
                    is_rated=True,
                    card_only_delivered=True,
                )
            )

        def assign_id(mapper, connection, target):
            target.id = 2

        event.listen(XYOrder, "before_insert", assign_id)
        self.addCleanup(event.remove, XYOrder, "before_insert", assign_id)
        platform = dict(
            total_count=2,
            next_page=False,
            items=[
                dict(commonData=dict(orderId="old")),
                dict(
                    commonData=dict(
                        orderId="new",
                        orderStatus="交易成功",
                        sellerRateStatus="4",
                        createTime="2025-10-01 12:00:00",
                    )
                ),
            ],
        )

        async def local_lock(account_id, work):
            return await work()

        with (
            patch.object(store, "async_session_maker", self.sessions),
            patch.object(jobs, "async_session_maker", self.sessions),
            patch("common.services.order_service.run_with_order_sync_lock", local_lock),
            patch.object(
                OrderService,
                "_fetch_sold_orders_page",
                AsyncMock(return_value=platform),
            ) as fetch,
        ):
            jobs.start_order_full_sync_jobs()
            try:
                request_id = uuid4().hex
                state = await jobs.start_order_full_sync(1, 1, request_id)
                await asyncio.wait_for(asyncio.gather(*list(jobs._workers.values())), 5)
                result = await jobs.start_order_full_sync(1, 1, request_id)
                self.assertEqual(result["task_id"], state["task_id"])
                self.assertEqual(
                    (result["state"], result["new_inserted"]), ("completed", 1)
                )
                fetch.assert_awaited_once()
            finally:
                await jobs.stop_order_full_sync_jobs()
                jobs.start_order_full_sync_jobs()
        async with self.sessions() as session:
            old, new = (
                await session.scalars(select(XYOrder).order_by(XYOrder.id))
            ).all()
            self.assertEqual(
                (
                    old.is_rated,
                    old.status,
                    old.card_only_delivered,
                    old.delivery_content,
                ),
                (True, "completed", True, "original"),
            )
            self.assertTrue(new.is_rated)
            self.assertEqual(new.placed_at.year, 2025)

    async def test_dashboard_coalesces_and_recovers_cancelled_load(self):
        from app.services.dashboard_stats_cache_service import (
            DashboardStatsCacheService as cache,
        )
        from uuid import uuid4
        from datetime import date, timedelta

        key = uuid4().hex
        today = date(2026, 12, 19)
        started = asyncio.Event()

        async def blocked():
            started.set()
            await asyncio.Event().wait()

        first = asyncio.create_task(
            cache.get_snapshot(key, blocked, snapshot_day=today)
        )
        await started.wait()
        loader = AsyncMock(return_value={"data": [1]})
        waiters = [
            asyncio.create_task(cache.get_snapshot(key, loader, snapshot_day=today))
            for _ in range(5)
        ]
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        results = await asyncio.wait_for(asyncio.gather(*waiters), 2)
        loader.assert_awaited_once()
        results[0]["data"].append(2)
        self.assertEqual(results[1], {"data": [1]})
        await cache.get_snapshot(key, loader, snapshot_day=today + timedelta(days=1))
        self.assertEqual(loader.await_count, 2)
        self.assertNotIn(key, cache._snapshot_locks)
        cache._snapshots.pop(key, None)

    async def test_public_error_and_signed_query_logging(self):
        from loguru import logger
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.core.public_error_response import PublicDatabaseErrorMiddleware
        from common.core.request_origin_log import RequestOriginLoggingMiddleware

        app = FastAPI()

        @app.get("/local")
        async def local():
            return {
                "success": False,
                "message": "(pymysql.err.OperationalError) (2006, 'MySQL server has gone away') [SQL: SELECT secret_field]",
            }

        lines = []
        sink = logger.add(lambda m: lines.append(str(m)))
        try:
            with TestClient(
                RequestOriginLoggingMiddleware(PublicDatabaseErrorMiddleware(app))
            ) as client:
                r = client.get("/local?token=private-test-marker")
            self.assertFalse(r.json()["success"])
            self.assertNotIn("secret_field", r.text)
            self.assertNotIn("private-test-marker", "".join(lines))
            self.assertNotIn("secret_field", "".join(lines))
        finally:
            logger.remove(sink)

    async def test_legacy_sync_defaults_to_incremental_and_checks_owner(self):
        from app.api.routes import order_sync
        from common.models.user import UserRole

        user = User(id=1, username="local", role=UserRole.MEMBER)
        account = SimpleNamespace(account_id="a", owner_id=1, cookie="dummy")
        accounts = SimpleNamespace(get_account_for_user=AsyncMock(return_value=account))
        orders = SimpleNamespace(
            fetch_xianyu_orders=AsyncMock(return_value=OrderSyncResult().as_dict())
        )
        for options, expected in [({}, False), ({"force_full_scan": True}, True)]:
            request = order_sync.FetchXianyuOrdersRequest(cookie_id="a", **options)
            response = await order_sync.fetch_xianyu_orders(
                request, user, accounts, orders
            )
            self.assertTrue(response.success)
            accounts.get_account_for_user.assert_awaited_with(1, "a")
            self.assertIs(
                orders.fetch_xianyu_orders.await_args.kwargs["force_full_scan"],
                expected,
            )
        accounts.get_account_for_user.return_value = None
        orders.fetch_xianyu_orders.reset_mock()
        response = await order_sync.fetch_xianyu_orders(request, user, accounts, orders)
        self.assertFalse(response.success)
        orders.fetch_xianyu_orders.assert_not_awaited()
