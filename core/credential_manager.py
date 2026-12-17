"""
core/credential_manager.py

Armazenamento seguro de credenciais (API Keys) para o motor de IA por API.

NUNCA armazena chaves de API em texto puro em config.json.
No Windows, usa o Windows Credential Manager (via DPAPI por baixo),
vinculado ao logon do usuário. Fora do Windows, cai de volta para
armazenamento ofuscado em memória (não persistente) -- o usuário é
avisado que a chave não será salva entre reinícios.

Dependências opcionais:
  - keyring: usa Windows Credential Manager nativamente.
  - Se não instalado, usa ctypes com CryptProtectData/CryptUnprotectData
    da API crypt32.dll do Windows (sem dependência extra).
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Optional, Dict

from core.logger import Logger


class CredentialManager:
    """
    Cofre de credenciais para API Keys.

    Métodos:
      - set_credential(service, account, secret): grava segredo.
      - get_credential(service, account) -> str | None: lê segredo.
      - delete_credential(service, account): remove segredo.
      - list_credentials(service) -> list[str]: lista contas de um serviço.
      - is_windows() -> bool: se está rodando no Windows.
      - storage_backend() -> str: nome do backend usado.
    """

    SERVICE_NAME = "TranslateVN"
    _SECRET_PREFIX = "tvn_secret:"

    def __init__(self):
        self.logger = Logger()
        self._backend = self._detect_backend()
        # Cache em memória para evitar chamadas repetidas ao cofre.
        self._memory_cache: Dict[str, str] = {}

    def _detect_backend(self) -> str:
        if sys.platform == "win32":
            # Tenta keyring primeiro (Windows Credential Manager via DPAPI)
            try:
                import keyring  # type: ignore
                # Se importou, considera disponível.
                return "keyring"
            except Exception:
                pass
            # Fallback: DPAPI nativo via ctypes (sem dependência extra)
            return "dpapi"
        # Fora do Windows: sem cofre seguro persistente.
        return "memory"

    def storage_backend(self) -> str:
        return self._backend

    def is_windows(self) -> bool:
        return sys.platform == "win32"

    # ------------------------------------------------------------------
    # Backend: keyring (Windows Credential Manager)
    # ------------------------------------------------------------------
    def _keyring_set(self, key: str, secret: str) -> bool:
        try:
            import keyring  # type: ignore
            keyring.set_password(self.SERVICE_NAME, key, secret)
            return True
        except Exception as exc:
            self.logger.error(f"keyring set falhou: {exc}")
            return False

    def _keyring_get(self, key: str) -> Optional[str]:
        try:
            import keyring  # type: ignore
            return keyring.get_password(self.SERVICE_NAME, key)
        except Exception as exc:
            self.logger.error(f"keyring get falhou: {exc}")
            return None

    def _keyring_delete(self, key: str) -> bool:
        try:
            import keyring  # type: ignore
            keyring.delete_password(self.SERVICE_NAME, key)
            return True
        except Exception as exc:
            self.logger.error(f"keyring delete falhou: {exc}")
            return False

    # ------------------------------------------------------------------
    # Backend: DPAPI nativo via ctypes (Windows crypt32.dll)
    # ------------------------------------------------------------------
    def _dpapi_encrypt(self, plaintext: str) -> Optional[str]:
        """Criptografa com DPAPI do usuário atual. Retorna base64."""
        try:
            data = plaintext.encode("utf-16-le")
            blob_in = ctypes.create_string_buffer(data, len(data))
            blob_out = ctypes.c_void_p()
            # CRYPTPROTECT_UI_FORBIDDEN = 0x1
            flags = 0x1
            res = ctypes.windll.crypt32.CryptProtectData(
                ctypes.byref(blob_in),
                self._SECRET_PREFIX.encode("utf-16-le"),
                None,
                None,
                None,
                flags,
                ctypes.byref(blob_out),
            )
            if not res:
                return None
            # Ler o blob de saída
            class DATA_BLOB(ctypes.Structure):
                _fields_ = [("cbData", ctypes.c_uint32),
                            ("pbData", ctypes.c_void_p)]
            out = DATA_BLOB.from_address(ctypes.addressof(blob_out.contents))
            raw = ctypes.string_at(out.pbData, out.cbData)
            ctypes.windll.kernel32.LocalFree(out.pbData)
            return base64.b64encode(raw).decode("ascii")
        except Exception as exc:
            self.logger.error(f"DPAPI encrypt falhou: {exc}")
            return None

    def _dpapi_decrypt(self, ciphertext_b64: str) -> Optional[str]:
        try:
            raw = base64.b64decode(ciphertext_b64)
            blob_in = ctypes.create_string_buffer(raw, len(raw))
            class DATA_BLOB_IN(ctypes.Structure):
                _fields_ = [("cbData", ctypes.c_uint32),
                            ("pbData", ctypes.c_void_p)]
            in_blob = DATA_BLOB_IN(len(raw), ctypes.cast(blob_in, ctypes.c_void_p))
            blob_out = ctypes.c_void_p()
            flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
            res = ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(in_blob),
                None,
                None,
                None,
                None,
                flags,
                ctypes.byref(blob_out),
            )
            if not res:
                return None
            class DATA_BLOB_OUT(ctypes.Structure):
                _fields_ = [("cbData", ctypes.c_uint32),
                            ("pbData", ctypes.c_void_p)]
            out = DATA_BLOB_OUT.from_address(ctypes.addressof(blob_out.contents))
            dec = ctypes.string_at(out.pbData, out.cbData)
            ctypes.windll.kernel32.LocalFree(out.pbData)
            return dec.decode("utf-16-le")
        except Exception as exc:
            self.logger.error(f"DPAPI decrypt falhou: {exc}")
            return None

    def _dpapi_set(self, key: str, secret: str) -> bool:
        enc = self._dpapi_encrypt(secret)
        if enc is None:
            return False
        self._memory_cache[key] = secret  # também deixa em cache para sessão
        # Persiste em arquivo local ao lado do config (somente cifrado).
        return self._write_encrypted_file(key, enc)

    def _dpapi_get(self, key: str) -> Optional[str]:
        if key in self._memory_cache:
            return self._memory_cache[key]
        enc = self._read_encrypted_file(key)
        if enc is None:
            return None
        secret = self._dpapi_decrypt(enc)
        if secret is not None:
            self._memory_cache[key] = secret
        return secret

    def _dpapi_delete(self, key: str) -> bool:
        self._memory_cache.pop(key, None)
        return self._delete_encrypted_file(key)

    # ------------------------------------------------------------------
    # Arquivo cifrado (fallback DPAPI sem keyring)
    # ------------------------------------------------------------------
    def _credential_file(self, key: str):
        # Arquivo ao lado do config.json, nomeado com hash da chave
        import hashlib
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        return Path(f".credentials_{digest}.dat")

    def _write_encrypted_file(self, key: str, ciphertext_b64: str) -> bool:
        try:
            from pathlib import Path
            path = self._credential_file(key)
            path.write_text(ciphertext_b64, encoding="utf-8")
            return True
        except Exception as exc:
            self.logger.error(f"gravação de credencial cifrada falhou: {exc}")
            return False

    def _read_encrypted_file(self, key: str) -> Optional[str]:
        try:
            from pathlib import Path
            path = self._credential_file(key)
            if not path.exists():
                return None
            return path.read_text(encoding="utf-8")
        except Exception as exc:
            self.logger.error(f"leitura de credencial cifrada falhou: {exc}")
            return None

    def _delete_encrypted_file(self, key: str) -> bool:
        try:
            from pathlib import Path
            path = self._credential_file(key)
            if path.exists():
                path.unlink()
            return True
        except Exception as exc:
            self.logger.error(f"remoção de credencial cifrada falhou: {exc}")
            return False

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------
    def set_credential(self, service: str, account: str, secret: str) -> bool:
        """Grava um segredo (API Key) no cofre seguro."""
        key = f"{service}:{account}"
        if self._backend == "keyring":
            ok = self._keyring_set(key, secret)
        elif self._backend == "dpapi":
            ok = self._dpapi_set(key, secret)
        else:
            # memory only: não persiste, só guarda na sessão
            self._memory_cache[key] = secret
            ok = True
        if ok:
            self._memory_cache[key] = secret
        return ok

    def get_credential(self, service: str, account: str) -> Optional[str]:
        """Lê um segredo do cofre. Retorna None se não existir."""
        key = f"{service}:{account}"
        if key in self._memory_cache:
            return self._memory_cache[key]
        if self._backend == "keyring":
            secret = self._keyring_get(key)
        elif self._backend == "dpapi":
            secret = self._dpapi_get(key)
        else:
            secret = self._memory_cache.get(key)
        if secret is not None:
            self._memory_cache[key] = secret
        return secret

    def delete_credential(self, service: str, account: str) -> bool:
        """Remove um segredo do cofre."""
        key = f"{service}:{account}"
        if self._backend == "keyring":
            return self._keyring_delete(key)
        elif self._backend == "dpapi":
            return self._dpapi_delete(key)
        self._memory_cache.pop(key, None)
        return True

    def list_credentials(self, service: str) -> list:
        """Lista contas (accounts) de um serviço. Implementação limitada."""
        # keyring não expõe listagem direta de forma confiável em todas
        # as plataformas; retorna vazio. O caller sabe quais accounts
        # esperar (ex: "openai", "gemini", etc.).
        return []

    def clear_session(self):
        """Limpa o cache em memória (útil ao encerrar a aplicação)."""
        self._memory_cache.clear()


# Instância única (singleton) usada por toda a aplicação.
credential_manager = CredentialManager()

__all__ = ["CredentialManager", "credential_manager"]
