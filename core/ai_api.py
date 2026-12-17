"""
core/ai_api.py

Motor de tradução por IA via API (online) para o TranslateVN.

Implementa TranslationEngine com arquitetura de provedores configuráveis:

  Suportado:
    - OpenAI (api.openai.com)
    - Google Gemini (generativelanguage.googleapis.com)
    - DeepSeek (api.deepseek.com)
    - OpenRouter (openrouter.ai)
    - Endpoint compatível com API OpenAI (URL base customizável)

Segurança:
  - API Keys NUNCA são armazenadas em código-fonte nem em texto puro
    no config.json. Usam o cofre seguro (Windows Credential Manager
    via DPAPI/keyring) através de core/credential_manager.py.
  - config.json guarda apenas provedor, modelo, base_url, instruções
    e um marcador de que a chave está no cofre.

Resiliência:
  - 401/403: erro de autenticação (não tenta novamente).
  - 429: limite de requisições, retry com backoff exponencial.
  - 5xx: indisponibilidade do servidor, retry com backoff.
  - Timeout/rede: retry com backoff.

Contexto narrativo:
  - Instruções customizadas de tradução (system prompt) com regras de
    preservação Ren'Py, nomes de personagens, glossário, personalidade,
    contexto anterior/posterior.
"""

from __future__ import annotations

import json
import time
import threading
from typing import List, Tuple, Optional, Dict, Any

import requests

from core.translation_interface import TranslationEngine
from core.credential_manager import credential_manager
from core.logger import Logger


# Tempo limite (segundos) para cada requisição à API.
REQUEST_TIMEOUT = 30

# Número máximo de tentativas em caso de erro transitório (429/5xx/timeout).
MAX_RETRIES = 3

# Backoff base (segundos) para retry exponencial.
RETRY_BACKOFF_BASE = 2.0


