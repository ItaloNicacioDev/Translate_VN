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
            # Fallback: tenta DPAPI nativo se o Windows Credential Manager
            # não estiver acessível (ex.: políticas de grupo, build PyInstaller).
            return self._dpapi_set(key, secret)

    def _keyring_get(self, key: str) -> Optional[str]:
        try:
            import keyring  # type: ignore
            secret = keyring.get_password(self.SERVICE_NAME, key)
            if secret is not None:
                return secret
        except Exception as exc:
            self.logger.error(f"keyring get falhou: {exc}")
        # Fallback: tenta DPAPI nativo.
        return self._dpapi_get(key)

    def _keyring_delete(self, key: str) -> bool:
        try:
            import keyring  # type: ignore
            keyring.delete_password(self.SERVICE_NAME, key)
            return True
        except Exception as exc:
            self.logger.error(f"keyring delete falhou: {exc}")
            return self._dpapi_delete(key)

    # ------------------------------------------------------------------
    # Backend: DPAPI nativo via ctypes (Windows crypt32.dll)
    # ------------------------------------------------------------------
    def _dpapi_encrypt(self, plaintext: str) -> Optional[str]:
        """
        Criptografa com DPAPI do usuário atual. Retorna base64.

        Implementação corrigida para Windows 64 bits e Python 3.14:
        - Define argtypes/restype das funções nativas para conversão
          de tipos segura pelo ctypes.
        - Usa ctypes.addressof() em vez de ctypes.cast() para obter
          endereços de buffer, evitando OverflowError em ponteiros
          de 64 bits.
        """
        try:
            data = plaintext.encode("utf-16-le")

            class DATA_BLOB(ctypes.Structure):
                _fields_ = [
                    ("cbData", ctypes.c_uint32),
                    ("pbData", ctypes.c_void_p),
                ]

            # Cria buffer com tamanho exato e copia os dados.
            in_buffer = ctypes.create_string_buffer(len(data))
            ctypes.memmove(in_buffer, data, len(data))

            # Monta DATA_BLOB com endereço obtido via addressof (não ctypes.cast,
            # que causa OverflowError em ponteiros de 64 bits no Python 3.14).
            in_blob = DATA_BLOB(
                ctypes.c_uint32(len(data)),
                ctypes.c_void_p(ctypes.addressof(in_buffer)),
            )
            out_blob = DATA_BLOB(ctypes.c_uint32(0), ctypes.c_void_p(None))

            # Configura assinaturas das funções nativas para conversão segura.
            crypt32 = ctypes.windll.crypt32
            crypt32.CryptProtectData.argtypes = [
                ctypes.POINTER(DATA_BLOB),   # pDataIn
                ctypes.c_wchar_p,            # szDataDescr
                ctypes.POINTER(DATA_BLOB),   # pOptionalEntropy
                ctypes.c_void_p,             # pvReserved
                ctypes.c_void_p,             # pPromptStruct
                ctypes.c_uint32,             # dwFlags
                ctypes.POINTER(DATA_BLOB),   # pDataOut
            ]
            crypt32.CryptProtectData.restype = ctypes.c_bool

            kernel32 = ctypes.windll.kernel32
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p

            # CRYPTPROTECT_UI_FORBIDDEN = 0x1
            flags = 0x1
            res = crypt32.CryptProtectData(
                ctypes.byref(in_blob),
                self._SECRET_PREFIX,
                None,
                None,
                None,
                flags,
                ctypes.byref(out_blob),
            )
            if not res or out_blob.pbData is None:
                return None

            raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            kernel32.LocalFree(out_blob.pbData)
            return base64.b64encode(raw).decode("ascii")
        except Exception as exc:
            self.logger.error(f"DPAPI encrypt falhou: {exc}")
            return None

    def _dpapi_decrypt(self, ciphertext_b64: str) -> Optional[str]:
        """
        Descriptografa com DPAPI do usuário atual. Retorna texto puro.

        Mesmas correções de 64 bits que _dpapi_encrypt.
        """
        try:
            raw = base64.b64decode(ciphertext_b64)

            class DATA_BLOB(ctypes.Structure):
                _fields_ = [
                    ("cbData", ctypes.c_uint32),
                    ("pbData", ctypes.c_void_p),
                ]

            in_buffer = ctypes.create_string_buffer(len(raw))
            ctypes.memmove(in_buffer, raw, len(raw))

            in_blob = DATA_BLOB(
                ctypes.c_uint32(len(raw)),
                ctypes.c_void_p(ctypes.addressof(in_buffer)),
            )
            out_blob = DATA_BLOB(ctypes.c_uint32(0), ctypes.c_void_p(None))

            crypt32 = ctypes.windll.crypt32
            crypt32.CryptUnprotectData.argtypes = [
                ctypes.POINTER(DATA_BLOB),   # pDataIn
                ctypes.POINTER(ctypes.c_wchar_p),  # szDataDescr (opcional)
                ctypes.POINTER(DATA_BLOB),   # pOptionalEntropy
                ctypes.c_void_p,             # pvReserved
                ctypes.c_void_p,             # pPromptStruct
                ctypes.c_uint32,             # dwFlags
                ctypes.POINTER(DATA_BLOB),   # pDataOut
            ]
            crypt32.CryptUnprotectData.restype = ctypes.c_bool

            kernel32 = ctypes.windll.kernel32
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p

            flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
            res = crypt32.CryptUnprotectData(
                ctypes.byref(in_blob),
                None,
                None,
                None,
                None,
                flags,
                ctypes.byref(out_blob),
            )
            if not res or out_blob.pbData is None:
                return None

            dec = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            kernel32.LocalFree(out_blob.pbData)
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
        """Limpa o cache em memória e remove credenciais do cofre persistente."""
        # Remover do cofre persistente (arquivo cifrado no disco)
        for key in list(self._memory_cache.keys()):
            try:
                service, account = key.split(":", 1)
                self.delete_credential(service, account)
            except Exception:
                pass
        # Limpar cache em memória
        self._memory_cache.clear()


# Instância única (singleton) usada por toda a aplicação.
credential_manager = CredentialManager()

__all__ = ["CredentialManager", "credential_manager"]
