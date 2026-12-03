import asyncio
import threading
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from app.api.routers.ai_router import router


class AiRequestConcurrencyTest(unittest.IsolatedAsyncioTestCase):
    async def test_slow_embedding_does_not_block_other_requests(self):
        entered = threading.Event()
        release = threading.Event()

        def slow_embedding(text):
            entered.set()
            release.wait(5)
            return [0.1] * 768

        app = FastAPI()
        app.include_router(router)

        @app.get('/probe')
        async def probe():
            return {'status': 'up'}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                    base_url='http://test') as client:
            with patch('app.api.routers.ai_router._search_embedding', side_effect=slow_embedding):
                pending = asyncio.create_task(client.post('/api/v1/ai/embed', json={'text': 'beauty'}))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    self.assertFalse(pending.done(), 'Embedding must still be blocked in worker')
                    response = await asyncio.wait_for(client.get('/probe'), timeout=1)
                    self.assertEqual(response.json(), {'status': 'up'})
                    self.assertFalse(pending.done())
                finally:
                    release.set()
                    result = await pending
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()['dimensions'], 768)
