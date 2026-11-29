"""Integration contract for the upstream captcha router and the fork's manual routes."""

import unittest

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api import deps
from app.api.routes import captcha


class CaptchaRouteMergeTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(captcha.router, prefix="/api/v1")
        self.app = app
        self.client = TestClient(app)

    def test_manual_and_upstream_routes_coexist(self):
        paths = self.app.openapi()["paths"]
        for path in (
            "generate",
            "verify",
            "send-email-code",
            "slider-solve",
            "manual/pending",
            "manual/prepare",
            "manual/{session_id}/input",
            "manual/{session_id}/submit",
        ):
            with self.subTest(path=path):
                self.assertIn(f"/api/v1/captcha/{path}", paths)

    def test_manual_http_route_enforces_admin_dependency(self):
        def denied():
            raise HTTPException(status_code=403)

        self.app.dependency_overrides[deps.get_current_admin_user] = denied
        result = self.client.get("/api/v1/captcha/manual/config")
        self.assertEqual(result.status_code, 403)

    def test_manual_stream_rejects_missing_token(self):
        with self.assertRaises(WebSocketDisconnect) as result:
            with self.client.websocket_connect("/api/v1/captcha/manual/test-session/stream") as socket:
                socket.receive_text()
        self.assertEqual(result.exception.code, 4401)
