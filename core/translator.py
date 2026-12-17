"""
translator.py

Mantido para retrocompatibilidade de imports. Os provedores de tradução
antigos (Google, MyMemory, LibreTranslate, DeepL, Microsoft, Yandex)
foram removidos. O TranslateVN agora oferece somente dois motores:

- IA Local (core/ai_local.py)
- IA por API - Groq (core/groq_api.py)

Esta classe não implementa mais nenhum provedor de tradução.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from core.translation_interface import TranslationEngine


class Translator(TranslationEngine):
    """
    Placeholder mantido para nao quebrar imports existentes.
    Nao implementa nenhum provedor de traducao.
    """

    engine_id = "google"
    engine_label = "Google Translate (removido)"
    needs_config = True
    config_fields: List[str] = []

    def set_source_language(self, language: str) -> None:
        pass

    def set_target_language(self, language: str) -> None:
        pass

    def translate(self, text: str) -> Tuple[str, bool]:
        return text, False

    def translate_list(
        self,
        texts: List[str],
    ) -> Tuple[List[Tuple[str, bool]], bool]:
        return [(t, False) for t in texts], False

    def detect_language(self, text: str) -> str:
        return "unknown"

    def is_ready(self) -> bool:
        return False

    def load(self) -> bool:
        return False

    def unload(self) -> bool:
        return True

    def test_connection(self) -> Tuple[bool, Optional[str]]:
        return False, "Provedor Google Tradutor removido. Use IA Local ou Groq API."

    def get_supported_languages(self) -> List[str]:
        return []

    def get_config(self) -> Dict[str, Any]:
        return {}

    def set_config(self, config: Dict[str, Any]) -> None:
        pass


__all__ = ["Translator"]
