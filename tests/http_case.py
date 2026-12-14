"""Exercise the production connector in aiohttp integration tests."""

from aiohttp.test_utils import AioHTTPTestCase, TestClient

from core.http_client import http_connector


class HttpTestCase(AioHTTPTestCase):
    async def get_client(self, server):
        return TestClient(server, connector=http_connector())
