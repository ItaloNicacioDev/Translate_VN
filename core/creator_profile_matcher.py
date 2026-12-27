"""
core/creator_profile_matcher.py

Matcher de perfis de criadores Ren'Py.

Responsabilidades:
  - Analisar a estrutura de uma nova VN extraída.
  - Comparar padrões estruturais com os perfis existentes na biblioteca.
  - Calcular uma pontuação de confiança para cada candidato.
  - Evitar correspondências baseadas apenas em estruturas genéricas
    do Ren'Py (ex: só ter pasta game/ e arquivos .rpy não é suficiente).
  - Retornar o perfil mais compatível quando houver evidências suficientes.

O reconhecimento é conservador: exige múltiplas evidências estruturais
e não confia apenas no nome do desenvolvedor ou do jogo.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.logger import Logger
from core.creator_profile_library import CreatorProfileLibrary


class CreatorProfileMatcher:
    """
    Compara a estrutura de uma nova VN com perfis de criadores
    armazenados localmente e retorna o melhor match com pontuação
    de confiança.
    """

    # Peso de cada categoria no cálculo de confiança (soma = 1.0).
    WEIGHTS = {
        "directory_patterns": 0.25,
        "script_patterns": 0.20,
        "naming_conventions": 0.20,
        "code_signatures": 0.25,
        "translation_structure": 0.10,
    }

    # Limiar mínimo para considerar um match válido.
    # 0.75 era muito conservador: jogos diferentes do mesmo criador
    # podem ter nomes de .rpy e pastas diferentes, fazendo o score
    # ficar abaixo do limiar mesmo sendo o mesmo criador.
    DEFAULT_CONFIDENCE_THRESHOLD = 0.60

    # Estruturas genéricas do Ren'Py que NÃO devem gerar match por si
    # sós (demasiado comuns para serem assinatura de criador).
    GENERIC_RENPY_DIRS = {
        "game", "tl", "images", "audio", "fonts", "video",
        "movies", "saves", "screens", "themes", "launcher",
        "renpy", "common",
    }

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
    # Matching principal
    # -------------------------------------------------

    def match(
        self,
        game_info: Dict[str, Any],
        extracted_structure: Dict[str, Any],
        min_confidence: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Tenta encontrar um perfil de criador que corresponda à VN
        informada.

        Retorna dict com:
          - ok: bool
          - error: str | None
          - matched: bool (True se encontrou match acima do limiar)
          - profile: dict | None (perfil correspondente)
          - confidence: float (0.0 a 1.0)
          - match_details: dict (detalhes do cálculo por categoria)
          - all_scores: list[dict] (pontuação de todos os perfis)
        """
        if min_confidence is None:
            min_confidence = self.DEFAULT_CONFIDENCE_THRESHOLD

        profiles = self.library.list_profiles()
        if not profiles:
            return {
                "ok": True,
                "error": None,
                "matched": False,
                "profile": None,
                "confidence": 0.0,
                "match_details": {},
                "all_scores": [],
                "reason": "Biblioteca vazia.",
            }

        # Estrutura da nova VN (normalizada)
        new_fp = self._extract_features(game_info, extracted_structure)

        scores: List[Dict[str, Any]] = []
        best: Optional[Tuple[float, Dict[str, Any], Dict[str, Any]]] = None

        for p in profiles:
            profile = self.library.get_profile(p["profile_id"])
            if not profile:
                continue

            stored_fp = profile.get("creator_fingerprint", {})
            confidence, details = self._score_against(new_fp, stored_fp)

            scores.append(
                {
                    "profile_id": p["profile_id"],
                    "profile_name": p.get("profile_name", ""),
                    "confidence": round(confidence, 4),
                }
            )

            if best is None or confidence > best[0]:
                best = (confidence, profile, details)

        # Ordena scores decrescente
        scores.sort(key=lambda s: s["confidence"], reverse=True)

        if best is None:
            return {
                "ok": True,
                "error": None,
                "matched": False,
                "profile": None,
                "confidence": 0.0,
                "match_details": {},
                "all_scores": scores,
                "reason": "Nenhum perfil disponível para comparação.",
            }

        best_confidence, best_profile, best_details = best

        matched = best_confidence >= min_confidence

        # Conservador: se dois perfis têm confiança muito próxima,
        # não escolhe arbitrariamente (ambiguidade).
        if len(scores) >= 2:
            second = scores[1]["confidence"]
            if matched and abs(best_confidence - second) < 0.05:
                matched = False
                self.logger.info(
                    f"Match ambíguo: {best_profile['profile_name']} "
                    f"({best_confidence:.2f}) vs "
                    f"{scores[1]['profile_name']} ({second:.2f}) "
                    f"diferença < 0.05 — não selecionado."
                )

        return {
            "ok": True,
            "error": None,
            "matched": matched,
            "profile": best_profile if matched else None,
            "confidence": round(best_confidence, 4),
            "match_details": best_details if matched else {},
            "all_scores": scores,
            "reason": (
                f"Melhor match: {best_profile['profile_name']} "
                f"({best_confidence:.2f})"
                + (" — acima do limiar." if matched
                   else f" — abaixo do limiar ({min_confidence}).")
            ),
        }

    # -------------------------------------------------
    # Cálculo de confiança
    # -------------------------------------------------

    def _score_against(
        self,
        new_fp: Dict[str, Any],
        stored_fp: Dict[str, Any],
    ) -> Tuple[float, Dict[str, Any]]:
        """
        Calcula a pontuação de confiança entre o fingerprint da nova VN
        e o fingerprint armazenado de um perfil.

        Retorna (confidence, details).
        """
        details: Dict[str, Any] = {}
        total = 0.0

        # 1. Padrões de diretório
        dir_score, dir_detail = self._compare_string_lists(
            new_fp.get("directory_patterns", []),
            stored_fp.get("directory_patterns", []),
            exclude_generic=True,
        )
        details["directory_patterns"] = dir_detail
        total += dir_score * self.WEIGHTS["directory_patterns"]

        # 2. Padrões de scripts (.rpy)
        script_score, script_detail = self._compare_string_lists(
            new_fp.get("script_patterns", []),
            stored_fp.get("script_patterns", []),
        )
        details["script_patterns"] = script_detail
        total += script_score * self.WEIGHTS["script_patterns"]

        # 3. Convenções de nomenclatura
        name_score, name_detail = self._compare_string_lists(
            new_fp.get("naming_conventions", []),
            stored_fp.get("naming_conventions", []),
        )
        details["naming_conventions"] = name_detail
        total += name_score * self.WEIGHTS["naming_conventions"]

        # 4. Assinaturas de código (peso maior — mais discriminativo)
        sig_score, sig_detail = self._compare_string_lists(
            new_fp.get("code_signatures", []),
            stored_fp.get("code_signatures", []),
        )
        details["code_signatures"] = sig_detail
        total += sig_score * self.WEIGHTS["code_signatures"]

        # 5. Estrutura de tradução
        trans_score, trans_detail = self._compare_translation_structure(
            new_fp.get("translation_structure", {}),
            stored_fp.get("translation_structure", {}),
        )
        details["translation_structure"] = trans_detail
        total += trans_score * self.WEIGHTS["translation_structure"]

        # Garante que fique entre 0.0 e 1.0
        confidence = max(0.0, min(1.0, total))
        return confidence, details

    @staticmethod
    def _compare_string_lists(
        new_items: List[str],
        stored_items: List[str],
        exclude_generic: bool = False,
    ) -> Tuple[float, Dict[str, Any]]:
        """
        Compara duas listas de strings e retorna pontuação de 0.0 a 1.0
        baseada na sobreposição (coeficiente de Dice ajustado).

        Se exclude_generic=True, itens genéricos do Ren'Py são ignorados.
        """
        detail: Dict[str, Any] = {
            "new_count": len(new_items),
            "stored_count": len(stored_items),
            "matches": [],
            "score": 0.0,
        }

        if not new_items or not stored_items:
            return 0.0, detail

        new_set = set(new_items)
        stored_set = set(stored_items)

        if exclude_generic:
            new_set = {
                i for i in new_set
                if i.lower() not in CreatorProfileMatcher.GENERIC_RENPY_DIRS
            }
            stored_set = {
                i for i in stored_set
                if i.lower() not in CreatorProfileMatcher.GENERIC_RENPY_DIRS
            }

        if not new_set or not stored_set:
            return 0.0, detail

        intersection = new_set & stored_set
        detail["matches"] = sorted(intersection)

        # Coeficiente de Dice: 2 * |intersection| / (|A| + |B|)
        dice = (2.0 * len(intersection)) / (len(new_set) + len(stored_set))

        # Bônus se houver correspondência exata de múltiplos itens
        score = min(1.0, dice)
        detail["score"] = round(score, 4)
        return score, detail

    @staticmethod
    def _compare_translation_structure(
        new_trans: Dict[str, Any],
        stored_trans: Dict[str, Any],
    ) -> Tuple[float, Dict[str, Any]]:
        """Compara a estrutura de tradução entre duas VNs."""
        detail: Dict[str, Any] = {"score": 0.0, "matches": []}

        score = 0.0
        factors = 0

        # Código de idioma de tradução
        new_lang = new_trans.get("language_directory") or ""
        stored_lang = stored_trans.get("language_directory") or ""
        if new_lang and stored_lang:
            factors += 1
            if new_lang.lower() == stored_lang.lower():
                score += 1.0
                detail["matches"].append("idioma_tl")

        # Organização de scripts
        new_org = new_trans.get("script_organization") or ""
        stored_org = stored_trans.get("script_organization") or ""
        if new_org and stored_org:
            factors += 1
            if new_org == stored_org:
                score += 1.0
                detail["matches"].append("organizacao_scripts")

        # Regras de colocação de arquivos
        new_rules = set(new_trans.get("file_placement_rules") or [])
        stored_rules = set(stored_trans.get("file_placement_rules") or [])
        if new_rules and stored_rules:
            factors += 1
            inter = new_rules & stored_rules
            if inter:
                score += len(inter) / max(len(new_rules), len(stored_rules))
                detail["matches"].append("regras_colocacao")

        final = score / factors if factors else 0.0
        detail["score"] = round(final, 4)
        return final, detail

    # -------------------------------------------------
    # Extração de features da nova VN
    # -------------------------------------------------

    def _extract_features(
        self,
        game_info: Dict[str, Any],
        extracted_structure: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Extrai features normalizadas da nova VN para comparação.
        Mesma lógica de fingerprint usada pelo generator.
        """
        game_folder = game_info.get("game_folder", "")
        scripts = game_info.get("scripts", [])
        tl_languages = game_info.get("tl_languages", [])
        source_language = game_info.get("source_language")

        directory_patterns: List[str] = []
        script_patterns: List[str] = []
        naming_conventions: List[str] = []
        code_signatures: List[str] = []

        game_path = Path(game_folder) if game_folder else None

        if game_path and game_path.exists():
            subdirs = sorted(
                p.name for p in game_path.iterdir()
                if p.is_dir() and not p.name.startswith(".")
            )
            directory_patterns = subdirs

        rpy_names = [Path(s).name for s in scripts]
        if rpy_names:
            prefixes = self._detect_common_prefixes(rpy_names)
            if prefixes:
                naming_conventions.extend(
                    [f"prefixo:{p}" for p in prefixes[:5]]
                )
            suffixes = self._detect_common_suffixes(rpy_names)
            if suffixes:
                naming_conventions.extend(
                    [f"sufixo:{s}" for s in suffixes[:5]]
                )
            script_patterns = rpy_names[:20]

        # Assinaturas de código
        signatures = self._extract_code_signatures(scripts)
        code_signatures = signatures

        translation_structure = {
            "language_directory": tl_languages[0] if tl_languages else "",
            "script_organization": "flat",
            "file_placement_rules": [],
        }

        if game_path:
            tl_base = game_path / "tl"
            if tl_base.exists():
                subdirs = [p.name for p in tl_base.iterdir() if p.is_dir()]
                if subdirs:
                    translation_structure["script_organization"] = (
                        "by_language"
                    )
                    translation_structure["language_directory"] = (
                        subdirs[0]
                    )

        return {
            "directory_patterns": directory_patterns,
            "script_patterns": script_patterns,
            "naming_conventions": naming_conventions,
            "code_signatures": code_signatures,
            "translation_structure": translation_structure,
            "source_language": source_language or "",
            "tl_languages": tl_languages,
        }

    @staticmethod
    def _detect_common_prefixes(names: List[str]) -> List[str]:
        prefixes = {}
        for name in names:
            stem = Path(name).stem
            for sep in ("_", "-"):
                if sep in stem:
                    prefix = stem.split(sep, 1)[0]
                    if len(prefix) >= 2:
                        prefixes[prefix] = prefixes.get(prefix, 0) + 1
                    break
        return sorted(
            [p for p, c in prefixes.items() if c >= 2],
            key=lambda p: prefixes[p],
            reverse=True,
        )[:8]

    @staticmethod
    def _detect_common_suffixes(names: List[str]) -> List[str]:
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
        import re

        signatures: Dict[str, int] = {}
        label_re = re.compile(r"^\s*label\s+(\w+)", re.MULTILINE)
        define_re = re.compile(r"^\s*define\s+(\w+)", re.MULTILINE)
        character_re = re.compile(
            r"^\s*(\w+)\s*=\s*Character\(", re.MULTILINE
        )
        screen_re = re.compile(r"^\s*screen\s+(\w+)", re.MULTILINE)

        for script_path in scripts[:30]:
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

        common = [k for k, v in signatures.items() if v >= 2]
        return sorted(common, key=lambda k: signatures[k], reverse=True)[:12]


__all__ = ["CreatorProfileMatcher"]