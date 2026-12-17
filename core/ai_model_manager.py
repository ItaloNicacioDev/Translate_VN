"""
core/ai_model_manager.py

Gerenciamento de modelos de tradução locais (offline) para o TranslateVN.

Responsabilidades:
  - Listar modelos disponíveis para download (catálogo estático + busca dinâmica no Hugging Face).
  - Listar modelos já instalados localmente.
  - Baixar um modelo (sob demanda, apenas quando o usuário solicitar).
  - Atualizar / remover modelos instalados.
  - Reportar progresso de download via callback.
  - Validar integridade e compatibilidade de modelos.
  - Classificar modelos em 4 categorias de compatibilidade.

NÃO faz download automático. O usuário deve escolher quando baixar.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import subprocess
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
        compatibility: str = "untested",  # tested | untested | incompatible | no_adapter
        compatibility_reason: str = "",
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
        self.compatibility = compatibility
        self.compatibility_reason = compatibility_reason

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
            "compatibility": self.compatibility,
            "compatibility_reason": self.compatibility_reason,
        }


class AIModelManager:
    """
    Gerencia modelos locais de tradução (CTranslate2).

    O catálogo de modelos disponíveis é estático (não consulta a rede
    sem que o usuário peça). Downloads só ocorrem quando explicitamente
    solicitados via download_model().

    Categorias de compatibilidade:
      - "tested": modelo foi baixado, convertido e validado neste ambiente.
      - "untested": atende aos critérios técnicos mas não foi testado.
      - "incompatible": falha em algum critério técnico.
      - "no_adapter": família de modelo sem adaptador de conversão implementado.
    """

    # Critérios técnicos de compatibilidade para execução local em CTranslate2.
    # Arquiteturas conhecidas como conversíveis pelo ct2-transformers-converter.
    CT2_COMPATIBLE_ARCHITECTURES = {
        "M2M100",
        "NLLB",
        "T5",
        "MT5",
        "MBART",
        "BART",
    }

    # Famílias sem adaptador de conversão implementado no TranslateVN.
    NO_ADAPTER_FAMILIES = {
        "Llama",
        "Mistral",
        "Gemma",
        "Qwen",
    }

    # Catálogo de modelos suportados. Somente modelos com licença
    # permissiva (MIT/Apache-2.0/BSD) e compatíveis com CTranslate2.
    CATALOG: Dict[str, ModelEntry] = {
        "m2m100_418m_int8": ModelEntry(
            model_id="m2m100_418m_int8",
            name="M2M100 418M (INT8)",
            repo_id="facebook/m2m100_418M",
            languages=[
                "en", "pt", "es", "fr", "de", "it", "ja", "ko", "zh",
                "ar", "hi", "ru", "tr", "pl", "uk", "vi", "th", "id",
                # ... 101 idiomas ao todo (ver M2M100 language list)
            ],
            size_mb=2000,           # ~2 GB para pytorch_model.bin (download seletivo)
            ram_mb_estimate=900,    # estimativa: pesos INT8 + tokenizer + runtime
            license="MIT",
            filename="m2m100_418m_ct2_int8",
            ct2_converted=True,
            compatibility="untested",
            compatibility_reason="Modelo de referência. Não testado neste ambiente.",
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
        self._conversion_processes: Dict[str, subprocess.Popen] = {}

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
        vocab = list(path.glob("*.txt")) + list(path.glob("*.model")) + list(path.glob("*.json"))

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
                    compatibility=entry.compatibility,
                    compatibility_reason=entry.compatibility_reason,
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
    # Busca dinâmica no Hugging Face
    # --------------------------------------------------------------
    def search_hf_models(
        self,
        search: Optional[str] = None,
        author: Optional[str] = None,
        task: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict]:
        """
        Busca modelos no Hugging Face Hub API.
        Retorna lista de dicionários com metadados básicos.
        Não baixa nada. Apenas consulta metadados públicos.
        """
        try:
            from huggingface_hub import HfApi
        except Exception:
            self.logger.error("huggingface_hub não instalado.")
            return []

        try:
            api = HfApi()
            models = api.list_models(
                search=search,
                author=author,
                task=task,
                limit=limit,
            )
            results = []
            for m in models:
                results.append({
                    "model_id": m.modelId if hasattr(m, "modelId") else str(m),
                    "author": getattr(m, "author", ""),
                    "task": getattr(m, "pipeline_tag", ""),
                    "downloads": getattr(m, "downloads", 0),
                    "likes": getattr(m, "likes", 0),
                    "tags": getattr(m, "tags", []),
                })
            return results
        except Exception as exc:
            self.logger.error(f"Falha ao buscar modelos no Hugging Face: {exc}")
            return []

    def classify_compatibility(self, model_info: Dict) -> Dict:
        """
        Classifica um modelo do Hugging Face em uma das 4 categorias:
        - tested: já baixado, convertido e validado neste ambiente.
        - untested: atende aos critérios técnicos mas não testado.
        - incompatible: falha em algum critério técnico.
        - no_adapter: família sem adaptador de conversão implementado.

        Retorna dict com 'compatibility' e 'compatibility_reason'.
        """
        model_id = model_info.get("model_id", "")
        tags = model_info.get("tags", [])
        task = model_info.get("task", "")

        # Verifica se é um modelo já testado no catálogo
        if model_id in self.CATALOG:
            entry = self.CATALOG[model_id]
            return {
                "compatibility": entry.compatibility,
                "compatibility_reason": entry.compatibility_reason,
            }

        # Verifica se a família tem adaptador
        family = self._infer_model_family(model_id, tags)
        if family in self.NO_ADAPTER_FAMILIES:
            return {
                "compatibility": "no_adapter",
                "compatibility_reason": (
                    f"Família '{family}' sem adaptador de conversão CTranslate2 implementado."
                ),
            }

        # Verifica arquitetura compatível
        arch = self._infer_architecture(tags, task, model_id)
        if arch not in self.CT2_COMPATIBLE_ARCHITECTURES:
            return {
                "compatibility": "incompatible",
                "compatibility_reason": (
                    f"Arquitetura '{arch}' não é compatível com CTranslate2 INT8 "
                    f"para execução local em CPU dentro do limite de 2 GB."
                ),
            }

        # Verifica se tem tokenizer/arquivos esperados (baseado nas tags)
        if not self._has_tokenizer_indicators(tags):
            return {
                "compatibility": "incompatible",
                "compatibility_reason": (
                    "Não foram encontrados indícios de tokenizer compatível "
                    "(SentencePiece, BPE, WordPiece ou WordLevel)."
                ),
            }

        # Atende aos critérios técnicos mas não foi testado
        return {
            "compatibility": "untested",
            "compatibility_reason": (
                "Atende aos critérios técnicos de compatibilidade, "
                "mas não foi baixado, convertido e validado neste ambiente."
            ),
        }

    def _infer_model_family(self, model_id: str, tags: List[str]) -> str:
        """Infere a família do modelo a partir do ID e tags."""
        model_id_lower = model_id.lower()
        for family in self.NO_ADAPTER_FAMILIES:
            if family.lower() in model_id_lower:
                return family
        for tag in tags:
            tag_lower = tag.lower()
            for family in self.NO_ADAPTER_FAMILIES:
                if family.lower() in tag_lower:
                    return family
        return "unknown"

    def _infer_architecture(self, tags: List[str], task: str, model_id: str = "") -> str:
        """Infere a arquitetura a partir das tags, tarefa e ID do modelo."""
        tags_joined = " ".join(tags).lower() + " " + task.lower() + " " + model_id.lower()
        for arch in self.CT2_COMPATIBLE_ARCHITECTURES:
            if arch.lower() in tags_joined:
                return arch
        return "unknown"

    def _has_tokenizer_indicators(self, tags: List[str]) -> bool:
        """Verifica se há indícios de tokenizer compatível."""
        tags_joined = " ".join(tags).lower()
        for indicator in ["sentencepiece", "bpe", "wordpiece", "wordlevel", "tokenizer"]:
            if indicator in tags_joined:
                return True
        return False

    # --------------------------------------------------------------
    # Download (sob demanda do usuário)
    # --------------------------------------------------------------
    def download_model(
        self,
        model_id: str,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        target_dir_override: Optional[str] = None,
        allow_patterns: Optional[List[str]] = None,
        revision: Optional[str] = None,
    ) -> Dict:
        """
        Baixa um modelo do Hugging Face para a pasta local.
        Só ocorre quando o usuário solicita explicitamente.
        Retorna dict com ok, error, model_path.

        Se target_dir_override for informado, baixa para esse caminho
        em vez do padrão (self.models_dir / filename).

        Se allow_patterns for informado, baixa apenas arquivos que
        correspondem aos padrões (download seletivo).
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
                allow_patterns=allow_patterns,
                revision=revision,
                ignore_patterns=None if allow_patterns else ["*.bin", "*.ot", "*.safetensors"],
            )
        except Exception as exc:
            self.logger.error(f"Falha ao baixar modelo {model_id}: {exc}")
            return {"ok": False, "error": str(exc)}
        finally:
            self._cancel_flags.pop(model_id, None)
            self._download_progress.pop(model_id, None)

        # Após o download, valida integridade
        validation = self.validate_model(str(target_dir))
        if not validation["ok"]:
            return {
                "ok": False,
                "error": f"Download concluído mas validação falhou: {validation['error']}",
            }

        return {
            "ok": True,
            "error": None,
            "model_path": str(target_dir),
            "already_installed": False,
            "validation": validation,
        }

    def cancel_download(self, model_id: str) -> bool:
        """Solicita cancelamento do download de um modelo."""
        ev = self._cancel_flags.get(model_id)
        if ev:
            ev.set()
            return True
        return False

    def cancel_conversion(self, model_id: str) -> bool:
        """Cancela um processo de conversão em andamento."""
        proc = self._conversion_processes.get(model_id)
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            self._conversion_processes.pop(model_id, None)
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
