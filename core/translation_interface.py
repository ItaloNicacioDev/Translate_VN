"""
core/translation_interface.py

Interface comum para todos os motores de tradução do TranslateVN.

Qualquer motor (Google Tradutor, IA Local, IA por API) deve implementar
esta classe abstrata. A GUI não precisa conhecer detalhes internos de
cada implementação -- só precisa desta interface.

Os motores são independentes e intercambiáveis.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List, Tuple, Optional, Dict, Any


class TranslationEngine(ABC):
    """
    Interface comum de tradução.

    Todo motor DEVE:
      1. Definir engine_id e engine_label.
      2. Implementar set_source_language / set_target_language.
      3. Implementar translate(text) -> (texto_traduzido, sucesso).
      4. Implementar translate_list(texts) -> (results, interrupted).
      5. Implementar detect_language(text) -> str.
      6. Implementar is_ready(), load(), unload().
      7. Implementar test_connection() -> (ok, mensagem_erro|None).
      8. Implementar get_supported_languages() -> list[str].
      9. Declarar needs_config (True se precisa de configuração do usuário).
     """

    # Identificador único do motor (ex: "google", "local", "api")
    engine_id: str = "base"
    # Rótulo amigável exibido na UI
    engine_label: str = "Base"
    # Se True, o motor exige configuração do usuário antes de funcionar
    needs_config: bool = False
    # Campos extras de configuração que o motor aceita (ex: ["api_key", "base_url"])
    config_fields: List[str] = []

    # -------------------------------------------------
    # Parâmetros usados pelo harness de progresso da GUI
    # (_translate_with_progress em gui_api.py). Precisam ser
    # atributos de classe para que todos os motores possam ser
    # usados de forma intercambiável pelo mesmo harness.
    # -------------------------------------------------
    MAX_RETRY_ROUNDS: int = 1
    RETRY_BACKOFF_SECONDS: List[float] = [2, 5, 15, 30]
    MAX_WORKERS: int = 2
    REQUEST_DELAY_SECONDS: float = 0.05
    BATCH_SIZE: int = 8
    BATCH_PAUSE_SECONDS: float = 0
    # Tamanho do pedaço enviado de cada vez pelo harness da GUI quando o
    # motor usa inferência em lote. O cancelamento só é verificado entre
    # pedaços: com frases longas, um lote de 32 pode levar ~5s. 16 mantém
    # a velocidade e reduz a espera para ~2s.
    BATCH_CHECK_SIZE: int = 16
    # True quando o motor implementa translate_list() com inferência em lote
    # (ex.: CTranslate2). Nesse caso o harness da GUI usa lotes em vez de
    # uma thread por linha.
    supports_batched_translation: bool = False

    @abstractmethod
    def set_source_language(self, language: str) -> None:
        """Define o idioma de origem."""
        ...

    @abstractmethod
    def set_target_language(self, language: str) -> None:
        """Define o idioma de destino."""
        ...

    @abstractmethod
    def translate(self, text: str) -> Tuple[str, bool]:
        """
        Traduz um único texto.
        Retorna (texto_traduzido, sucesso).
        """
        ...

    @abstractmethod
    def translate_list(
        self,
        texts: List[str],
    ) -> Tuple[List[Tuple[str, bool]], bool]:
        """
        Traduz uma lista de textos.
        Retorna (lista_de_(texto, sucesso), interrompido).
        """
        ...

    @abstractmethod
    def detect_language(self, text: str) -> str:
        """Detecta o idioma de origem de um texto. Retorna código ou 'unknown'."""
        ...

    @abstractmethod
    def is_ready(self) -> bool:
        """True se o motor está carregado e pronto para traduzir."""
        ...

    @abstractmethod
    def load(self) -> bool:
        """
        Carrega o modelo/recursos sob demanda.
        Retorna True se carregou com sucesso.
        """
        ...

    @abstractmethod
    def unload(self) -> bool:
        """
        Libera o modelo/recursos (RAM).
        Retorna True se descarregou com sucesso.
        """
        ...

    @abstractmethod
    def test_connection(self) -> Tuple[bool, Optional[str]]:
        """
        Testa a conexão/configuração do motor.
        Retorna (ok, None) se sucesso, ou (False, mensagem_erro).
        """
        ...

    @abstractmethod
    def get_supported_languages(self) -> List[str]:
        """Retorna lista de códigos de idiomas suportados."""
        ...

    def get_config(self) -> Dict[str, Any]:
        """Retorna configurações atuais do motor (para salvar em config.json)."""
        return {}

    def set_config(self, config: Dict[str, Any]) -> None:
        """Aplica configurações salvas."""
        ...

    # -------------------------------------------------
    # Helpers compartilhados de proteção Ren'Py
    # -------------------------------------------------
    @staticmethod
    def protect_renpy(text: str) -> Tuple[str, List[str]]:
        """Aplica proteção Ren'Py (tags, placeholders, aspas escapadas, etc.)."""
        from core.renpy_protect import protect
        return protect(text)

    @staticmethod
    def restore_renpy(text: str, protected: List[str]) -> str:
        """Restaura trechos protegidos após a tradução."""
        from core.renpy_protect import restore
        return restore(text, protected)


__all__ = ["TranslationEngine"]
