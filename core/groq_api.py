"""
core/groq_api.py

Motor de tradução por IA via API Groq para o TranslateVN.

Implementa TranslationEngine com a API oficial da Groq:

  - Endpoint: https://api.groq.com/openai/v1/chat/completions
  - Autenticação: Authorization: Bearer <API Key>
  - Listagem dinâmica de modelos: GET https://api.groq.com/openai/v1/models

Segurança:
  - API Keys NUNCA são armazenadas em código-fonte nem em texto puro
    no config.json. Usam o cofre seguro (Windows Credential Manager
    via DPAPI/keyring) através de core/credential_manager.py.
  - config.json guarda apenas provedor, modelo, base_url, instruções
    e um marcador de que a chave está no cofre.

Resiliência:
  - 401/403: erro de autenticação (não tenta novamente).
  - 429: limite de requisições, retry respeitando o cabeçalho
    Retry-After quando disponível, com backoff exponencial como
    fallback.
  - 5xx: indisponibilidade do servidor, retry com backoff exponencial.
  - Timeout/rede: retry com backoff exponencial.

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


# Tempo limite (segundos) para cada requisição à API Groq.
REQUEST_TIMEOUT = 30

# Número máximo de tentativas em caso de erro transitório (429/5xx/timeout).
MAX_RETRIES = 3

# Backoff base (segundos) para retry exponencial quando o cabeçalho
# Retry-After não está disponível.
RETRY_BACKOFF_BASE = 2.0

# Endpoint oficial da Groq.
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_CHAT_ENDPOINT = "/chat/completions"
GROQ_MODELS_ENDPOINT = "/models"

# Modelos confirmados como disponíveis no plano Free da Groq,
# conforme documentação oficial (https://console.groq.com/docs/models).
# Essa classificação NÃO vem da API /models; é mantida separadamente
# com fonte e data de atualização para não classificar incorretamente
# apenas com base na presença na resposta da API.
GROQ_FREE_MODELS: Dict[str, Dict[str, Any]] = {
    "llama-3.1-8b-instant": {
        "provider": "Groq",
        "free_tier": True,
        "context_window": 131072,
        "notes": "Modelo de propósito geral rápido, ideal para tradução.",
        "source": "https://console.groq.com/docs/models",
        "last_updated": "2024-12",
    },
    "gemma-7b-it": {
        "provider": "Google",
        "free_tier": True,
        "context_window": 8192,
        "notes": "Modelo leve da família Gemma, instrucionado.",
        "source": "https://console.groq.com/docs/models",
        "last_updated": "2024-12",
    },
    "gemma2-9b-it": {
        "provider": "Google",
        "free_tier": True,
        "context_window": 8192,
        "notes": "Versão maior da família Gemma, instrucionado.",
        "source": "https://console.groq.com/docs/models",
        "last_updated": "2024-12",
    },
}

# Modelos conhecidos como NÃO gratuitos (plano pago) na Groq.
GROQ_PAID_MODELS: Dict[str, str] = {
    "llama-3.1-70b-versatile": "Plano pago",
    "mixtral-8x7b-32768": "Plano pago",
}


class GroqApiEngine(TranslationEngine):
    """
    Motor de tradução por API Groq.

    engine_id = "groq"
    """

    engine_id = "groq"
    engine_label = "Groq API (Online)"
    needs_config = True  # requer API Key e modelo configurados
    config_fields = [
        "model",
        "base_url",
        "api_key_stored",  # marcador: chave está no cofre
        "instructions",
        "source_language",
        "target_language",
    ]

    def __init__(self):
        self.logger = Logger()
        self._lock = threading.RLock()

        # Configuração (carregada de config.json)
        self._model: str = ""
        self._base_url: str = GROQ_BASE_URL
        self._api_key_stored: bool = False  # chave está no cofre?
        self._instructions: str = self._default_instructions()
        self._source_language: str = "auto"
        self._target_language: str = "pt"

        # Cache da lista de modelos disponíveis na Groq
        self._available_models: List[Dict[str, Any]] = []
        self._models_fetched: bool = False

        # Serviço usado no cofre de credenciais
        self._credential_service: str = "translatevn_groq"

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
        Detecta idioma de origem. A Groq aceita 'source=auto' ou detecta
        automaticamente. Retornamos 'auto' para a API cuidar.
        """
        if not text or not text.strip():
            return "unknown"
        return "auto"

    # --------------------------------------------------------------
    # Acesso seguro à API Key
    # --------------------------------------------------------------
    def _get_api_key(self) -> Optional[str]:
        """Recupera a API Key do cofre seguro."""
        return credential_manager.get_credential(
            self._credential_service, "groq"
        )

    def _set_api_key(self, key: str) -> bool:
        """Grava a API Key no cofre seguro."""
        return credential_manager.set_credential(
            self._credential_service, "groq", key
        )

    def _clear_api_key(self) -> bool:
        return credential_manager.delete_credential(
            self._credential_service, "groq"
        )

    # --------------------------------------------------------------
    # Montagem da requisição HTTP para a Groq
    # --------------------------------------------------------------
    def _build_request(
        self,
        text: str,
    ) -> Optional[Dict[str, Any]]:
        """
        Constrói (url, headers, payload) para a API Groq.
        Retorna None se não houver API Key configurada.
        """
        base_url = (self._base_url or GROQ_BASE_URL).rstrip("/")
        url = f"{base_url}{GROQ_CHAT_ENDPOINT}"

        api_key = self._get_api_key()
        if not api_key:
            return None

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }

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
                "api_key": api_key}

    # --------------------------------------------------------------
    # Extração de texto da resposta da Groq
    # --------------------------------------------------------------
    def _extract_response_text(
        self,
        data: Dict[str, Any],
    ) -> Optional[str]:
        try:
            choices = data.get("choices", [])
            if choices:
                message = choices[0].get("message", {})
                return message.get("content")
            return None
        except Exception:
            return None

    # --------------------------------------------------------------
    # Requisição HTTP com retry e respeito ao Retry-After
    # --------------------------------------------------------------
    def _parse_retry_after(self, resp) -> Optional[float]:
        """Extrai o valor do cabeçalho Retry-After, se presente."""
        try:
            retry_after = resp.headers.get("Retry-After")
            if retry_after is not None:
                return float(retry_after)
        except Exception:
            pass
        return None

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
                    text = self._extract_response_text(data)
                    if text:
                        return True, text, None
                    return False, None, "Resposta da API não contém texto traduzido."

                # Erros que não devem ser retryados
                if resp.status_code in (401, 403):
                    return False, None, (
                        "Erro de autenticação (401/403). Verifique a API Key da Groq."
                    )
                if resp.status_code == 400:
                    try:
                        msg = resp.json().get("error", {}).get("message", str(resp.status_code))
                    except Exception:
                        msg = str(resp.status_code)
                    return False, None, f"Requisição inválida (400): {msg}"

                # Erros transitórios: retry
                if resp.status_code == 429:
                    retry_after = self._parse_retry_after(resp)
                    if retry_after is not None:
                        wait = retry_after
                    else:
                        wait = RETRY_BACKOFF_BASE ** attempt
                    last_error = f"Limite de requisições excedido (429). Aguardando {wait:.1f}s..."
                elif 500 <= resp.status_code < 600:
                    wait = RETRY_BACKOFF_BASE ** attempt
                    last_error = f"Servidor indisponível ({resp.status_code}). Tentando novamente em {wait:.1f}s..."
                else:
                    wait = RETRY_BACKOFF_BASE ** attempt
                    last_error = f"Erro inesperado da API ({resp.status_code}). Tentando novamente em {wait:.1f}s..."

            except requests.exceptions.Timeout:
                wait = RETRY_BACKOFF_BASE ** attempt
                last_error = f"Tempo limite esgotado ao contatar a API Groq. Tentando novamente em {wait:.1f}s..."
            except requests.exceptions.ConnectionError:
                wait = RETRY_BACKOFF_BASE ** attempt
                last_error = f"Falha de conexão com a API Groq. Tentando novamente em {wait:.1f}s..."
            except requests.exceptions.RequestException as exc:
                wait = RETRY_BACKOFF_BASE ** attempt
                last_error = f"Erro na requisição: {exc}. Tentando novamente em {wait:.1f}s..."

            # Se não for a última tentativa, espera com backoff
            if attempt < MAX_RETRIES:
                self.logger.warning(f"Groq API: {last_error}")
                time.sleep(wait)

        return False, None, last_error or "Falha desconhecida na API Groq."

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

        request_info = self._build_request(protected_text)
        if request_info is None:
            return text, False

        ok, translated, error = self._request_with_retry(request_info)
        if not ok:
            self.logger.error(f"Groq API: {error}")
            return text, False

        # Restaura estruturas Ren'Py na resposta
        translated_str = translated if translated is not None else ""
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
            return False, "Nenhuma API Key da Groq configurada."
        try:
            ok, _ = self.translate("Hello")
            if ok:
                return True, None
            return False, "Falha ao testar conexão: resposta vazia."
        except Exception as exc:
            return False, str(exc)

    # --------------------------------------------------------------
    # Listagem dinâmica de modelos da Groq
    # --------------------------------------------------------------
    def fetch_available_models(
        self,
        api_key: Optional[str] = None,
    ) -> Tuple[bool, List[Dict[str, Any]], Optional[str]]:
        """
        Consulta a API Groq para obter a lista de modelos disponíveis.

        Se api_key for fornecido, usa essa chave (não salva no cofre).
        Caso contrário, usa a chave armazenada no cofre seguro.

        Retorna (sucesso, lista_de_modelos_com_metadados, mensagem_erro).

        Cada item da lista é um dict com:
          - id: ID do modelo na Groq
          - object: tipo do objeto (geralmente "model")
          - created: timestamp de criação
          - owned_by: organização responsável
          - free_tier: bool ou None (True se confirmado no plano Free,
            False se confirmado como pago, None se não confirmado)
          - context_window: tamanho do contexto, quando conhecido
          - notes: observações adicionais
          - source: fonte da classificação de preço
          - last_updated: data da última atualização dos metadados
        """
        # Usa a chave fornecida ou a do cofre
        if api_key is not None:
            effective_key = api_key
        else:
            effective_key = self._get_api_key()

        if not effective_key:
            return False, [], "Nenhuma API Key da Groq configurada."

        base_url = (self._base_url or GROQ_BASE_URL).rstrip("/")
        url = f"{base_url}{GROQ_MODELS_ENDPOINT}"
        headers = {
            "Authorization": f"Bearer {effective_key}",
        }

        try:
            resp = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except (ValueError, KeyError):
                    return False, [], "Resposta da API Groq não contém JSON válido."

                models = []
                for item in data.get("data", []):
                    model_id = item.get("id")
                    if not model_id:
                        continue

                    # Determina classificação de preço (não vem da API)
                    free_tier = None
                    notes = ""
                    source = ""
                    last_updated = ""
                    context_window = None

                    if model_id in GROQ_FREE_MODELS:
                        meta = GROQ_FREE_MODELS[model_id]
                        free_tier = True
                        notes = meta["notes"]
                        source = meta["source"]
                        last_updated = meta["last_updated"]
                        context_window = meta.get("context_window")
                    elif model_id in GROQ_PAID_MODELS:
                        free_tier = False
                        notes = GROQ_PAID_MODELS[model_id]

                    models.append({
                        "id": model_id,
                        "object": item.get("object", "model"),
                        "created": item.get("created"),
                        "owned_by": item.get("owned_by", "desconhecido"),
                        "free_tier": free_tier,
                        "context_window": context_window,
                        "notes": notes,
                        "source": source,
                        "last_updated": last_updated,
                    })

                # Ordena: gratuitos primeiro, depois pagos, depois não classificados
                models.sort(key=lambda m: (
                    0 if m["free_tier"] is True else
                    1 if m["free_tier"] is None else
                    2,
                    m["id"].lower()
                ))

                self._available_models = models
                self._models_fetched = True
                return True, models, None

            elif resp.status_code in (401, 403):
                return False, [], "Erro de autenticação (401/403). A API Key da Groq pode ser inválida ou expirada."
            elif resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After")
                if retry_after:
                    return False, [], f"Limite de requisições excedido (429). Tente novamente em {retry_after}s."
                return False, [], "Limite de requisições excedido (429). Tente novamente mais tarde."
            elif 500 <= resp.status_code < 600:
                return False, [], f"Servidor da Groq indisponível (HTTP {resp.status_code}). Tente novamente mais tarde."
            else:
                return False, [], f"Erro ao consultar modelos da Groq (HTTP {resp.status_code})."
        except requests.exceptions.Timeout:
            return False, [], "Tempo limite esgotado ao consultar modelos da Groq."
        except requests.exceptions.ConnectionError:
            return False, [], "Falha de conexão ao consultar modelos da Groq."
        except requests.exceptions.RequestException as exc:
            return False, [], f"Erro ao consultar modelos da Groq: {exc}"

    def get_available_models(self) -> List[Dict[str, Any]]:
        """Retorna a lista de modelos em cache, se já foi buscada."""
        return list(self._available_models)

    def has_api_key(self) -> bool:
        """
        Verifica se há uma API Key armazenada no cofre seguro.
        Não retorna a chave, apenas confirma sua presença.
        """
        try:
            key = self._get_api_key()
            return key is not None and len(key) > 0
        except Exception:
            return False

    def clear_cached_models(self) -> None:
        """Limpa o cache de modelos para forçar nova consulta na próxima chamada."""
        self._available_models = []
        self._models_fetched = False

    # --------------------------------------------------------------
    # Contexto narrativo (glossário, personagens, etc.)
    # --------------------------------------------------------------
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
            "model": self._model,
            "base_url": self._base_url,
            "api_key_stored": self._api_key_stored,
            "instructions": self._instructions,
            "source_language": self._source_language,
            "target_language": self._target_language,
        }

    def set_config(self, config: Dict[str, Any]) -> None:
        self._model = config.get("model", "")
        self._base_url = config.get("base_url", GROQ_BASE_URL) or GROQ_BASE_URL
        self._api_key_stored = bool(config.get("api_key_stored", False))
        self._instructions = config.get(
            "instructions", self._default_instructions()
        )
        self._source_language = config.get("source_language", "auto")
        self._target_language = config.get("target_language", "pt")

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
        """A Groq suporta ampla cobertura de idiomas; retorna lista indicativa."""
        return ["auto", "en", "pt", "es", "fr", "de", "it", "ja", "ko",
                "zh", "ar", "hi", "ru", "tr", "pl", "uk", "vi", "th", "id"]
