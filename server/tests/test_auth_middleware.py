"""共享密钥鉴权中间件:未设密钥=放行;设了则校验,且放行 /media/* 与 OPTIONS。"""
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

import main


def _build_app() -> TestClient:
    app = FastAPI()
    app.add_middleware(main.ApiKeyMiddleware)

    @app.get("/library/scan")
    def scan():
        return {"ok": True}

    @app.get("/media/image-proxy")
    def media():
        return {"ok": True}

    @app.get("/")
    def root():
        return {"ok": True}

    @app.get("/auth/status")
    def auth_status():
        return {"auth_required": bool(main.API_KEY)}

    return TestClient(app)


class AuthMiddlewareTests(unittest.TestCase):
    def setUp(self):
        self._orig = main.API_KEY
        self.addCleanup(lambda: setattr(main, "API_KEY", self._orig))

    def test_no_key_configured_allows_everything(self):
        main.API_KEY = ""
        c = _build_app()
        self.assertEqual(c.get("/library/scan").status_code, 200)

    def test_key_required_when_configured(self):
        main.API_KEY = "secret"
        c = _build_app()
        self.assertEqual(c.get("/library/scan").status_code, 401)

    def test_correct_key_in_header_passes(self):
        main.API_KEY = "secret"
        c = _build_app()
        self.assertEqual(c.get("/library/scan", headers={"X-Api-Key": "secret"}).status_code, 200)

    def test_bearer_token_passes(self):
        main.API_KEY = "secret"
        c = _build_app()
        self.assertEqual(
            c.get("/library/scan", headers={"Authorization": "Bearer secret"}).status_code, 200)

    def test_wrong_key_rejected(self):
        main.API_KEY = "secret"
        c = _build_app()
        self.assertEqual(c.get("/library/scan", headers={"X-Api-Key": "nope"}).status_code, 401)

    def test_media_endpoints_are_exempt(self):
        main.API_KEY = "secret"
        c = _build_app()
        # 封面走 <img> 直连带不了头,必须放行。
        self.assertEqual(c.get("/media/image-proxy").status_code, 200)

    def test_root_is_exempt(self):
        main.API_KEY = "secret"
        c = _build_app()
        self.assertEqual(c.get("/").status_code, 200)

    def test_auth_status_exempt_and_reports_required(self):
        # 启用鉴权:/auth/status 不带密钥也放行,且报告 auth_required=True
        main.API_KEY = "secret"
        c = _build_app()
        res = c.get("/auth/status")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["auth_required"])

    def test_auth_status_reports_not_required_when_no_key(self):
        main.API_KEY = ""
        c = _build_app()
        self.assertFalse(c.get("/auth/status").json()["auth_required"])


if __name__ == "__main__":
    unittest.main()
