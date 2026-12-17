"""
core/ai_model_manager.py

Gerenciamento de modelos de tradução locais (offline).

Responsabilidades:
  - Listar modelos disponíveis para download (catálogo estático).
  - Listar modelos já instalados localmente.
  - Baixar um modelo (sob demanda, apenas quando o usuário solicitar).
  - Atualizar / remover modelos instalados.
  - Reportar progresso de download via callback.

NÃO faz download automático. O usuário deve escolher quando baixar.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional

from core.logger import Logger


class ModelEntry:
    """Metadados de um modelo disponível ou instalado."""

    def __init__(
        self,
        model_id: str,
        name: str,
        repo_id: str,               # ex: "facebook/m2m100_418M"
        languages: List[str],       # códigos de idioma suportados
        size_mb: float,             # tamanho aproximado do download
        ram_mb_estimate: float,     # consumo estimado de RAM (INT8)
        license: str,               # "MIT", "Apache-2.0", etc.
        filename: str,              # nome da pasta/modelo local
        ct2_converted: bool = True, # se já está convertido p/ CTranslate2
        installed: bool = False,
        local_path: Optional[Path] = None,
    ):
        self.model_id = model_id
        self.name = name
        self.repo_id = repo_id
        self.languages = languages
        self.size_mb = size_mb
        self.ram_mb_estimate = ram_mb_estimate
        self.license = license
        self.filename = filename
        self.ct2_converted = ct2_converted
        self.installed = installed
        self.local_path = local_path

    def to_dict(self) -> Dict:
        return {
            "model_id": self.model_id,
            "name": self.name,
            "repo_id": self.repo_id,
            "languages": self.languages,
            "size_mb": self.size_mb,
            "ram_mb_estimate": self.ram_mb_estimate,
            "license": self.license,
            "filename": self.filename,
            "ct2_converted": self.ct2_converted,
            "installed": self.installed,
            "local_path": str(self.local_path) if self.local_path else None,
        }


class AIModelManager:
    """
    Gerencia modelos locais de tradução (CTranslate2).

    O catálogo de modelos disponíveis é estático (não consulta a rede
    sem que o usuário peça). Downloads só ocorrem quando explicitamente
    solicitados via download_model().
    """

    # Catálogo de modelos suportados. Somente modelos com licença
    # permissiva (MIT/Apache-2.0) e compatíveis com CTranslate2.
    CATALOG: Dict[str, ModelEntry] = {
        "m2m100_418m_int8": ModelEntry(
            model_id="m2m100_418m_int8",
            name="M2M100 418M (INT8)",
            repo_id="facebook/m2m100_418M",
            languages=[
                "en", "pt", "es", "fr", "de", "it", "ja", "ko", "zh",
                "ar", "hi", "ru", "tr", "pl", "uk", "vi", "th", "id",
                # ... 100 idiomas ao todo (ver M2M100 language list)
            ],
            size_mb=1600,           # ~1.6 GB float32, INT8 reduz para ~800 MB
            ram_mb_estimate=900,    # estimativa: pesos INT8 + tokenizer + runtime
            license="MIT",
            filename="m2m100_418m_ct2_int8",
            ct2_converted=True,
        ),
    }

    # Mapeamento de códigos de idioma gerais para códigos do M2M100.
    # M2M100 usa códigos ISO 639-1 (ex: "en", "pt", "ja", "zh").
    # O M2M100 NÃO suporta "auto" como idioma de origem -- ele exige
    # especificação. Para detecção automática, usa-se um passo separado.
    M2M100_CODE_MAP = {
        "auto": None,          # não existe no M2M100; tratado à parte
        "en": "en",
        "pt": "pt",
        "pt_BR": "pt",
        "es": "es",
        "fr": "fr",
        "de": "de",
        "it": "it",
        "ja": "ja",
        "ko": "ko",
        "zh": "zh",
        "zh_CN": "zh",
        "zh_TW": "zh",
        "ar": "ar",
        "hi": "hi",
        "ru": "ru",
        "tr": "tr",
        "pl": "pl",
        "uk": "uk",
        "vi": "vi",
        "th": "th",
        "id": "id",
    }

    def __init__(self, models_dir: str = "models"):
        self.logger = Logger()
        self.models_dir = Path(models_dir)
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self._download_lock = threading.Lock()
        self._cancel_flags: Dict[str, threading.Event] = {}
        self._download_progress: Dict[str, Dict] = {}

    # --------------------------------------------------------------
    # Unidades de disco disponíveis (Windows)
    # --------------------------------------------------------------
    def get_available_drives(self) -> List[Dict[str, str]]:
        """Lista unidades de disco disponíveis no Windows."""
        drives = []
        if os.name == "nt":
            try:
                bitmask = ctypes.windll.kernel32.GetLogicalDrives()
                for letter in range(26):
                    if bitmask & (1 << letter):
                        drive = f"{chr(65 + letter)}:\\"
                        # Tenta obter o tipo da unidade
                        drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive)
                        # 3 = disco fixo, 2 = removível, 4 = rede, 5 = CD-ROM
                        type_name = {
                            2: "Removível",
                            3: "Fixo",
                            4: "Rede",
                            5: "CD-ROM",
                        }.get(drive_type, "Desconhecido")
                        drives.append({
                            "letter": chr(65 + letter),
                            "path": drive,
                            "type": type_name,
                        })
            except Exception as exc:
                self.logger.error(f"Falha ao listar unidades de disco: {exc}")
        return drives

    # --------------------------------------------------------------
    # Validação de integridade do modelo
    # --------------------------------------------------------------
    def validate_model(self, model_path: str) -> Dict:
        """Valida se o caminho aponta para um modelo CTranslate2 válido."""
        path = Path(model_path)
        if not path.exists():
            return {"ok": False, "error": "Caminho não existe."}
        if not path.is_dir():
            return {"ok": False, "error": "Caminho não é um diretório."}

        # Verifica arquivos essenciais do CTranslate2
        model_bin = path / "model.bin"
        config_json = path / "config.json"
        vocab = list(path.glob("*.txt")) + list(path.glob("*.model"))

        missing = []
        if not model_bin.exists():
            missing.append("model.bin")
        if not config_json.exists():
            missing.append("config.json")
        if not vocab:
            missing.append("arquivo de vocabulário/tokenizer")

        if missing:
            return {
                "ok": False,
                "error": f"Arquivos ausentes: {', '.join(missing)}",
            }

        # Tenta ler o config.json para confirmar compatibilidade
        try:
            import json as _json
            with open(config_json, "r", encoding="utf-8") as f:
                cfg = _json.load(f)
            return {
                "ok": True,
                "error": None,
                "config": cfg,
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": f"config.json inválido: {exc}",
            }

    # --------------------------------------------------------------
    # Modelo instalado em caminho customizado
    # --------------------------------------------------------------
    def is_installed_custom(self, model_path: str) -> bool:
        """Verifica se um modelo válido existe no caminho informado."""
        result = self.validate_model(model_path)
        return result["ok"]

    def model_path_custom(self, model_path: str) -> Optional[Path]:
        """Retorna Path se o modelo for válido no caminho informado."""
        path = Path(model_path)
        if self.validate_model(str(path))["ok"]:
            return path
        return None

    # --------------------------------------------------------------
    # Catálogo / listagem
    # --------------------------------------------------------------
    def list_available(self) -> List[ModelEntry]:
        """Retorna todos os modelos do catálogo (disponíveis para download)."""
        return list(self.CATALOG.values())

    def list_installed(self) -> List[ModelEntry]:
        """Retorna modelos já instalados localmente."""
        installed = []
        for entry in self.CATALOG.values():
            model_path = self.models_dir / entry.filename
            if model_path.exists() and (model_path / "model.bin").exists():
                entry_copy = ModelEntry(
                    model_id=entry.model_id,
                    name=entry.name,
                    repo_id=entry.repo_id,
                    languages=entry.languages,
                    size_mb=entry.size_mb,
                    ram_mb_estimate=entry.ram_mb_estimate,
                    license=entry.license,
                    filename=entry.filename,
                    ct2_converted=entry.ct2_converted,
                    installed=True,
                    local_path=model_path,
                )
                installed.append(entry_copy)
        return installed

    def is_installed(self, model_id: str) -> bool:
        entry = self.CATALOG.get(model_id)
        if entry is None:
            return False
        return (self.models_dir / entry.filename / "model.bin").exists()

    def model_path(self, model_id: str) -> Optional[Path]:
        entry = self.CATALOG.get(model_id)
        if entry is None:
            return None
        path = self.models_dir / entry.filename
        return path if path.exists() else None

    # --------------------------------------------------------------
    # Download (sob demanda do usuário)
    # --------------------------------------------------------------
    def download_model(
        self,
        model_id: str,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        target_dir_override: Optional[str] = None,
    ) -> Dict:
        """
        Baixa um modelo do Hugging Face para a pasta local.
        Só ocorre quando o usuário solicita explicitamente.
        Retorna dict com ok, error, model_path.

        Se target_dir_override for informado, baixa para esse caminho
        em vez do padrão (self.models_dir / filename).
        """
        entry = self.CATALOG.get(model_id)
        if entry is None:
            return {"ok": False, "error": f"Modelo não encontrado no catálogo: {model_id}"}

        # Determina diretório de destino
        if target_dir_override:
            target_dir = Path(target_dir_override)
        else:
            target_dir = self.models_dir / entry.filename
        target_dir.mkdir(parents=True, exist_ok=True)

        # Se já existe e é válido, não baixa novamente
        if target_dir_override:
            if self.is_installed_custom(str(target_dir)):
                return {
                    "ok": True,
                    "error": None,
                    "model_path": str(target_dir),
                    "already_installed": True,
                }
        else:
            if self.is_installed(model_id):
                return {
                    "ok": True,
                    "error": None,
                    "model_path": str(self.model_path(model_id)),
                    "already_installed": True,
                }

        try:
            from huggingface_hub import snapshot_download
        except Exception:
            return {
                "ok": False,
                "error": "huggingface_hub não instalado. Instale a dependência para baixar modelos.",
            }

        # Marca cancelamento para este modelo
        ev = cancel_event or threading.Event()
        self._cancel_flags[model_id] = ev

        # Guarda callback de progresso
        if progress_callback:
            self._download_progress[model_id] = {
                "callback": progress_callback,
                "downloaded": 0,
                "total": 0,
            }

        def _hf_progress(xfr_bytes: int, total_bytes: int):
            """Callback do huggingface_hub para progresso."""
            if model_id in self._download_progress:
                prog = self._download_progress[model_id]
                prog["downloaded"] = xfr_bytes
                prog["total"] = total_bytes
                cb = prog["callback"]
                if cb:
                    try:
                        cb(xfr_bytes, total_bytes)
                    except Exception:
                        pass

        try:
            snapshot_download(
                repo_id=entry.repo_id,
                local_dir=str(target_dir),
                local_dir_use_symlinks=False,
                ignore_patterns=["*.bin", "*.ot", "*.safetensors"],
            )
            return {
                "ok": True,
                "error": None,
                "model_path": str(target_dir),
                "already_installed": False,
            }
        except Exception as exc:
            self.logger.error(f"Falha ao baixar modelo {model_id}: {exc}")
            return {"ok": False, "error": str(exc)}
        finally:
            self._cancel_flags.pop(model_id, None)
            self._download_progress.pop(model_id, None)

    def cancel_download(self, model_id: str) -> bool:
        ev = self._cancel_flags.get(model_id)
        if ev:
            ev.set()
            return True
        return False

    def remove_model(self, model_id: str) -> Dict:
        """Remove um modelo instalado do disco."""
        entry = self.CATALOG.get(model_id)
        if entry is None:
            return {"ok": False, "error": f"Modelo não encontrado no catálogo: {model_id}"}
        path = self.models_dir / entry.filename
        if not path.exists():
            return {"ok": False, "error": "Modelo não instalado."}
        try:
            shutil.rmtree(path)
            return {"ok": True, "error": None}
        except Exception as exc:
            self.logger.error(f"Falha ao remover modelo {model_id}: {exc}")
            return {"ok": False, "error": str(exc)}

    # --------------------------------------------------------------
    # Mapeamento de códigos de idioma para M2M100
    # --------------------------------------------------------------
    @classmethod
    def to_m2m100_code(cls, lang: str) -> Optional[str]:
        """Converte um código geral (ex: 'pt_BR') para o código M2M100.
        Retorna None se o idioma não for suportado pelo M2M100."""
        return cls.M2M100_CODE_MAP.get(lang)

    @classmethod
    def supported_languages(cls) -> List[str]:
        """Lista de códigos de idioma suportados pelo M2M100."""
        return [c for c in cls.M2M100_CODE_MAP.values() if c is not None]


__all__ = ["AIModelManager", "ModelEntry"]
