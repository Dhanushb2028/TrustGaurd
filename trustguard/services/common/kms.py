"""Key management abstraction and per-tenant envelope encryption.

Design (envelope encryption):
  * Each tenant has its own random 256-bit data key.
  * The data key is stored only in wrapped (encrypted) form, in tenants.wrapped_data_key.
  * A KMS wraps and unwraps it. Locally that is LocalKms (AES-256-GCM under a master
    key from the environment). In production, implement the two methods of `Kms`
    with AWS KMS (GenerateDataKey / Decrypt with an EncryptionContext) or Azure Key
    Vault (wrapKey / unwrapKey). Nothing else in the code base changes.
  * Purpose-specific subkeys are derived from the data key with HKDF, so the key
    that tokenizes card numbers is never the key that encrypts API secrets.

Deleting a tenant's wrapped data key is a cryptographic erase of everything that
was tokenized or encrypted for that tenant.
"""
from __future__ import annotations

import base64
import os
from abc import ABC, abstractmethod

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_NONCE_LEN = 12
_KEY_LEN = 32


class Kms(ABC):
    """Wraps and unwraps tenant data keys. `context` binds a wrapped key to one tenant."""

    @abstractmethod
    def generate_data_key(self, context: str) -> tuple[bytes, bytes]:
        """Return (plaintext_key, wrapped_key)."""

    @abstractmethod
    def decrypt_data_key(self, wrapped: bytes, context: str) -> bytes:
        """Return the plaintext key, or raise if `wrapped` was not issued for `context`."""


class LocalKms(Kms):
    """Development and demo KMS: AES-256-GCM under a master key held in the environment."""

    def __init__(self, master_key: bytes):
        if len(master_key) != _KEY_LEN:
            raise ValueError("KMS master key must be exactly 32 bytes (AES-256)")
        self._aead = AESGCM(master_key)

    @classmethod
    def from_b64(cls, key_b64: str) -> "LocalKms":
        if not key_b64:
            raise ValueError(
                "TG_KMS_MASTER_KEY_B64 is not set. Run `make init` to generate a local key."
            )
        return cls(base64.b64decode(key_b64))

    @staticmethod
    def new_master_key_b64() -> str:
        return base64.b64encode(os.urandom(_KEY_LEN)).decode()

    def generate_data_key(self, context: str) -> tuple[bytes, bytes]:
        plaintext = os.urandom(_KEY_LEN)
        nonce = os.urandom(_NONCE_LEN)
        wrapped = nonce + self._aead.encrypt(nonce, plaintext, context.encode())
        return plaintext, wrapped

    def decrypt_data_key(self, wrapped: bytes, context: str) -> bytes:
        nonce, ciphertext = wrapped[:_NONCE_LEN], wrapped[_NONCE_LEN:]
        # The tenant id is the AAD: a wrapped key copied onto another tenant's row fails to open.
        return self._aead.decrypt(nonce, ciphertext, context.encode())


def _derive(data_key: bytes, purpose: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=_KEY_LEN, salt=None, info=purpose.encode()).derive(data_key)


class TenantKeyring:
    """Purpose-specific keys for one tenant, derived from its unwrapped data key."""

    def __init__(self, data_key: bytes):
        self.tokenization_key = _derive(data_key, "trustguard/tokenization/v1")
        self._field_aead = AESGCM(_derive(data_key, "trustguard/field-encryption/v1"))

    def encrypt_field(self, plaintext: bytes, aad: str) -> bytes:
        nonce = os.urandom(_NONCE_LEN)
        return nonce + self._field_aead.encrypt(nonce, plaintext, aad.encode())

    def decrypt_field(self, ciphertext: bytes, aad: str) -> bytes:
        return self._field_aead.decrypt(ciphertext[:_NONCE_LEN], ciphertext[_NONCE_LEN:], aad.encode())
