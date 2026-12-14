import base64
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.gateway_registry import verify_proof


class GatewayProofReplayTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.public = base64.b64encode(self.key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()

    def sign(self, nonce, identifier='rpi-1'):
        proof = self.key.sign(('selfiq-gateway-v1:' + identifier + ':' + nonce).encode())
        return base64.b64encode(proof).decode()

    def test_proof_is_valid_only_for_the_issued_nonce(self):
        nonce = 'a' * 32
        verify_proof('rpi-1', nonce, self.public, self.sign(nonce))
        with self.assertRaises(ValueError):
            verify_proof('rpi-1', 'b' * 32, self.public, self.sign(nonce))

    def test_proof_cannot_be_reused_by_another_gateway(self):
        nonce = 'c' * 32
        with self.assertRaises(ValueError):
            verify_proof('rpi-2', nonce, self.public, self.sign(nonce, 'rpi-1'))