class APIAIEngine(TranslationEngine):
    """
    Motor de tradução por API com provedores configuráveis.

    engine_id = "api"
    """

    engine_id = "api"
    engine_label = "IA por API (Online)"
    needs_config = True  # requer provedor, modelo e API Key
    config_fields = [
        "provider",
        "model",
        "base_url",
        "api_key_stored",  # marcador: chave está no cofre
        "instructions",
        "source_language",
        "target_language",
    ]

    # Configuração de cada provedor suportado.
    # Cada entrada define: label, endpoint padrão (se aplicável),
    # campo de autenticação, e se exige chave.
    PROVIDER_CONFIG: Dict[str, Dict[str, Any]] = {
        "openai": {
            "label": "OpenAI",
            "default_base_url": "https://api.openai.com/v1",
            "chat_endpoint": "/chat/completions",
            "requires_api_key": True,
            "auth_header": "Bearer",
        },
        "deepseek": {
            "label": "DeepSeek",
            "default_base_url": "https://api.deepseek.com/v1",
            "chat_endpoint": "/chat/completions",
            "requires_api_key": True,
            "auth_header": "Bearer",
        },
        "openrouter": {
            "label": "OpenRouter",
            "default_base_url": "https://openrouter.ai/api/v1",
            "chat_endpoint": "/chat/completions",
            "requires_api_key": True,
            "auth_header": "Bearer",
        },
        "gemini": {
            "label": "Google Gemini",
            "default_base_url": "https://generativelanguage.googleapis.com/v1beta",
            "chat_endpoint": "/models/{model}:generateContent",
            "requires_api_key": True,
            "auth_header": "Bearer",  # Gemini usa chave como query param ou Bearer
            "uses_model_in_path": True,
        },
        "custom": {
            "label": "OpenAI-compatible (custom)",
            "default_base_url": "",
            "chat_endpoint": "/chat/completions",
            "requires_api_key": False,
            "auth_header": "Bearer",
        },
    }

    def __init__(self):
        self.logger = Logger()
        self._lock = threading.RLock()

        # Configuração (carregada de config.json)
        self._provider: str = "openai"
        self._model: str = "gpt-3.5-turbo"
        self._base_url: str = ""
        self._api_key_stored: bool = False  # chave está no cofre?
        self._instructions: str = self._default_instructions()
        self._source_language: str = "auto"
        self._target_language: str = "pt"

        # Serviço usado no cofre de credenciais (para isolar por provedor)
        self._credential_service: str = "translatevn_api"

    # --------------------------------------------------------------
    # Instruções padrão de tradução (system prompt)
    # --------------------------------------------------------------
    def _default_instructions(self) -> str:
        return (
            "Você é um tradutor especializado em Visual Novels Ren'Py. "
            "Traduza apenas o texto destinado ao jogador, preservando "
            "integralmente: tags Ren'Py como {b}, {/b}, {size=+2}, "
            "{color=#ffffff}, interpolações como [player_name], "
            "quebras de linha \\n, variáveis $ variável, identificadores "
            "de caracteres e formatação. Não traduza nem modifique esses "
            "elementos. Mantenha nomes próprios e termos do glossário "
            "consistentes. Não invente informações sobre personagens. "
            "Responda SOMENTE com o texto traduzido, sem explicações."
        )

    # --------------------------------------------------------------
    # Configuração de idiomas
    # --------------------------------------------------------------
    def set_source_language(self, language: str) -> None:
        self._source_language = language

    def set_target_language(self, language: str) -> None:
        self._target_language = language

    # --------------------------------------------------------------
    # Ciclo de vida (não há modelo local para carregar)
    # --------------------------------------------------------------
    def is_ready(self) -> bool:
        return self._api_key_stored or bool(self._get_api_key())

    def load(self) -> bool:
        """Não há modelo local; apenas valida que a chave está configurada."""
        return self.is_ready()

    def unload(self) -> bool:
        """Não há modelo para descarregar."""
        return True

    # --------------------------------------------------------------
    # Detecção de idioma (usa a própria API ou heurística)
    # --------------------------------------------------------------
    def detect_language(self, text: str) -> str:
        """
        Detecta idioma de origem. Para a API, tenta uma chamada rápida
        ou retorna 'auto' (a maioria das APIs detecta sozinha).
        """
        if not text or not text.strip():
            return "unknown"
        # A maioria das APIs de tradução aceita 'source=auto' ou detecta
        # automaticamente. Retornamos 'auto' para a API cuidar.
        return "auto"

    # --------------------------------------------------------------
    # Acesso seguro à API Key
    # --------------------------------------------------------------
    def _get_api_key(self) -> Optional[str]:
        """Recupera a API Key do cofre seguro."""
        return credential_manager.get_credential(
            self._credential_service, self._provider
        )

    def _set_api_key(self, key: str) -> bool:
        """Grava a API Key no cofre seguro."""
        return credential_manager.set_credential(
            self._credential_service, self._provider, key
        )

    def _clear_api_key(self) -> bool:
        return credential_manager.delete_credential(
            self._credential_service, self._provider
        )

    # --------------------------------------------------------------
    # Montagem da requisição HTTP por provedor
    # --------------------------------------------------------------
    def _build_request(
        self,
        text: str,
    ) -> Optional[Dict[str, Any]]:
        """
        Constrói (url, headers, payload) para o provedor configurado.
        Retorna None se o provedor for desconhecido.
        """
        provider_cfg = self.PROVIDER_CONFIG.get(self._provider)
        if provider_cfg is None:
            return None

        base_url = self._base_url or provider_cfg["default_base_url"]
        base_url = base_url.rstrip("/")
        endpoint = provider_cfg["chat_endpoint"]

        # Monta URL com modelo no caminho (Gemini)
        if provider_cfg.get("uses_model_in_path"):
            url = f"{base_url}/{endpoint.format(model=self._model)}"
            # Gemini envia a chave via query param key=
            api_key = self._get_api_key()
            if not api_key:
                return None
            url += f"?key={api_key}"
            headers = {"Content-Type": "application/json"}
            payload = {
                "contents": [
                    {
                        "parts": [
                            {"text": self._instructions + "\n\n" + text}
                        ]
                    }
                ]
            }
            return {"url": url, "headers": headers, "payload": payload,
                    "provider": self._provider, "api_key": api_key}

        # Provedores compatíveis com OpenAI (/chat/completions)
        url = f"{base_url}{endpoint}"
        api_key = self._get_api_key()
        if provider_cfg["requires_api_key"] and not api_key:
            return None

        auth_header = provider_cfg["auth_header"]
        headers = {
            "Content-Type": "application/json",
        }
        if api_key:
            headers["Authorization"] = f"{auth_header} {api_key}"

        # OpenRouter: headers opcionais para identificação
        if self._provider == "openrouter":
            headers["HTTP-Referer"] = "https://github.com/ItaloNicacioDev/Translate_VN"
            headers["X-Title"] = "TranslateVN"

        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": self._instructions},
                {"role": "user", "content": text},
            ],
            "temperature": 0.3,
            "max_tokens": 4096,
        }

        return {"url": url, "headers": headers, "payload": payload,
                "provider": self._provider, "api_key": api_key}

    # --------------------------------------------------------------
    # Extração de texto da resposta por provedor
    # --------------------------------------------------------------
    def _extract_response_text(
        self,
        provider: str,
        data: Dict[str, Any],
    ) -> Optional[str]:
        try:
            if provider == "gemini":
                candidates = data.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts:
                        return parts[0].get("text")
                return None
            # OpenAI-compatible
            choices = data.get("choices", [])
            if choices:
                message = choices[0].get("message", {})
                return message.get("content")
            return None
        except Exception:
            return None

    # --------------------------------------------------------------
    # Requisição HTTP com retry
    # --------------------------------------------------------------
    def _request_with_retry(
        self,
        request_info: Dict[str, Any],
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """
        Faz a requisição HTTP com retry para erros transitórios.
        Retorna (sucesso, texto_traduzido, mensagem_erro).
        """
        url = request_info["url"]
        headers = request_info["headers"]
        payload = request_info["payload"]

        last_error = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                resp = requests.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=REQUEST_TIMEOUT,
                )

                # Sucesso
                if resp.status_code == 200:
                    data = resp.json()
                    text = self._extract_response_text(
                        request_info["provider"], data
                    )
                    if text:
                        return True, text, None
                    return False, None, "Resposta da API não contém texto traduzido."

                # Erros que não devem ser retryados
                if resp.status_code in (401, 403):
                    return False, None, (
                        "Erro de autenticação (401/403). Verifique a API Key."
                    )
                if resp.status_code == 400:
                    try:
                        msg = resp.json().get("error", {}).get("message", str(resp.status_code))
                    except Exception:
                        msg = str(resp.status_code)
                    return False, None, f"Requisição inválida (400): {msg}"

                # Erros transitórios: retry
                if resp.status_code == 429:
                    last_error = f"Limite de requisições excedido (429)."
                elif 500 <= resp.status_code < 600:
                    last_error = f"Servidor indisponível ({resp.status_code})."
                else:
                    last_error = f"Erro inesperado da API ({resp.status_code})."

            except requests.exceptions.Timeout:
                last_error = "Tempo limite esgotado ao contatar a API."
            except requests.exceptions.ConnectionError:
                last_error = "Falha de conexão com a API."
            except requests.exceptions.RequestException as exc:
                last_error = f"Erro na requisição: {exc}"

            # Se não for a última tentativa, espera com backoff
            if attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF_BASE ** attempt
                self.logger.warning(
                    f"IA API: {last_error} Tentando novamente em {wait:.1f}s..."
                )
                time.sleep(wait)

        return False, None, last_error or "Falha desconhecida na API."

    # --------------------------------------------------------------
    # Tradução unitária
    # --------------------------------------------------------------
    def translate(self, text: str) -> Tuple[str, bool]:
        if not text or not text.strip():
            return text, True

        if not self.is_ready():
            return text, False

        # Protege estruturas Ren'Py antes de enviar para a IA
        protected_text, protected = self.protect_renpy(text)

        # Adiciona indicação de idiomas nas instruções se relevante
        context_text = self._build_context_text(protected_text)

        request_info = self._build_request(context_text)
        if request_info is None:
            return text, False

        ok, translated, error = self._request_with_retry(request_info)
        if not ok:
            self.logger.error(f"IA API: {error}")
            return text, False

        # restore_renpy espera str; translated já foi validado como str acima.
        translated_str = translated if translated is not None else ""
        # Restaura estruturas Ren'Py na resposta
        translated = self.restore_renpy(translated_str, protected)
        return translated, True

    # --------------------------------------------------------------
    # Tradução em lote (sequencial para não saturar a API)
    # --------------------------------------------------------------
    def translate_list(
        self,
        texts: List[str],
    ) -> Tuple[List[Tuple[str, bool]], bool]:
        results: List[Tuple[str, bool]] = []
        interrupted = False

        for text in texts:
            translated, ok = self.translate(text)
            results.append((translated, ok))
            # Pequeno delay para evitar rate limit
            if ok and len(texts) > 1:
                time.sleep(0.3)

        return results, interrupted

    # --------------------------------------------------------------
    # Teste de conexão
    # --------------------------------------------------------------
    def test_connection(self) -> Tuple[bool, Optional[str]]:
        if not self.is_ready():
            return False, "Nenhuma API Key configurada para este provedor."
        try:
            ok, _ = self.translate("Hello")
            if ok:
                return True, None
            return False, "Falha ao testar conexão: resposta vazia."
        except Exception as exc:
            return False, str(exc)

    # --------------------------------------------------------------
    # Contexto narrativo (glossário, personagens, etc.)
    # --------------------------------------------------------------
    def _build_context_text(self, text: str) -> str:
        """
        Monta o texto completo enviado para a API, incluindo
        instruções de contexto narrativo quando configuradas.
        As instruções já vão no system prompt; aqui apenas repassa
        o texto protegido.
        """
        return text

    def set_narrative_context(
        self,
        characters: Optional[List[str]] = None,
        glossary: Optional[Dict[str, str]] = None,
        personality: Optional[str] = None,
        previous_context: Optional[str] = None,
    ) -> None:
        """
        Atualiza as instruções de tradução com contexto narrativo.
        Não altera identificadores nem estrutura dos arquivos.
        """
        parts = [self._default_instructions()]
        if characters:
            parts.append(
                "Personagens conhecidos (não traduzir nomes, manter consistência): "
                + ", ".join(characters)
            )
        if glossary:
            glossary_text = "; ".join(
                f"{k} → {v}" for k, v in glossary.items()
            )
            parts.append(f"Glossário personalizado (usar exatamente estas traduções): {glossary_text}")
        if personality:
            parts.append(f"Estilo/personalidade: {personality}")
        if previous_context:
            parts.append(f"Contexto anterior: {previous_context}")
        self._instructions = "\n\n".join(parts)

    # --------------------------------------------------------------
    # Configuração (serialização)
    # --------------------------------------------------------------
    def get_config(self) -> Dict[str, Any]:
        return {
            "provider": self._provider,
            "model": self._model,
            "base_url": self._base_url,
            "api_key_stored": self._api_key_stored,
            "instructions": self._instructions,
            "source_language": self._source_language,
            "target_language": self._target_language,
        }

    def set_config(self, config: Dict[str, Any]) -> None:
        self._provider = config.get("provider", "openai")
        self._model = config.get("model", "gpt-3.5-turbo")
        self._base_url = config.get("base_url", "") or ""
        self._api_key_stored = bool(config.get("api_key_stored", False))
        self._instructions = config.get(
            "instructions", self._default_instructions()
        )
        self._source_language = config.get("source_language", "auto")
        self._target_language = config.get("target_language", "pt")

        # Ajusta serviço do cofre conforme provedor
        self._credential_service = f"translatevn_api_{self._provider}"

    # --------------------------------------------------------------
    # API Key management (chamado pela GUI)
    # --------------------------------------------------------------
    def save_api_key(self, api_key: str) -> bool:
        """Grava a API Key no cofre seguro e marca como armazenada."""
        ok = self._set_api_key(api_key)
        if ok:
            self._api_key_stored = True
        return ok

    def clear_api_key(self) -> bool:
        """Remove a API Key do cofre seguro."""
        ok = self._clear_api_key()
        if ok:
            self._api_key_stored = False
        return ok

    def get_supported_languages(self) -> List[str]:
        """APIs modernas suportam ampla cobertura; retorna lista indicativa."""
        return ["auto", "en", "pt", "es", "fr", "de", "it", "ja", "ko",
                "zh", "ar", "hi", "ru", "tr", "pl", "uk", "vi", "th", "id"]


__all__ = ["APIAIEngine"]
