"""
core/creator_profile_generator.py

Gerador de perfis de criadores Ren'Py.

Responsabilidades:
  - Receber os dados estruturais de uma VN extraída (saída do detector +
    estrutura de arquivos na pasta temp).
  - Analisar padrões do projeto (diretórios, nomenclatura, scripts,
    estrutura de tradução).
  - Gerar um perfil JSON versionado e consistente.
  - Calcular um "impressão digital" (fingerprint) do criador com base
    em múltiplos indicadores estruturais (não apenas nome do jogo/dev).
  - Validar o perfil antes de salvar.
  - Salvar na biblioteca local via CreatorProfileLibrary.

Não armazena caminhos absolutos nem conteúdo integral de scripts.
Tudo é baseado em padrões relativos e heurísticas estruturais.
"""

from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.logger import Logger
from core.creator_profile_library import CreatorProfileLibrary


class CreatorProfileGenerator:
    """
    Gera perfis de criadores a partir da estrutura de uma VN Ren'Py
    extraída.

    O perfil captura:
      - Estrutura de diretórios (pastas dentro de game/).
      - Padrões de nomenclatura de arquivos .rpy.
      - Distribuição de scripts por pasta.
      - Assinaturas de código (palavras-chave Ren'Py comuns, labels,
        caracteres definidos).
      - Estrutura de tradução (game/tl/<idioma>/).
      - Regras de preservação.
    """

    def __init__(
        self,
        library: Optional[CreatorProfileLibrary] = None,
        cache_folder: Optional[str] = None,
    ):
        self.logger = Logger()
        self.library = library or CreatorProfileLibrary(
            cache_folder=cache_folder
        )

    # -------------------------------------------------
    # Geração de perfil
    # -------------------------------------------------

    def generate_profile(
        self,
        game_info: Dict[str, Any],
        extracted_structure: Dict[str, Any],
        profile_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Gera um perfil JSON a partir dos dados de uma VN extraída.

        Parâmetros:
          - game_info: dicionário retornado por RenPyDetector.detect().
          - extracted_structure: dicionário com a estrutura de arquivos
            da pasta temp de extração (pastas, arquivos .rpy, etc.).
          - profile_name: nome opcional para o perfil. Se não fornecido,
            usa "Criador - <nome do jogo>".

        Retorna dict com:
          - ok: bool
          - error: str | None
          - profile: dict (o perfil gerado, se ok)
          - profile_id: str
        """
        try:
            game_path = game_info.get("root_path", "")
            game_folder = game_info.get("game_folder", "")
            engine = game_info.get("engine", "RenPy")
            source_language = game_info.get("source_language") or "auto"
            tl_languages = game_info.get("tl_languages", [])
            scripts = game_info.get("scripts", [])

            # Gera um ID estável para o criador baseado no fingerprint
            fingerprint = self._compute_fingerprint(
                game_info, extracted_structure
            )
            profile_id = self._stable_id(fingerprint)

            # Nome do perfil: usa o autor do jogo (define author = "..." em
            # options.rpy) quando disponível, senão cai de volta para o nome
            # da obra.
            author = (game_info.get("author") or "").strip()
            source_game = Path(game_path).name if game_path else "desconhecido"
            if not profile_name:
                if author:
                    profile_name = author
                else:
                    profile_name = f"Criador - {source_game}"

            # Estrutura de tradução detectada
            translation_structure = self._analyze_translation_structure(
                game_folder, tl_languages
            )

            # Regras de instalação
            installation_rules = {
                "preserve_original_files": True,
                "preserve_renpy_tags": True,
                "preserve_placeholders": True,
                "rules": self._derive_installation_rules(
                    extracted_structure, translation_structure
                ),
            }

            # Reconhecimento
            recognition = {
                "confidence_threshold": 0.80,
                "matching_features": fingerprint.get(
                    "matching_features", []
                ),
            }

            # Metadados
            now = time.strftime("%Y-%m-%dT%H:%M:%S")
            metadata = {
                "created_at": now,
                "last_used": now,
                "source_game": source_game,
                "games_recognized": 1,
            }

            profile = {
                "profile_version": 1,
                "profile_id": profile_id,
                "profile_name": profile_name,
                "engine": engine,
                "creator_fingerprint": fingerprint,
                "translation_structure": translation_structure,
                "installation_rules": installation_rules,
                "recognition": recognition,
                "metadata": metadata,
            }

            # Salva na biblioteca
            result = self.library.save_profile(profile)
            if not result["ok"]:
                return {
                    "ok": False,
                    "error": f"Falha ao salvar perfil: {result.get('error')}",
                }

            self.logger.info(
                f"Perfil de criador gerado: {profile_id} "
                f"({profile_name})"
            )

            return {
                "ok": True,
                "error": None,
                "profile": profile,
                "profile_id": profile_id,
            }

        except Exception as exc:
            self.logger.error(f"Falha ao gerar perfil: {exc}")
            return {"ok": False, "error": str(exc)}

    # -------------------------------------------------
    # Fingerprint do criador
    # -------------------------------------------------

    def _compute_fingerprint(
        self,
        game_info: Dict[str, Any],
        extracted_structure: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Computa a impressão digital do criador com base em múltiplos
        indicadores estruturais.

        Não utiliza apenas o nome do desenvolvedor ou do jogo.
        Combina:
          - Padrões de diretório (pastas dentro de game/).
          - Padrões de nomenclatura de .rpy.
          - Distribuição de scripts por subpasta.
          - Assinaturas de código (labels, define, characters).
          - Estrutura de pastas de tradução.
        """
        game_folder = game_info.get("game_folder", "")
        scripts = game_info.get("scripts", [])
        tl_languages = game_info.get("tl_languages", [])
        source_language = game_info.get("source_language")

        directory_patterns: List[str] = []
        script_patterns: List[str] = []
        naming_conventions: List[str] = []
        code_signatures: List[str] = []
        matching_features: List[str] = []

        game_path = Path(game_folder) if game_folder else None

        # --- Padrões de diretório ---
        if game_path and game_path.exists():
            subdirs = sorted(
                p.name for p in game_path.iterdir()
                if p.is_dir() and not p.name.startswith(".")
            )
            directory_patterns = subdirs
            if subdirs:
                matching_features.append(
                    f"directorios: {', '.join(subdirs[:8])}"
                )

        # --- Padrões de nomenclatura de .rpy ---
        rpy_names = [Path(s).name for s in scripts]
        if rpy_names:
            # Detecta prefixos comuns (ex: "chapter_", "day_", "scene_")
            prefixes = self._detect_common_prefixes(rpy_names)
            if prefixes:
                naming_conventions.append(
                    f"prefixos_rpy: {', '.join(prefixes[:5])}"
                )
                matching_features.append(
                    f"prefixos_rpy: {', '.join(prefixes[:5])}"
                )

            # Detecta sufixos comuns
            suffixes = self._detect_common_suffixes(rpy_names)
            if suffixes:
                naming_conventions.append(
                    f"sufixos_rpy: {', '.join(suffixes[:5])}"
                )
                matching_features.append(
                    f"sufixos_rpy: {', '.join(suffixes[:5])}"
                )

            script_patterns = rpy_names[:20]  # amostra dos nomes

        # --- Assinaturas de código (analisa conteúdo dos .rpy) ---
        signatures = self._extract_code_signatures(scripts)
        code_signatures = signatures
        if signatures:
            matching_features.append(
                f"assinaturas: {', '.join(signatures[:6])}"
            )

        # --- Estrutura de tradução ---
        if tl_languages:
            matching_features.append(
                f"tl_idiomas: {', '.join(tl_languages[:5])}"
            )
        if source_language:
            matching_features.append(f"idioma_origem: {source_language}")

        # --- Estrutura de arquivos na extração ---
        if extracted_structure:
            top_level_dirs = extracted_structure.get(
                "top_level_directories", []
            )
            if top_level_dirs:
                directory_patterns = list(
                    dict.fromkeys(
                        directory_patterns + top_level_dirs[:8]
                    )
                )

        # Remove duplicatas preservando ordem
        def _uniq(seq: List[str]) -> List[str]:
            seen = set()
            out = []
            for item in seq:
                if item and item not in seen:
                    seen.add(item)
                    out.append(item)
            return out

        fingerprint = {
            "directory_patterns": _uniq(directory_patterns),
            "script_patterns": _uniq(script_patterns),
            "naming_conventions": _uniq(naming_conventions),
            "code_signatures": _uniq(code_signatures),
            "matching_features": matching_features,
        }

        return fingerprint

    @staticmethod
    def _stable_id(fingerprint: Dict[str, Any]) -> str:
        """
        Gera um ID estável e determinístico a partir do fingerprint.
        Mesmo criador = mesmo ID, independente do nome do jogo.
        """
        components: List[str] = []
        for key in (
            "directory_patterns",
            "script_patterns",
            "naming_conventions",
            "code_signatures",
        ):
            items = fingerprint.get(key, [])
            components.append(f"{key}:{','.join(sorted(items))}")

        combined = "||".join(components)
        digest = hashlib.sha256(combined.encode("utf-8")).hexdigest()[:16]
        return f"creator_{digest}"

    # -------------------------------------------------
    # Helpers de detecção de padrões
    # -------------------------------------------------

    @staticmethod
    def _detect_common_prefixes(names: List[str]) -> List[str]:
        """Detecta prefixos comuns antes do primeiro '_' ou '-' nos nomes
        de arquivos .rpy."""
        prefixes = {}
        for name in names:
            stem = Path(name).stem
            for sep in ("_", "-"):
                if sep in stem:
                    prefix = stem.split(sep, 1)[0]
                    if len(prefix) >= 2:
                        prefixes[prefix] = prefixes.get(prefix, 0) + 1
                    break
        # Retorna prefixos que aparecem em pelo menos 2 arquivos
        return sorted(
            [p for p, c in prefixes.items() if c >= 2],
            key=lambda p: prefixes[p],
            reverse=True,
        )[:8]

    @staticmethod
    def _detect_common_suffixes(names: List[str]) -> List[str]:
        """Detecta sufixos comuns após o último '_' nos nomes de .rpy."""
        suffixes = {}
        for name in names:
            stem = Path(name).stem
            if "_" in stem:
                suffix = stem.rsplit("_", 1)[-1]
                if len(suffix) >= 2:
                    suffixes[suffix] = suffixes.get(suffix, 0) + 1
        return sorted(
            [s for s, c in suffixes.items() if c >= 2],
            key=lambda s: suffixes[s],
            reverse=True,
        )[:8]

    @staticmethod
    def _extract_code_signatures(scripts: List[str]) -> List[str]:
        """
        Extrai assinaturas de código dos arquivos .rpy (labels, define,
        characters, screens). Lê apenas o início de cada arquivo para
        não consumir muita memória.
        """
        signatures: Dict[str, int] = {}
        label_re = re.compile(r"^\s*label\s+(\w+)", re.MULTILINE)
        define_re = re.compile(r"^\s*define\s+(\w+)", re.MULTILINE)
        character_re = re.compile(
            r"^\s*(\w+)\s*=\s*Character\(", re.MULTILINE
        )
        screen_re = re.compile(r"^\s*screen\s+(\w+)", re.MULTILINE)

        for script_path in scripts[:30]:  # limita para performance
            try:
                text = Path(script_path).read_text(
                    encoding="utf-8", errors="ignore"
                )
            except Exception:
                continue

            for match in label_re.finditer(text):
                key = f"label:{match.group(1)}"
                signatures[key] = signatures.get(key, 0) + 1
            for match in define_re.finditer(text):
                key = f"define:{match.group(1)}"
                signatures[key] = signatures.get(key, 0) + 1
            for match in character_re.finditer(text):
                key = f"character:{match.group(1)}"
                signatures[key] = signatures.get(key, 0) + 1
            for match in screen_re.finditer(text):
                key = f"screen:{match.group(1)}"
                signatures[key] = signatures.get(key, 0) + 1

        # Retorna as assinaturas mais frequentes (aparecem em >= 2 arquivos)
        common = [
            k for k, v in signatures.items() if v >= 2
        ]
        return sorted(common, key=lambda k: signatures[k], reverse=True)[:12]

    # -------------------------------------------------
    # Estrutura de tradução
    # -------------------------------------------------

    @staticmethod
    def _analyze_translation_structure(
        game_folder: str, tl_languages: List[str]
    ) -> Dict[str, Any]:
        """Analisa como o criador organiza arquivos de tradução."""
        structure = {
            "translation_directory": "game/tl",
            "language_directory": tl_languages[0] if tl_languages else "",
            "script_organization": "flat",
            "file_placement_rules": [],
        }

        game_path = Path(game_folder) if game_folder else None
        tl_base = game_path / "tl" if game_path else None

        if tl_base and tl_base.exists():
            subdirs = [p.name for p in tl_base.iterdir() if p.is_dir()]
            if subdirs:
                structure["script_organization"] = "by_language"
                structure["language_directory"] = subdirs[0]

        # Verifica se scripts estão em subpastas dentro de game/
        if game_path:
            rpy_in_subdirs = list(game_path.rglob("*.rpy"))
            if rpy_in_subdirs:
                top_level_dirs = set()
                for f in rpy_in_subdirs:
                    try:
                        rel = f.relative_to(game_path)
                        if len(rel.parts) > 1:
                            top_level_dirs.add(rel.parts[0])
                    except ValueError:
                        pass
                if top_level_dirs:
                    structure["script_organization"] = "by_directory"
                    structure["file_placement_rules"] = sorted(
                        top_level_dirs
                    )

        return structure

    @staticmethod
    def _derive_installation_rules(
        extracted_structure: Dict[str, Any],
        translation_structure: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Deriva regras de instalação com base na estrutura observada."""
        rules: List[Dict[str, Any]] = []

        lang_dir = translation_structure.get("language_directory") or ""
        if lang_dir:
            rules.append(
                {
                    "type": "translation_folder",
                    "target": f"game/tl/{lang_dir}",
                    "description": (
                        f"Arquivos de tradução vão para game/tl/{lang_dir}/"
                    ),
                }
            )

        org = translation_structure.get("script_organization", "flat")
        if org == "by_directory":
            rules.append(
                {
                    "type": "preserve_subfolder_structure",
                    "description": (
                        "Manter estrutura de subpastas dos scripts originais."
                    ),
                }
            )

        rules.append(
            {
                "type": "preserve_originals",
                "description": "Não sobrescrever arquivos .rpy originais.",
            }
        )

        return rules