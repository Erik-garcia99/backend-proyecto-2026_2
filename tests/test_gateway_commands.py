import asyncio
import time
import unittest

from app.gateways import GatewayHub


class FakeSocket:
    def __init__(self, session):
        self.session, self.messages = session, []

    async def send_json(self, message):
        self.messages.append(message)
        for future in self.session['pending'].values():
            if not future.done():
                future.set_result({'type': 'result', 'id': message['id'], 'ok': True})

    async def close(self, code=1000):
        pass


class GatewayCommandTTLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hub = GatewayHub(lambda: None, validate_token=lambda branch, digest: True)
        self.session = {'ws': None, 'pending': {}, 'lock': asyncio.Lock(),
                        'branch_id': 'branch', 'token_hash': 'hash', 'authorized': True}
        self.socket = FakeSocket(self.session)
        self.session['ws'] = self.socket
        self.hub.sessions['rpi-1'] = self.session

    async def test_command_carries_expiration(self):
        before = time.time()
        response = await self.hub.send('rpi-1', 'status')
        message = self.socket.messages[0]
        self.assertTrue(response['ok'])
        self.assertEqual(message['command'], 'status')
        self.assertGreaterEqual(message['expires_at'], before + 15)
        self.assertLessEqual(message['expires_at'], time.time() + 15)

    async def test_unknown_command_uses_default_ttl(self):
        before = time.time()
        await self.hub.send('rpi-1', 'custom.command')
        self.assertAlmostEqual(self.socket.messages[0]['expires_at'],
                               before + GatewayHub.DEFAULT_COMMAND_TTL_SECONDS, delta=2)

    async def test_explicit_timeout_overrides_ttl(self):
        before = time.time()
        await self.hub.send('rpi-1', 'status', timeout=120)
        self.assertAlmostEqual(self.socket.messages[0]['expires_at'], before + 120, delta=2)
