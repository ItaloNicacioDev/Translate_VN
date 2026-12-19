"""
core/creator_profile_system.py

Sistema coordenador da Biblioteca Inteligente de Perfis de Código Ren'Py.

Integra os quatro componentes:
  - CreatorProfileLibrary  (armazenamento local)
  - CreatorProfileGenerator (geração de perfis)
  - CreatorProfileMatcher   (matching/confiança)
  - CreatorProfileAdapter   (adaptação de regras)

Ponto de entrada para o fluxo de extração da GUI.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from core.logger import Logger
from core.creator_profile_library import CreatorProfileLibrary
from core.creator_profile_generator import CreatorProfileGenerator
from core.creator_profile_matcher import CreatorProfileMatcher
from core.creator_profile_adapter import CreatorProfileAdapter


class CreatorProfileSystem:
    """
    Coordena todo o ciclo de vida dos perfis de criadores:

    1. Após extrair uma VN, consulta a biblioteca por um perfil
       correspondente (matching).
    2. Se encontrar match com confiança suficiente, adapta as regras
       do perfil à nova VN e retorna para uso na organização da
       tradução.
    3. Se não encontrar, gera um novo perfil a partir da estrutura
       analisada e salva na biblioteca.
    4. Expõe métodos de gerenciamento (listar, excluir, renomear,
       consultar) para a UI.
    """

    def __init__(
        self,
        cache_folder: Optional[str] = None,
    ):
        self.logger = Logger()

        # Componentes
        self.library = CreatorProfileLibrary(cache_folder=cache_folder)
        self.generator = CreatorProfileGenerator(
            library=self.library, cache_folder=cache_folder
        )
        self.matcher = CreatorProfileMatcher(
            library=self.library, cache_folder=cache_folder
        )
        self.adapter = CreatorProfileAdapter()

    # -------------------------------------------------
    # Fluxo principal: extração de uma VN
    # -------------------------------------------------

    def process_extraction(
        self,
        game_info: Dict[str, Any],
        extracted_structure: Dict[str, Any],
        auto_create: bool = True,
    ) -> Dict[str, Any]:
        """
        Processa uma VN recém-extraída:

        1. Tenta encontrar um perfil de criador correspondente.
        2. Se encontrado com confiança suficiente -> adapta e retorna.
        3. Se não encontrado -> (opcional) gera um novo perfil.

        Retorna dict com:
          - ok: bool
          - error: str | None
          - action: "matched" | "created" | "none"
          - profile: dict | None
          - adaptation: dict | None (apenas se matched)
          - confidence: float
          - message: str (texto discreto para exibir na UI)
        """
        # 1. Tentar matching
        match_result = self.matcher.match(
            game_info, extracted_structure
        )

        if match_result["matched"]:
            profile = match_result["profile"]
            confidence = match_result["confidence"]

            # 2. Adaptar perfil reconhecido à nova VN
            adapt_result = self.adapter.adapt(
                profile, game_info, extracted_structure
            )

            if not adapt_result["ok"]:
                return {
                    "ok": False,
                    "error": f"Falha ao adaptar perfil: {adapt_result.get('error')}",
                    "action": "none",
                }

            adaptation = adapt_result["adaptation"]

            # Atualiza metadados de uso do perfil
            self.library.update_profile_usage(profile["profile_id"])

            self.logger.info(
                f"Perfil de criador reconhecido: {profile['profile_name']} "
                f"(confiança {confidence:.2f})"
            )

            return {
                "ok": True,
                "error": None,
                "action": "matched",
                "profile": profile,
                "adaptation": adaptation["adaptation"],
                "confidence": confidence,
                "message": (
                    f"Perfil de criador encontrado: {profile['profile_name']}. "
                    f"Adaptando regras de organização..."
                ),
            }

        # 3. Nenhum match confiável — criar novo perfil (se auto_create)
        if auto_create:
            self.logger.info(
                "Nenhum perfil correspondente encontrado. "
                "Gerando novo perfil de criador..."
            )
            gen_result = self.generator.generate_profile(
                game_info, extracted_structure
            )
            if gen_result["ok"]:
                return {
                    "ok": True,
                    "error": None,
                    "action": "created",
                    "profile": gen_result["profile"],
                    "adaptation": None,
                    "confidence": 0.0,
                    "message": (
                        "Perfil de criador não encontrado. "
                        "Criando nova análise de estrutura..."
                    ),
                }
            # Se falhar ao gerar, continua sem perfil (não bloqueia extração)
            self.logger.warning(
                f"Falha ao gerar perfil: {gen_result.get('error')}"
            )

        return {
            "ok": True,
            "error": None,
            "action": "none",
            "profile": None,
            "adaptation": None,
            "confidence": 0.0,
            "message": (
                "Nenhum perfil de criador reconhecido. "
                "Extração seguirá o fluxo padrão."
            ),
        }

    # -------------------------------------------------
    # Gerenciamento da biblioteca (para a UI)
    # -------------------------------------------------

    def list_profiles(self) -> List[Dict[str, Any]]:
        """Lista todos os perfis cadastrados."""
        return self.library.list_profiles()

    def get_profile(self, profile_id: str) -> Optional[Dict[str, Any]]:
        """Retorna o conteúdo completo de um perfil."""
        return self.library.get_profile(profile_id)

    def delete_profile(self, profile_id: str) -> Dict[str, Any]:
        """Exclui um perfil da biblioteca."""
        return self.library.delete_profile(profile_id)

    def rename_profile(
        self, profile_id: str, new_name: str
    ) -> Dict[str, Any]:
        """Renomeia um perfil."""
        return self.library.rename_profile(profile_id, new_name)

    def get_stats(self) -> Dict[str, Any]:
        """Retorna estatísticas da biblioteca."""
        return self.library.get_stats()


__all__ = ["CreatorProfileSystem"]