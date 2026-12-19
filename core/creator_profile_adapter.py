"""
core/creator_profile_adapter.py

Adaptador de perfis de criadores Ren'Py.

Responsabilidades:
  - Adaptar as regras de um perfil reconhecido à estrutura específica
    de uma nova VN.
  - Resolver caminhos relativos (não usar caminhos absolutos).
  - Identificar diferenças entre projetos do mesmo criador.
  - Validar diretórios de destino.
  - Verificar a existência dos arquivos necessários.
  - Impedir a utilização de caminhos inexistentes.
  - Evitar sobrescrever arquivos originais da VN.

O adaptador NÃO modifica os arquivos originais da VN. Ele apenas
calcula onde os arquivos traduzidos devem ser colocados com base nas
regras do perfil, adaptadas à estrutura real da nova VN.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.logger import Logger


class CreatorProfileAdapter:
    """
    Adapta regras de um perfil de criador reconhecido à nova VN.
    """

    def __init__(self):
        self.logger = Logger()

    # -------------------------------------------------
    # Adaptar perfil à nova VN
    # -------------------------------------------------

    def adapt(
        self,
        profile: Dict[str, Any],
        game_info: Dict[str, Any],
        extracted_structure: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Adapta as regras do perfil à estrutura da nova VN.

        Retorna dict com:
          - ok: bool
          - error: str | None
          - adaptation: dict com caminhos e regras adaptadas
        """
        try:
            game_folder = Path(game_info.get("game_folder", ""))
            root_path = Path(game_info.get("root_path", ""))
            tl_languages = game_info.get("tl_languages", [])

            trans_struct = profile.get("translation_structure", {})
            install_rules = profile.get("installation_rules", {})
            fingerprint = profile.get("creator_fingerprint", {})

            # Determina o idioma de tradução alvo
            # (usa o do perfil se a nova VN não tiver tl_languages)
            target_lang = self._resolve_target_language(
                trans_struct, tl_languages
            )

            # Caminho da pasta de tradução: game/tl/<idioma>/
            tl_folder = game_folder / "tl" / target_lang if target_lang else None

            # Regras de colocação de arquivos adaptadas
            placement_rules = self._adapt_placement_rules(
                install_rules.get("rules", []),
                fingerprint,
                game_folder,
                extracted_structure,
            )

            # Valida se os diretórios de destino existem ou podem ser criados
            validation = self._validate_destinations(
                tl_folder, placement_rules, game_folder
            )

            # Verifica não-sobrescrita de originais
            safety = self._check_safety(
                install_rules, game_folder, tl_folder
            )

            adaptation = {
                "profile_id": profile.get("profile_id", ""),
                "profile_name": profile.get("profile_name", ""),
                "target_language": target_lang,
                "translation_folder": str(tl_folder) if tl_folder else "",
                "game_folder": str(game_folder),
                "root_path": str(root_path),
                "placement_rules": placement_rules,
                "preserve_original_files": install_rules.get(
                    "preserve_original_files", True
                ),
                "preserve_renpy_tags": install_rules.get(
                    "preserve_renpy_tags", True
                ),
                "preserve_placeholders": install_rules.get(
                    "preserve_placeholders", True
                ),
                "validation": validation,
                "safety": safety,
                "can_apply": validation.get("ok", False)
                and safety.get("safe", False),
            }

            self.logger.info(
                f"Perfil adaptado: {profile.get('profile_name')} -> "
                f"can_apply={adaptation['can_apply']}"
            )

            return {"ok": True, "error": None, "adaptation": adaptation}

        except Exception as exc:
            self.logger.error(f"Falha ao adaptar perfil: {exc}")
            return {"ok": False, "error": str(exc)}

    # -------------------------------------------------
    # Resolução de idioma alvo
    # -------------------------------------------------

    @staticmethod
    def _resolve_target_language(
        trans_struct: Dict[str, Any],
        tl_languages: List[str],
    ) -> Optional[str]:
        """
        Resolve o código de idioma da pasta de tradução.

        Prioridade:
          1. Se a nova VN já tem tl_languages, usa o primeiro (idioma
             que o jogo já traz nativamente — o perfil foi gerado com
             base nessa convenção).
          2. Senão, usa o language_directory do perfil.
        """
        if tl_languages:
            return tl_languages[0]
        stored_lang = trans_struct.get("language_directory") or ""
        return stored_lang or None

    # -------------------------------------------------
    # Adaptação de regras de colocação
    # -------------------------------------------------

    def _adapt_placement_rules(
        self,
        stored_rules: List[Dict[str, Any]],
        fingerprint: Dict[str, Any],
        game_folder: Path,
        extracted_structure: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """
        Adapta as regras de colocação de arquivos do perfil à nova VN.

        Não copia caminhos absolutos. Resolve tudo em relação à
        game_folder da nova VN.
        """
        adapted: List[Dict[str, Any]] = []

        stored_dir_patterns = set(
            fingerprint.get("directory_patterns", [])
        )
        new_dirs = extracted_structure.get("top_level_directories", [])

        for rule in stored_rules:
            rule_type = rule.get("type", "")

            if rule_type == "translation_folder":
                # Mantém a regra genérica; o caminho exato é resolvido
                # pelo chamador com base no game_folder atual.
                adapted.append(
                    {
                        "type": rule_type,
                        "target_template": "game/tl/<idioma>/",
                        "description": rule.get("description", ""),
                    }
                )
                continue

            if rule_type == "preserve_subfolder_structure":
                # Adapta: mantém subpastas que existem tanto no perfil
                # quanto na nova VN.
                common_dirs = sorted(
                    stored_dir_patterns & set(new_dirs)
                )
                adapted.append(
                    {
                        "type": rule_type,
                        "subfolders": common_dirs,
                        "description": (
                            "Manter estrutura de subpastas comuns: "
                            + ", ".join(common_dirs)
                        ),
                    }
                )
                continue

            if rule_type == "preserve_originals":
                adapted.append(
                    {
                        "type": rule_type,
                        "description": (
                            "Não sobrescrever arquivos .rpy originais."
                        ),
                    }
                )
                continue

            # Regras desconhecidas: mantém como referência
            adapted.append(
                {
                    "type": rule_type,
                    "description": rule.get("description", ""),
                }
            )

        return adapted

    # -------------------------------------------------
    # Validação de destinos
    # -------------------------------------------------

    def _validate_destinations(
        self,
        tl_folder: Optional[Path],
        placement_rules: List[Dict[str, Any]],
        game_folder: Path,
    ) -> Dict[str, Any]:
        """
        Valida se os diretórios de destino existem ou podem ser criados
        sem comprometer a estrutura original.
        """
        errors: List[str] = []
        warnings: List[str] = []

        # A pasta de tradução pode ser criada (não existe ainda)
        if tl_folder:
            if tl_folder.exists() and not tl_folder.is_dir():
                errors.append(
                    f"Caminho de tradução existe mas não é pasta: {tl_folder}"
                )
            elif tl_folder.exists():
                warnings.append(
                    f"Pasta de tradução já existe: {tl_folder}"
                )

        # Valida subpastas de colocação (se referenciam diretórios
        # que devem existir no jogo)
        for rule in placement_rules:
            for sub in rule.get("subfolders", []):
                target = game_folder / sub
                if not target.exists():
                    warnings.append(
                        f"Subpasta referenciada não existe no jogo: {sub}"
                    )

        return {
            "ok": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
        }

    # -------------------------------------------------
    # Verificação de segurança
    # -------------------------------------------------

    def _check_safety(
        self,
        install_rules: Dict[str, Any],
        game_folder: Path,
        tl_folder: Optional[Path],
    ) -> Dict[str, Any]:
        """
        Verifica se aplicar o perfil é seguro:
        - Não sobrescreve arquivos originais .rpy.
        - Não escreve fora de game/tl/.
        """
        safe = True
        reasons: List[str] = []

        preserve = install_rules.get("preserve_original_files", True)
        if not preserve:
            safe = False
            reasons.append(
                "preserve_original_files está desabilitado no perfil."
            )

        # A pasta de tradução deve ficar dentro de game/tl/
        if tl_folder:
            try:
                tl_folder.relative_to(game_folder / "tl")
            except ValueError:
                safe = False
                reasons.append(
                    f"Pasta de tradução fica fora de game/tl/: {tl_folder}"
                )

        return {
            "safe": safe,
            "reasons": reasons,
        }

    # -------------------------------------------------
    # Calcular caminhos de destino para arquivos traduzidos
    # -------------------------------------------------

    def destination_for_source(
        self,
        source_file: str,
        adaptation: Dict[str, Any],
    ) -> Optional[str]:
        """
        Dado um arquivo de origem (script .rpy da VN), retorna o
        caminho de destino para o arquivo de tradução correspondente,
        adaptado ao perfil.

        Exemplo:
          source: game/script_chapter1.rpy
          destino: game/tl/english/script_chapter1.rpy
        """
        if not adaptation.get("can_apply", False):
            return None

        tl_folder = adaptation.get("translation_folder", "")
        if not tl_folder:
            return None

        source_path = Path(source_file)
        # Mantém o mesmo nome de arquivo (padrão Ren'Py: tl/<idioma>/mesmo_nome.rpy)
        destination = Path(tl_folder) / source_path.name
        return str(destination)

    def destination_for_force_language(
        self,
        adaptation: Dict[str, Any],
        language_code: str,
    ) -> Optional[str]:
        """
        Retorna o caminho do arquivo de força de idioma (raiz do game/).
        """
        game_folder = adaptation.get("game_folder", "")
        if not game_folder:
            return None
        return str(Path(game_folder) / f"zzz_force_language__translatevn_{language_code}.rpy")


__all__ = ["CreatorProfileAdapter"]