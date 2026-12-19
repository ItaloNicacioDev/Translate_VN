"""
core/creator_profile_library.py

Biblioteca local de perfis de criadores Ren'Py.

Responsabilidades:
  - Armazenar perfis JSON em pasta persistente (data/creator_profiles/).
  - Manter índice (index.json) com metadados de cada perfil.
  - Validar JSONs e proteger contra corrupção.
  - Gravação atômica (arquivo temporário + rename) para evitar perda
    de perfis durante interrupções.
  - Listar, consultar, renomear, atualizar e excluir perfis.
  - Nunca armazenar caminhos absolutos da instalação original nem
    conteúdo integral de scripts.
  - Não depender de conexão com a internet.
  - Não armazenar em pastas temporárias de extração.

Todos os caminhos são relativos ao diretório de dados configurável
do Translate_VN, respeitando a pasta de cache de tradução quando
definida pelo usuário (qualquer disco, ex: D:\), para não poluir C:\.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.config_manager import ConfigManager
from core.logger import Logger


class CreatorProfileLibrary:
    """
    Gerencia a biblioteca local de perfis de criadores Ren'Py.

    Estrutura de pastas:
        data/creator_profiles/
            ├── index.json
            ├── profiles/
            │   ├── <profile_id>.json
            │   └── ...
            └── backups/
                └── ...
    """

    PROFILE_VERSION = 1

    def __init__(
        self,
        base_data_dir: Optional[str] = None,
        cache_folder: Optional[str] = None,
    ):
        self.logger = Logger()

        # Determina o diretório de dados base.
        # Se o usuário definiu uma pasta de cache de tradução, usamos ela
        # como base para não poluir o disco C:\. Criamos uma subpasta
        # dedicada para perfis dentro dela.
        if cache_folder:
            base = Path(cache_folder)
        elif base_data_dir:
            base = Path(base_data_dir)
        else:
            base = Path("data")

        self.profiles_dir = base / "creator_profiles"
        self.profiles_folder = self.profiles_dir / "profiles"
        self.backups_folder = self.profiles_dir / "backups"
        self.index_file = self.profiles_dir / "index.json"

        # Cria a estrutura de pastas (não toca em pastas temporárias
        # de extração).
        self.profiles_folder.mkdir(parents=True, exist_ok=True)
        self.backups_folder.mkdir(parents=True, exist_ok=True)

        self._index: Optional[Dict[str, Any]] = None
        self._load_index()

    # -------------------------------------------------
    # Índice
    # -------------------------------------------------

    def _load_index(self) -> None:
        """Carrega o índice da biblioteca do disco."""
        try:
            if self.index_file.exists():
                data = json.loads(self.index_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._index = data
                else:
                    self._index = {"profiles": {}, "version": self.PROFILE_VERSION}
            else:
                self._index = {"profiles": {}, "version": self.PROFILE_VERSION}
                self._save_index()
        except Exception as exc:
            self.logger.warning(f"Falha ao carregar índice de perfis: {exc}")
            # Índice vazio como fallback seguro
            self._index = {"profiles": {}, "version": self.PROFILE_VERSION}

    def _save_index(self) -> None:
        """Salva o índice de forma atômica (arquivo temporário + rename)."""
        self._atomic_write_json(self.index_file, self._index or {})

    @staticmethod
    def _atomic_write_json(path: Path, data: Any) -> None:
        """Grava JSON de forma atômica para evitar corrupção em caso de
        interrupção (energia, travamento, etc.)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=".tmp_", suffix=".json"
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(tmp_name, str(path))
        except Exception:
            # Limpa temporário em caso de falha
            try:
                os.unlink(tmp_name)
            except Exception:
                pass
            raise

    # -------------------------------------------------
    # Validação de perfil
    # -------------------------------------------------

    @staticmethod
    def validate_profile(data: Any) -> Dict[str, Any]:
        """
        Valida a estrutura de um perfil JSON.

        Retorna dict com:
          - ok: bool
          - error: str | None
          - normalized: dict | None (perfil normalizado, se válido)
        """
        if not isinstance(data, dict):
            return {"ok": False, "error": "Perfil não é um objeto JSON válido."}

        errors: List[str] = []

        # Campos obrigatórios
        required = [
            "profile_version",
            "profile_id",
            "profile_name",
            "engine",
            "creator_fingerprint",
            "translation_structure",
            "installation_rules",
            "recognition",
            "metadata",
        ]
        for field in required:
            if field not in data:
                errors.append(f"Campo obrigatório ausente: {field}")

        if errors:
            return {"ok": False, "error": "; ".join(errors)}

        # Valida tipos básicos
        if not isinstance(data.get("profile_id"), str) or not data["profile_id"]:
            errors.append("profile_id deve ser uma string não vazia.")
        if not isinstance(data.get("profile_name"), str) or not data["profile_name"]:
            errors.append("profile_name deve ser uma string não vazia.")
        if not isinstance(data.get("engine"), str):
            errors.append("engine deve ser uma string.")
        if not isinstance(data.get("creator_fingerprint"), dict):
            errors.append("creator_fingerprint deve ser um objeto.")
        if not isinstance(data.get("translation_structure"), dict):
            errors.append("translation_structure deve ser um objeto.")
        if not isinstance(data.get("installation_rules"), dict):
            errors.append("installation_rules deve ser um objeto.")
        if not isinstance(data.get("recognition"), dict):
            errors.append("recognition deve ser um objeto.")
        if not isinstance(data.get("metadata"), dict):
            errors.append("metadata deve ser um objeto.")

        # Valida limiar de confiança
        rec = data.get("recognition", {})
        threshold = rec.get("confidence_threshold")
        if threshold is not None:
            try:
                thr = float(threshold)
                if not (0.0 <= thr <= 1.0):
                    errors.append("confidence_threshold deve estar entre 0.0 e 1.0.")
            except (TypeError, ValueError):
                errors.append("confidence_threshold deve ser um número.")

        if errors:
            return {"ok": False, "error": "; ".join(errors)}

        # Normaliza metadados
        meta = data.get("metadata", {})
        normalized = dict(data)
        normalized["metadata"] = {
            "created_at": meta.get("created_at", ""),
            "last_used": meta.get("last_used", ""),
            "source_game": meta.get("source_game", ""),
            "games_recognized": int(meta.get("games_recognized", 0)),
        }

        return {"ok": True, "error": None, "normalized": normalized}

    # -------------------------------------------------
    # Operações da biblioteca
    # -------------------------------------------------

    def list_profiles(self) -> List[Dict[str, Any]]:
        """Lista todos os perfis cadastrados (apenas metadados do índice)."""
        index = self._index or {}
        profiles = index.get("profiles", {})
        result = []
        for pid, meta in profiles.items():
            result.append(
                {
                    "profile_id": pid,
                    "profile_name": meta.get("profile_name", ""),
                    "engine": meta.get("engine", ""),
                    "source_game": meta.get("source_game", ""),
                    "created_at": meta.get("created_at", ""),
                    "last_used": meta.get("last_used", ""),
                    "games_recognized": meta.get("games_recognized", 0),
                    "confidence_threshold": meta.get(
                        "confidence_threshold", 0.85
                    ),
                }
            )
        # Ordena por data de criação (mais recente primeiro)
        result.sort(key=lambda p: p.get("created_at", ""), reverse=True)
        return result

    def get_profile(self, profile_id: str) -> Optional[Dict[str, Any]]:
        """Retorna o conteúdo completo de um perfil pelo ID."""
        profile_file = self.profiles_folder / f"{profile_id}.json"
        if not profile_file.exists():
            return None
        try:
            data = json.loads(profile_file.read_text(encoding="utf-8"))
            return data
        except Exception as exc:
            self.logger.error(f"Falha ao ler perfil {profile_id}: {exc}")
            return None

    def save_profile(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Salva (cria ou atualiza) um perfil na biblioteca.

        Retorna dict com:
          - ok: bool
          - error: str | None
          - profile_id: str
        """
        validation = self.validate_profile(data)
        if not validation["ok"]:
            return {"ok": False, "error": validation["error"]}

        profile = validation["normalized"]
        profile_id = profile["profile_id"]

        # Backup se já existir
        profile_file = self.profiles_folder / f"{profile_id}.json"
        if profile_file.exists():
            self._backup_profile(profile_id)

        # Gravação atômica
        try:
            self._atomic_write_json(profile_file, profile)
        except Exception as exc:
            return {"ok": False, "error": f"Falha ao gravar perfil: {exc}"}

        # Atualiza índice
        index = self._index or {}
        profiles_index = index.setdefault("profiles", {})
        profiles_index[profile_id] = {
            "profile_id": profile_id,
            "profile_name": profile.get("profile_name", ""),
            "engine": profile.get("engine", ""),
            "source_game": profile.get("metadata", {}).get("source_game", ""),
            "created_at": profile.get("metadata", {}).get("created_at", ""),
            "last_used": profile.get("metadata", {}).get("last_used", ""),
            "games_recognized": profile.get("metadata", {}).get(
                "games_recognized", 0
            ),
            "confidence_threshold": profile.get("recognition", {}).get(
                "confidence_threshold", 0.85
            ),
        }
        index["version"] = self.PROFILE_VERSION
        self._index = index
        try:
            self._save_index()
        except Exception as exc:
            # Se falhar ao salvar o índice, remove o perfil gravado
            # para manter consistência.
            try:
                profile_file.unlink()
            except Exception:
                pass
            return {
                "ok": False,
                "error": f"Perfil gravado mas falha ao atualizar índice: {exc}",
            }

        self.logger.info(
            f"Perfil salvo: {profile_id} ({profile.get('profile_name')})"
        )
        return {"ok": True, "error": None, "profile_id": profile_id}

    def delete_profile(self, profile_id: str) -> Dict[str, Any]:
        """Exclui um perfil da biblioteca."""
        profile_file = self.profiles_folder / f"{profile_id}.json"
        if not profile_file.exists():
            return {"ok": False, "error": "Perfil não encontrado."}

        try:
            profile_file.unlink()
        except Exception as exc:
            return {"ok": False, "error": f"Falha ao excluir perfil: {exc}"}

        # Remove do índice
        index = self._index or {}
        profiles_index = index.get("profiles", {})
        if profile_id in profiles_index:
            del profiles_index[profile_id]
            self._index = index
            try:
                self._save_index()
            except Exception as exc:
                self.logger.error(
                    f"Perfil excluído mas falha ao atualizar índice: {exc}"
                )

        self.logger.warning(f"Perfil excluído: {profile_id}")
        return {"ok": True, "error": None}

    def rename_profile(
        self, profile_id: str, new_name: str
    ) -> Dict[str, Any]:
        """Renomeia um perfil existente."""
        profile = self.get_profile(profile_id)
        if not profile:
            return {"ok": False, "error": "Perfil não encontrado."}

        if not new_name or not new_name.strip():
            return {"ok": False, "error": "Novo nome não pode ser vazio."}

        profile["profile_name"] = new_name.strip()
        result = self.save_profile(profile)
        if result["ok"]:
            self.logger.info(
                f"Perfil renomeado: {profile_id} -> '{new_name}'"
            )
        return result

    def update_profile_usage(self, profile_id: str) -> Dict[str, Any]:
        """
        Atualiza metadados de uso (last_used, games_recognized) de um perfil.
        Chamado quando um perfil é reconhecido e aplicado com sucesso.
        """
        profile = self.get_profile(profile_id)
        if not profile:
            return {"ok": False, "error": "Perfil não encontrado."}

        meta = profile.setdefault("metadata", {})
        meta["last_used"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        meta["games_recognized"] = int(meta.get("games_recognized", 0)) + 1

        # Atualiza também o índice
        index = self._index or {}
        profiles_index = index.get("profiles", {})
        if profile_id in profiles_index:
            profiles_index[profile_id]["last_used"] = meta["last_used"]
            profiles_index[profile_id][
                "games_recognized"
            ] = meta["games_recognized"]
            self._index = index
            try:
                self._save_index()
            except Exception as exc:
                self.logger.error(
                    f"Falha ao atualizar uso no índice: {exc}"
                )

        return self.save_profile(profile)

    def _backup_profile(self, profile_id: str) -> Optional[str]:
        """Cria um backup de um perfil antes de sobrescrever."""
        src = self.profiles_folder / f"{profile_id}.json"
        if not src.exists():
            return None
        ts = int(time.time())
        backup_name = f"{profile_id}_{ts}.json"
        dst = self.backups_folder / backup_name
        try:
            shutil.copy2(str(src), str(dst))
            return str(dst)
        except Exception as exc:
            self.logger.warning(
                f"Falha ao criar backup do perfil {profile_id}: {exc}"
            )
            return None

    def list_backups(self, profile_id: Optional[str] = None) -> List[str]:
        """Lista arquivos de backup disponíveis."""
        if not self.backups_folder.exists():
            return []
        if profile_id:
            pattern = f"{profile_id}_*.json"
        else:
            pattern = "*.json"
        return sorted(
            [str(p) for p in self.backups_folder.glob(pattern)],
            key=lambda p: os.path.getmtime(p),
            reverse=True,
        )

    def restore_backup(self, backup_path: str) -> Dict[str, Any]:
        """Restaura um perfil a partir de um backup."""
        backup = Path(backup_path)
        if not backup.exists():
            return {"ok": False, "error": "Backup não encontrado."}

        try:
            data = json.loads(backup.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": f"Backup corrompido: {exc}"}

        # O backup pode conter o perfil completo ou apenas o índice.
        # Se tiver profile_id, trata como perfil.
        if "profile_id" in data:
            return self.save_profile(data)
        return {"ok": False, "error": "Formato de backup não reconhecido."}

    def get_stats(self) -> Dict[str, Any]:
        """Retorna estatísticas da biblioteca."""
        index = self._index or {}
        profiles = index.get("profiles", {})
        total = len(profiles)
        total_recognized = sum(
            int(p.get("games_recognized", 0)) for p in profiles.values()
        )
        engines = {}
        for p in profiles.values():
            eng = p.get("engine", "desconhecido")
            engines[eng] = engines.get(eng, 0) + 1
        return {
            "total_profiles": total,
            "total_games_recognized": total_recognized,
            "engines": engines,
        }


__all__ = ["CreatorProfileLibrary"]