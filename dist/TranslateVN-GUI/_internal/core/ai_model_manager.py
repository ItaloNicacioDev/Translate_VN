"""
core/ai_model_manager.py

Gerenciamento de modelos de tradução locais (offline) para o TranslateVN.

Responsabilidades:
  - Listar modelos disponíveis para download (catálogo estático + busca dinâmica no Hugging Face).
  - Listar modelos já instalados localmente.
  - Baixar um modelo (sob demanda, apenas quando o usuário solicitar).
  - Converter PyTorch → CTranslate2 INT8 via ct2-transformers-converter.
  - Validar integridade (SHA-256 dos arquivos originais + validação estrutural CTranslate2).
  - Cancelamento de download e conversão (subprocesso do Windows).
  - Limpeza segura de arquivos temporários.
  - Instalação transacional com backup e rollback.
  - Registro de revisão (commit hash) dos modelos instalados.

NÃO faz download automático. O usuário deve escolher quando baixar.
NÃO inventa hashes de autenticidade: SHA-256 vem do repositório/manifesto,
nunca calculado localmente como "prova de autenticidade".
NÃO usa %TEMP% global: temporários são criados no mesmo volume do destino final.
"""

from __future__ import annotations

import ctypes
import fnmatch
import hashlib
import json
import os
import shutil
import subprocess
import threading
import tempfile
import re
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional
import requests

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
        ct2_converted: bool = False,  # se já está convertido p/ CTranslate2
        installed: bool = False,
        local_path: Optional[Path] = None,
        compatibility: str = "untested",  # tested | untested | incompatible | no_adapter
        compatibility_reason: str = "",
        commit_hash: Optional[str] = None,  # revisão imutável do repositório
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
        self.commit_hash = commit_hash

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
            "commit_hash": self.commit_hash,
        }


class AIModelManager:
    """
    Gerencia modelos locais de tradução (CTranslate2).

    O catálogo de modelos disponíveis é estático (não consulta a rede
    sem que o usuário peça). Downloads só ocorrem quando explicitamente
    solicitados via download_model() ou install_model_complete().

    Categorias de compatibilidade:
      - "tested": modelo foi baixado, convertido e validado neste ambiente.
      - "untested": atende aos critérios técnicos mas não foi testado.
      - "incompatible": falha em algum critério técnico.
      - "no_adapter": família de modelo sem adaptador de conversão implementado.
    """

    # Critérios técnicos de compatibilidade para execução local em CTranslate2.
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

    # Comando oficial do conversor CTranslate2.
    CT2_CONVERTER_CMD = "ct2-transformers-converter"

    # Padrões mínimos de download seletivo para modelos M2M100 / CT2.
    # Baixa apenas o necessário para conversão: pesos PyTorch + config + tokenizer.
    # Inclui variantes de nomes usadas por diferentes modelos (ex.: M2M100 usa
    # sentencepiece.bpe.model e tokenizer_config.json).
    DEFAULT_ALLOW_PATTERNS = [
        "pytorch_model.bin",
        "config.json",
        "generation_config.json",
        "tokenizer.model",
        "tokenizer.json",
        "tokenizer_config.json",
        "vocab.json",
        "special_tokens_map.json",
        "added_tokens.json",
        "sentencepiece.bpe.model",
        "sentencepiece.model",
        "spiece.model",
        "*.spm",
    ]

    # Arquivos de tokenizer que devem acompanhar o modelo CTranslate2.
    # O conversor gera shared_vocabulary.json, mas nao copia o modelo
    # SentencePiece original -- sem ele o motor local nao consegue
    # tokenizar o texto de entrada corretamente.
    TOKENIZER_FILES = [
        "sentencepiece.bpe.model",
        "tokenizer_config.json",
        "special_tokens_map.json",
        "vocab.json",
        "added_tokens.json",
        "tokenizer.json",
    ]

    # Catálogo de modelos suportados.
    CATALOG: Dict[str, ModelEntry] = {
        "m2m100_418m_int8": ModelEntry(
            model_id="m2m100_418m_int8",
            name="M2M100 418M (INT8)",
            repo_id="facebook/m2m100_418M",
            languages=[
                "en", "pt", "es", "fr", "de", "it", "ja", "ko", "zh",
                "ar", "hi", "ru", "tr", "pl", "uk", "vi", "th", "id",
            ],
            size_mb=2000,
            ram_mb_estimate=900,
            license="MIT",
            filename="m2m100_418m_ct2_int8",
            ct2_converted=False,
            compatibility="untested",
            compatibility_reason="Modelo de referência. Não testado neste ambiente.",
        ),
    }

    # Mapeamento de códigos de idioma gerais para códigos do M2M100.
    M2M100_CODE_MAP = {
        "auto": None,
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
        self._temp_dirs: Dict[str, Path] = {}
        self._temp_conversion_dirs: Dict[str, Path] = {}
        self._backup_dirs: Dict[str, Path] = {}

        # --------------------------------------------------------------
        # Modelos custom do Hugging Face (repo_id arbitrário, não no CATALOG)
        # --------------------------------------------------------------
        self.custom_models_file = self.models_dir / "custom_models.json"
        self._custom_models: Dict[str, dict] = {}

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
                        drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive)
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
    # Helpers de diretório de trabalho (mesmo volume do destino)
    # --------------------------------------------------------------
    def _get_work_dir(self, final_dir: Path, prefix: str) -> Path:
        """
        Cria um diretório temporário no mesmo volume/pai do destino final.

        Isso garante que:
        - Temporários não sejam criados em %TEMP% (geralmente C:).
        - A promoção final (os.replace) opere no mesmo volume, sem
          depender de shutil.move entre volumes.
        """
        parent = final_dir.parent
        parent.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=str(parent)))
        return work_dir

    def _atomic_replace(self, src: Path, dst: Path) -> None:
        """
        Promove src para dst de forma atômica no mesmo volume.

        Usa os.replace() (mesmo volume, atômico). Não faz fallback silencioso
        para shutil.move() porque isso mascararia erros de promoção e
        comprometreria a garantia transacional.
        """
        os.replace(str(src), str(dst))

    # --------------------------------------------------------------
    # Validação de integridade do modelo
    # --------------------------------------------------------------
    def validate_model(self, model_path: str) -> Dict:
        """
        Valida se o caminho aponta para um modelo CTranslate2 válido.

        Esta é a validação ESTRUTURAL do modelo convertido (após conversão).
        Não verifica autenticidade criptográfica dos arquivos originais.
        """
        path = Path(model_path)
        if not path.exists():
            return {"ok": False, "error": "Caminho não existe."}
        if not path.is_dir():
            return {"ok": False, "error": "Caminho não é um diretório."}

        model_bin = path / "model.bin"
        config_json = path / "config.json"
        vocab = (
            list(path.glob("*.txt"))
            + list(path.glob("*.model"))
            + list(path.glob("*.json"))
        )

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

        try:
            with open(config_json, "r", encoding="utf-8") as f:
                cfg = json.load(f)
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

    def validate_source_integrity(
        self,
        model_path: str,
        expected_hashes: Optional[Dict[str, str]] = None,
    ) -> Dict:
        """
        Valida integridade dos ARQUIVOS ORIGINAIS (pré-conversão) com SHA-256.

        Compara hashes reais dos arquivos baixados com hashes esperados
        obtidos de fonte confiável (Git LFS metadata da Hugging Face API).

        NÃO calcula hashes localmente como prova de autenticidade.
        Se expected_hashes não for fornecido, retorna source_integrity_verified=False
        e informa que a autenticidade não foi verificada.

        Retorna dict com:
          - ok: True se todos os arquivos existem e hashes conferem (ou sem hashes esperados)
          - error: mensagem de erro se houver divergência
          - source_integrity_verified: True apenas se hashes foram fornecidos E conferem
        """
        path = Path(model_path)
        if not path.exists() or not path.is_dir():
            return {
                "ok": False,
                "error": "Caminho inválido para validação de integridade.",
                "source_integrity_verified": False,
            }

        if not expected_hashes:
            return {
                "ok": True,
                "error": None,
                "source_integrity_verified": False,
                "reason": "Nenhum hash esperado fornecido. Autenticidade não verificada.",
            }

        mismatches = []
        missing = []
        for filename, expected_hash in expected_hashes.items():
            file_path = path / filename
            if not file_path.exists():
                missing.append(filename)
                continue
            actual_hash = self._sha256_file(file_path)
            if actual_hash != expected_hash:
                mismatches.append(
                    f"{filename}: hash divergente "
                    f"(esperado {expected_hash[:16]}..., obtido {actual_hash[:16]}...)"
                )

        if missing:
            return {
                "ok": False,
                "error": f"Arquivos ausentes: {', '.join(missing)}",
                "source_integrity_verified": False,
            }

        if mismatches:
            return {
                "ok": False,
                "error": "Falha na validação SHA-256 dos arquivos originais: "
                         + "; ".join(mismatches),
                "source_integrity_verified": False,
            }

        return {
            "ok": True,
            "error": None,
            "source_integrity_verified": True,
        }

    @staticmethod
    def _sha256_file(file_path: Path) -> str:
        """Calcula SHA-256 de um arquivo."""
        h = hashlib.sha256()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    def is_installed_custom(self, model_path: str) -> bool:
        return self.validate_model(model_path)["ok"]

    def model_path_custom(self, model_path: str) -> Optional[Path]:
        path = Path(model_path)
        if self.validate_model(str(path))["ok"]:
            return path
        return None

    # --------------------------------------------------------------
    # Catálogo / listagem
    # --------------------------------------------------------------
    def list_available(self) -> List[ModelEntry]:
        return list(self.CATALOG.values())

    def list_installed(self) -> List[ModelEntry]:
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
                    commit_hash=entry.commit_hash,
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
        try:
            import requests
        except Exception:
            self.logger.error("requests não instalado.")
            return []

        try:
            # Usar API HTTP pública do Hugging Face Hub
            params = {}
            if search:
                params["search"] = search
            if author:
                params["author"] = author
            if task:
                params["pipeline_tag"] = task
            params["limit"] = min(limit, 100)

            resp = requests.get(
                "https://huggingface.co/api/models",
                params=params,
                timeout=30,
            )
            if resp.status_code != 200:
                self.logger.error(f"Falha ao buscar modelos no Hugging Face: HTTP {resp.status_code}")
                return []

            data = resp.json()
            results = []
            for m in data:
                results.append({
                    "model_id": m.get("id", ""),
                    "author": m.get("author", ""),
                    "task": m.get("pipeline_tag", ""),
                    "downloads": m.get("downloads", 0),
                    "likes": m.get("likes", 0),
                    "tags": m.get("tags", []),
                })
            return results
        except Exception as exc:
            self.logger.error(f"Falha ao buscar modelos no Hugging Face: {exc}")
            return []
        except Exception as exc:
            self.logger.error(f"Falha ao buscar modelos no Hugging Face: {exc}")
            return []

    def classify_compatibility(self, model_info: Dict) -> Dict:
        model_id = model_info.get("model_id", "")
        tags = model_info.get("tags", [])
        task = model_info.get("task", "")

        if model_id in self.CATALOG:
            entry = self.CATALOG[model_id]
            return {
                "compatibility": entry.compatibility,
                "compatibility_reason": entry.compatibility_reason,
            }

        family = self._infer_model_family(model_id, tags)
        if family in self.NO_ADAPTER_FAMILIES:
            return {
                "compatibility": "no_adapter",
                "compatibility_reason": (
                    f"Família '{family}' sem adaptador de conversão CTranslate2 implementado."
                ),
            }

        arch = self._infer_architecture(tags, task, model_id)
        if arch not in self.CT2_COMPATIBLE_ARCHITECTURES:
            return {
                "compatibility": "incompatible",
                "compatibility_reason": (
                    f"Arquitetura '{arch}' não é compatível com CTranslate2 INT8 "
                    f"para execução local em CPU dentro do limite de 2 GB."
                ),
            }

        if not self._has_tokenizer_indicators(tags):
            return {
                "compatibility": "incompatible",
                "compatibility_reason": (
                    "Não foram encontrados indícios de tokenizer compatível "
                    "(SentencePiece, BPE, WordPiece ou WordLevel)."
                ),
            }

        return {
            "compatibility": "untested",
            "compatibility_reason": (
                "Atende aos critérios técnicos de compatibilidade, "
                "mas não foi baixado, convertido e validado neste ambiente."
            ),
        }

    def _infer_model_family(self, model_id: str, tags: List[str]) -> str:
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
        tags_joined = " ".join(tags).lower() + " " + task.lower() + " " + model_id.lower()
        for arch in self.CT2_COMPATIBLE_ARCHITECTURES:
            if arch.lower() in tags_joined:
                return arch
        return "unknown"

    def _has_tokenizer_indicators(self, tags: List[str]) -> bool:
        tags_joined = " ".join(tags).lower()
        for indicator in ["sentencepiece", "bpe", "wordpiece", "wordlevel", "tokenizer"]:
            if indicator in tags_joined:
                return True
        return False

    def _matches_patterns(self, filename: str, patterns: Optional[List[str]]) -> bool:
        """Verifica se um nome de arquivo corresponde aos padrões de download."""
        if not patterns:
            return True
        return any(fnmatch.fnmatch(filename, p) for p in patterns)

    @staticmethod
    def _emit_status(status_callback, message: str) -> None:
        """Chama o callback opcional de estágio (progresso textual) sem falhar."""
        if not status_callback:
            return
        try:
            status_callback(message)
        except Exception:
            pass

    def _incompatibility_message(
        self,
        repo_id: str,
        all_files: List[str],
        patterns: Optional[List[str]] = None,
    ) -> str:
        """Mensagem clara quando o repositório não tem arquivos conversíveis."""
        lower_files = [str(f).lower() for f in (all_files or [])]
        gguf_files = [f for f in lower_files if f.endswith(".gguf")]
        has_convertible = any(
            self._matches_patterns(f, patterns or self.DEFAULT_ALLOW_PATTERNS)
            for f in (all_files or [])
        )
        has_pytorch_bin = any(
            f.endswith("pytorch_model.bin") or f.startswith("pytorch_model-")
            for f in lower_files
        )
        has_safetensors = any(f.endswith(".safetensors") for f in lower_files)

        if gguf_files and not has_convertible:
            return (
                f"O repositório '{repo_id}' contém arquivos GGUF (formato do "
                "llama.cpp), que não podem ser convertidos para o motor local "
                "CTranslate2. Escolha um modelo PyTorch da família M2M100/NLLB/"
                "Marian — por exemplo facebook/m2m100_418M — ou baixe um dos "
                "modelos do catálogo."
            )
        if has_safetensors and not has_pytorch_bin:
            return (
                f"O repositório '{repo_id}' usa apenas arquivos .safetensors, "
                "formato que o conversor local ainda não suporta. Escolha um "
                "modelo com pytorch_model.bin (ex.: facebook/m2m100_418M)."
            )
        if not all_files:
            return (
                f"O repositório '{repo_id}' está vazio ou não pôde ser lido "
                "no Hugging Face."
            )
        return (
            f"Nenhum arquivo compatível foi encontrado no repositório "
            f"'{repo_id}' (esperado: pytorch_model.bin, config.json e "
            "arquivos de tokenizer). Escolha um modelo de tradução PyTorch, "
            "como facebook/m2m100_418M, ou um modelo do catálogo."
        )

    def _preflight_custom_repo(
        self,
        repo_id: str,
        revision: Optional[str] = None,
        allow_patterns: Optional[List[str]] = None,
        status_callback=None,
        allow_incompatible: bool = False,
    ) -> Dict:
        """Verifica, antes de baixar, se o repositório tem arquivos conversíveis.

        Quando allow_incompatible=True, repositórios incompatíveis (GGUF,
        .safetensors-só, etc.) não bloqueiam: retornam ok=True com
        incompatible=True e um warning, cabendo ao chamador decidir se prossegue.
        """
        try:
            import requests
        except Exception:
            return {
                "ok": False,
                "error": "requests não instalado. Não é possível baixar modelos.",
            }

        self._emit_status(
            status_callback, "Analisando arquivos do repositório no Hugging Face..."
        )
        try:
            resp = requests.get(
                f"https://huggingface.co/api/models/{repo_id}",
                params={"revision": revision or "main"},
                timeout=30,
            )
            if resp.status_code == 404:
                return {
                    "ok": False,
                    "error": (
                        f"Repositório '{repo_id}' não encontrado no Hugging Face. "
                        "Confira o nome 'autor/modelo'."
                    ),
                }
            if resp.status_code != 200:
                return {
                    "ok": False,
                    "error": (
                        "Falha ao consultar o repositório no Hugging Face "
                        f"(HTTP {resp.status_code}). Tente novamente."
                    ),
                }
            data = resp.json()
            siblings = data.get("siblings") or []
            all_files = [
                s.get("rfilename")
                for s in siblings
                if isinstance(s, dict) and s.get("rfilename")
            ]
        except Exception as exc:
            return {
                "ok": False,
                "error": (
                    "Não foi possível conectar ao Hugging Face para verificar "
                    f"o repositório '{repo_id}': {exc}"
                ),
            }

        patterns = (
            allow_patterns if allow_patterns is not None
            else self.DEFAULT_ALLOW_PATTERNS
        )
        matched = [f for f in all_files if self._matches_patterns(f, patterns)]
        has_weights = any(
            str(f).lower().endswith("pytorch_model.bin") for f in matched
        )
        is_incompatible = not matched or (allow_patterns is None and not has_weights)
        if is_incompatible:
            msg = self._incompatibility_message(repo_id, all_files, patterns)
            if allow_incompatible:
                # Usuário autorizou: não bloqueia, apenas avisa.
                return {
                    "ok": True,
                    "incompatible": True,
                    "warning": msg,
                    "all_files": all_files,
                    "matched": matched,
                }
            return {
                "ok": False,
                "incompatible": True,
                "error": msg,
                "all_files": all_files,
            }
        return {"ok": True, "error": None, "all_files": all_files, "matched": matched}

    def fetch_expected_hashes(
        self,
        model_id: str,
        revision: Optional[str] = None,
    ) -> Optional[Dict[str, str]]:
        """
        Busca hashes SHA-256 esperados de uma fonte confiável (API do Hugging Face).

        Consulta o Hugging Face Hub para obter metadados de arquivos do repositório
        e extrai hashes SHA-256 do armazenamento Git LFS, quando disponíveis.

        NÃO calcula hashes localmente como prova de autenticidade.
        Retorna None se não houver hashes verificáveis disponíveis.
        """
        try:
            import requests
        except Exception:
            return None

        try:
            # Usar API HTTP pública do Hugging Face Hub para obter metadados de arquivos
            url = f"https://huggingface.co/api/models/{model_id}"
            params = {"revision": revision or "main"}
            resp = requests.get(url, params=params, timeout=30)
            if resp.status_code != 200:
                return None

            data = resp.json()
            siblings = data.get("siblings", []) or []
            hashes: Dict[str, str] = {}
            for sibling in siblings:
                fname = sibling.get("rfilename")
                lfs = sibling.get("lfs") or {}
                sha256 = lfs.get("sha256") if isinstance(lfs, dict) else None
                if fname and sha256:
                    hashes[fname] = sha256
            return hashes if hashes else None
        except Exception:
            return None
        except Exception:
            # Se não conseguir obter hashes da fonte confiável, retorna None.
            # A autenticidade não será verificável criptograficamente.
            return None

    # --------------------------------------------------------------
    # Download seletivo do Hugging Face
    # --------------------------------------------------------------
    def download_model(
        self,
        model_id: str,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        target_dir_override: Optional[str] = None,
        allow_patterns: Optional[List[str]] = None,
        revision: Optional[str] = None,
        expected_hashes: Optional[Dict[str, str]] = None,
    ) -> Dict:
        """
        Baixa um modelo do Hugging Face para um diretório de trabalho.

        O download é feito arquivo por arquivo (via hf_hub_download) para
        permitir cancelamento entre arquivos. snapshot_download não expõe
        mecanismo de cancelamento na API HTTP pública do Hugging Face Hub.

        IMPORTANTE sobre cancelamento durante transferência de arquivo:
        A API HTTP pública do Hugging Face Hub não expõe mecanismo de cancelamento
        de cancelamento, callback de progresso ou mecanismo para interromper
        a transferência de um arquivo individual em andamento. O cancel_event
        é consultado ANTES e DEPOIS de cada arquivo, mas não pode interromper
        a transferência de um arquivo já iniciado. Isso é uma limitação da
        biblioteca, não uma omissão da implementação.

        Se target_dir_override for informado, baixa para esse caminho.
        Caso contrário, cria um diretório de trabalho no mesmo volume
        do destino final (não usa %TEMP% global).

        Retorna dict com ok, error, temp_path, source_integrity_verified, revision, commit_hash.
        """
        entry = self.CATALOG.get(model_id)
        if entry is None:
            return {"ok": False, "error": f"Modelo não encontrado no catálogo: {model_id}"}

        # Determina diretório de download
        if target_dir_override:
            download_dir = Path(target_dir_override)
            download_dir.mkdir(parents=True, exist_ok=True)
            atomic = False
        else:
            # Usar o models_dir como referência para criar temp no mesmo volume
            ref_dir = self.models_dir
            download_dir = Path(
                tempfile.mkdtemp(prefix=f"translatevn_dl_{model_id}_", dir=str(ref_dir))
            )
            self._temp_dirs[model_id] = download_dir
            atomic = True

        # Se já existe e é válido (não atômico), não baixa novamente
        if not atomic and self.is_installed(model_id):
            return {
                "ok": True,
                "error": None,
                "model_path": str(self.model_path(model_id)),
                "already_installed": True,
                "source_integrity_verified": False,
            }

        try:
            import requests
        except Exception:
            if atomic:
                self._cleanup_temp(model_id)
            return {
                "ok": False,
                "error": "requests não instalado. Não é possível baixar modelos.",
                "source_integrity_verified": False,
            }

        # Marca cancelamento
        ev = cancel_event or threading.Event()
        self._cancel_flags[model_id] = ev

        if progress_callback:
            self._download_progress[model_id] = {
                "callback": progress_callback,
                "downloaded": 0,
                "total": 0,
            }

        def _hf_progress(xfr_bytes: int, total_bytes: int):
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

        patterns = allow_patterns if allow_patterns is not None else self.DEFAULT_ALLOW_PATTERNS

        try:
            import requests
        except Exception:
            if atomic:
                self._cleanup_temp(model_id)
            return {
                "ok": False,
                "error": "requests não instalado. Não é possível baixar modelos.",
                "source_integrity_verified": False,
            }

        # Lista todos os arquivos do repositório via API HTTP pública
        try:
            resp = requests.get(
                f"https://huggingface.co/api/models/{entry.repo_id}",
                params={"revision": revision or "main"},
                timeout=30,
            )
            if resp.status_code != 200:
                if atomic:
                    self._cleanup_temp(model_id)
                return {
                    "ok": False,
                    "error": f"Falha ao listar arquivos do repositório: HTTP {resp.status_code}",
                    "source_integrity_verified": False,
                }
            data = resp.json()
            all_files = [s.get("rfilename") for s in (data.get("siblings") or []) if s.get("rfilename")]
        except Exception as exc:
            self.logger.error(f"Falha ao listar arquivos: {exc}")
            if atomic:
                self._cleanup_temp(model_id)
            return {
                "ok": False,
                "error": f"Falha ao listar arquivos do repositório: {exc}",
                "source_integrity_verified": False,
            }

        # Filtra pelos padrões permitidos
        files_to_download = [
            f for f in all_files if self._matches_patterns(f, patterns)
        ]

        if not files_to_download:
            if atomic:
                self._cleanup_temp(model_id)
            return {
                "ok": False,
                "error": f"Nenhum arquivo corresponde aos padrões {patterns} no repositório {entry.repo_id}.",
                "source_integrity_verified": False,
            }

        # Calcula o tamanho total de todos os arquivos ANTES de baixar,
        # para reportar um progresso acumulado e monotônico (0% a 100%)
        # independente da quantidade ou ordem dos arquivos.
        total_bytes = 0
        file_sizes = {}
        for filename in files_to_download:
            try:
                head = requests.head(
                    f"https://huggingface.co/{entry.repo_id}/resolve/{revision or 'main'}/{filename}",
                    timeout=(15, 30),
                    allow_redirects=True,
                )
                size = int(head.headers.get("content-length", 0) or 0)
            except Exception:
                size = 0
            file_sizes[filename] = size
            total_bytes += size

        bytes_downloaded = 0

        try:
            for idx, filename in enumerate(files_to_download):
                # Verifica cancelamento ANTES de iniciar cada arquivo
                if ev.is_set():
                    self.logger.warning(f"Download cancelado antes do arquivo {filename}")
                    if atomic:
                        self._cleanup_temp(model_id)
                    return {
                        "ok": False,
                        "error": "Download cancelado pelo usuário.",
                        "cancelled": True,
                        "source_integrity_verified": False,
                    }

                try:
                    # Download direto via HTTP do Hugging Face
                    file_url = f"https://huggingface.co/{entry.repo_id}/resolve/{revision or 'main'}/{filename}"
                    # timeout=(conexão, leitura): arquivos de peso podem ter
                    # vários GB e uma leitura de 60s é curta em conexões lentas.
                    file_resp = requests.get(
                        file_url, stream=True, timeout=(30, 600)
                    )
                    if file_resp.status_code != 200:
                        if atomic:
                            self._cleanup_temp(model_id)
                        return {
                            "ok": False,
                            "error": f"Falha ao baixar arquivo '{filename}': HTTP {file_resp.status_code}",
                            "source_integrity_verified": False,
                        }

                    out_path = download_dir / filename
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(out_path, "wb") as f:
                        for chunk in file_resp.iter_content(chunk_size=8192):
                            if ev.is_set():
                                self.logger.warning(f"Download cancelado durante arquivo {filename}")
                                if atomic:
                                    self._cleanup_temp(model_id)
                                return {
                                    "ok": False,
                                    "error": "Download cancelado pelo usuário.",
                                    "cancelled": True,
                                    "source_integrity_verified": False,
                                }
                            if chunk:
                                f.write(chunk)
                                bytes_downloaded += len(chunk)
                                if progress_callback and total_bytes > 0:
                                    try:
                                        progress_callback(bytes_downloaded, total_bytes)
                                    except Exception:
                                        pass
                except Exception as exc:
                    self.logger.error(f"Falha ao baixar arquivo {filename}: {exc}")
                    if atomic:
                        self._cleanup_temp(model_id)
                    return {
                        "ok": False,
                        "error": f"Falha ao baixar arquivo '{filename}': {exc}",
                        "source_integrity_verified": False,
                    }

                # Verifica cancelamento DEPOIS de cada arquivo
                if ev.is_set():
                    self.logger.warning(f"Download cancelado após o arquivo {filename}")
                    if atomic:
                        self._cleanup_temp(model_id)
                    return {
                        "ok": False,
                        "error": "Download cancelado pelo usuário.",
                        "cancelled": True,
                        "source_integrity_verified": False,
                    }

        except InterruptedError:
            if atomic:
                self._cleanup_temp(model_id)
            return {
                "ok": False,
                "error": "Download cancelado pelo usuário.",
                "cancelled": True,
                "source_integrity_verified": False,
            }
        except Exception as exc:
            self.logger.error(f"Falha ao baixar modelo {model_id}: {exc}")
            if atomic:
                self._cleanup_temp(model_id)
            return {"ok": False, "error": str(exc), "source_integrity_verified": False}
        finally:
            self._cancel_flags.pop(model_id, None)
            self._download_progress.pop(model_id, None)

        # Valida integridade dos arquivos originais (source integrity)
        if expected_hashes is not None:
            source_validation = self.validate_source_integrity(
                str(download_dir),
                expected_hashes=expected_hashes,
            )
            source_integrity_verified = source_validation.get(
                "source_integrity_verified", False
            )
            if not source_validation["ok"]:
                if atomic:
                    self._cleanup_temp(model_id)
                return {
                    "ok": False,
                    "error": source_validation["error"],
                    "source_integrity_verified": source_integrity_verified,
                }
        else:
            source_integrity_verified = False

        # Resolve commit hash da revisão baixada (se disponível)
        commit_hash = None
        try:
            import requests
            resp = requests.get(
                f"https://huggingface.co/api/models/{entry.repo_id}",
                params={"revision": revision or "main"},
                timeout=30,
            )
            if resp.status_code == 200:
                data = resp.json()
                commit_hash = data.get("sha") or data.get("commit_hash")
        except Exception:
            # Não falha o download por não conseguir obter o hash
            pass

        return {
            "ok": True,
            "error": None,
            "temp_path": str(download_dir),
            "atomic": atomic,
            "revision": revision,
            "commit_hash": commit_hash,
            "already_installed": False,
            "source_integrity_verified": source_integrity_verified,
        }

    def cancel_download(self, model_id: str) -> bool:
        """Solicita cancelamento do download de um modelo."""
        ev = self._cancel_flags.get(model_id)
        if ev:
            ev.set()
        return True

    def copy_tokenizer_files(self, source_dir, target_dir) -> List[str]:
        """
        Copia os arquivos de tokenizer do download original para o diretório
        do modelo convertido. Necessário porque o ct2-transformers-converter
        gera apenas shared_vocabulary.json (vocabulário CT2), sem o arquivo
        SentencePiece usado para tokenizar texto.
        """
        src_dir = Path(source_dir)
        dst_dir = Path(target_dir)
        dst_dir.mkdir(parents=True, exist_ok=True)
        copied: List[str] = []
        for name in self.TOKENIZER_FILES:
            src = src_dir / name
            if src.exists():
                shutil.copy2(str(src), str(dst_dir / name))
                copied.append(name)
        if copied:
            self.logger.info(f"Tokenizer copiado para {dst_dir}: {', '.join(copied)}")
        return copied

    def ensure_tokenizer_files(self, repo_id: str, target_dir) -> Optional[Path]:
        """
        Garante que o diretório do modelo tenha um arquivo de tokenizer
        SentencePiece. Se não houver, baixa os arquivos necessários do
        Hugging Face (somente tokenizer, nunca os pesos do modelo).

        Retorna o caminho do arquivo .model encontrado/baixado ou None.
        """
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)

        existing = list(target.glob("*.model")) + list(target.glob("**/*.model"))
        if existing:
            return existing[0]

        try:
            import requests  # noqa: F401
        except Exception:
            self.logger.error("requests não instalado; não é possível buscar tokenizer.")
            return None

        for name in self.TOKENIZER_FILES:
            dst = target / name
            if dst.exists():
                continue
            try:
                resp = requests.get(
                    f"https://huggingface.co/{repo_id}/resolve/main/{name}",
                    timeout=60,
                )
                if resp.status_code == 200:
                    dst.write_bytes(resp.content)
            except Exception as exc:
                self.logger.warning(f"Falha ao baixar tokenizer {name}: {exc}")

        existing = list(target.glob("*.model")) + list(target.glob("**/*.model"))
        return existing[0] if existing else None

    def _cleanup_temp(self, model_id: str) -> None:
        """Remove diretório temporário de download."""
        temp_dir = self._temp_dirs.pop(model_id, None)
        if temp_dir:
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception as exc:
                self.logger.warning(f"Falha ao limpar temporário {temp_dir}: {exc}")

    # --------------------------------------------------------------
    # Conversão PyTorch → CTranslate2 INT8
    # --------------------------------------------------------------
    def convert_to_ct2(
        self,
        model_id: str,
        source_dir: str,
        cancel_event: Optional[threading.Event] = None,
        work_dir: Optional[str] = None,
    ) -> Dict:
        """
        Executa ct2-transformers-converter para converter um modelo
        PyTorch em CTranslate2 INT8 em um diretório temporário.

        O resultado é gravado em um diretório temporário no mesmo volume
        do work_dir (ou do models_dir se work_dir não for fornecido).
        O chamador (install_model_complete) é responsável por promover
        o diretório para o destino final apenas após todas as validações.

        Retorna dict com ok, error, model_path (caminho do diretório temporário),
        converted_model_validated.
        """
        is_custom = model_id.startswith("custom:")
        if not is_custom:
            entry = self.CATALOG.get(model_id)
            if entry is None:
                return {"ok": False, "error": f"Modelo não encontrado no catálogo: {model_id}"}

        src = Path(source_dir)
        if not src.exists() or not src.is_dir():
            return {"ok": False, "error": f"Diretório de origem não existe: {source_dir}"}

        # Verifica se o conversor está disponível
        converter_path = shutil.which(self.CT2_CONVERTER_CMD)
        if not converter_path:
            return {
                "ok": False,
                "error": (
                    f"Conversor '{self.CT2_CONVERTER_CMD}' não encontrado no PATH. "
                    "Instale ctranslate2 e transformers para habilitar a conversão."
                ),
                "converted_model_validated": False,
            }

        # Determina diretório de trabalho para conversão (mesmo volume)
        if work_dir:
            conv_parent = Path(work_dir)
        else:
            conv_parent = self.models_dir
        conv_parent.mkdir(parents=True, exist_ok=True)

        # Diretório temporário para a conversão (não grava diretamente no destino final)
        safe_model_id = re.sub(
            r"[^A-Za-z0-9._-]+", "_", model_id.replace("/", "_").replace("\\", "_")
        )
        temp_conv_dir = Path(
            tempfile.mkdtemp(
                prefix=f"translatevn_conv_{safe_model_id}_", dir=str(conv_parent)
            )
        )
        self._temp_conversion_dirs[model_id] = temp_conv_dir

        # Marca cancelamento para este modelo
        ev = cancel_event or threading.Event()
        self._cancel_flags[model_id] = ev

        try:
            # Monta comando de conversão
            cmd = [
                converter_path,
                "--model", str(src),
                "--output_dir", str(temp_conv_dir),
                "--quantization", "int8",
                "--force",
            ]

            self.logger.info(f"Iniciando conversão CTranslate2: {' '.join(cmd)}")

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            self._conversion_processes[model_id] = proc

            # Captura saída em tempo real (não bloqueia o cancelamento)
            stdout_lines = []
            stderr_lines = []

            def _read_stream(stream, sink):
                for line in iter(stream.readline, ""):
                    if ev.is_set():
                        break
                    sink.append(line)
                stream.close()

            import threading as _threading
            t_out = _threading.Thread(target=_read_stream, args=(proc.stdout, stdout_lines), daemon=True)
            t_err = _threading.Thread(target=_read_stream, args=(proc.stderr, stderr_lines), daemon=True)
            t_out.start()
            t_err.start()

            # Aguarda término ou cancelamento
            while proc.poll() is None:
                if ev.is_set():
                    self.logger.warning(f"Cancelando conversão de {model_id}")
                    try:
                        proc.terminate()
                        proc.wait(timeout=10)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    # Limpa diretório temporário de conversão parcial
                    try:
                        shutil.rmtree(temp_conv_dir, ignore_errors=True)
                    except Exception:
                        pass
                    return {
                        "ok": False,
                        "error": "Conversão cancelada pelo usuário.",
                        "cancelled": True,
                        "converted_model_validated": False,
                    }
                # Pequeno intervalo para não travar a CPU
                import time as _time
                _time.sleep(0.2)

            t_out.join(timeout=5)
            t_err.join(timeout=5)

            # Verifica resultado
            if proc.returncode != 0:
                stderr_text = "".join(stderr_lines)
                self.logger.error(f"Conversão falhou (código {proc.returncode}): {stderr_text}")
                # Limpa diretório temporário de conversão falhada
                try:
                    shutil.rmtree(temp_conv_dir, ignore_errors=True)
                except Exception:
                    pass
                return {
                    "ok": False,
                    "error": (
                        f"Conversão CTranslate2 falhou (código {proc.returncode}). "
                        f"{stderr_text[-500:] if stderr_text else ''}"
                    ),
                    "converted_model_validated": False,
                }

            # Valida o modelo convertido no diretório temporário (estrutural apenas)
            validation = self.validate_model(str(temp_conv_dir))
            if not validation["ok"]:
                # Limpa diretório temporário de conversão inválida
                try:
                    shutil.rmtree(temp_conv_dir, ignore_errors=True)
                except Exception:
                    pass
                return {
                    "ok": False,
                    "error": f"Modelo convertido mas validação falhou: {validation['error']}",
                    "converted_model_validated": False,
                }

            # Marca como convertido no catálogo (o caminho real será definido no install_model_complete)
            if not is_custom:
                entry.ct2_converted = True
            return {
                "ok": True,
                "error": None,
                "model_path": str(temp_conv_dir),
                "converted": True,
                "converted_model_validated": True,
                "validation": validation,
                "temp_conversion_dir": str(temp_conv_dir),
            }

        except Exception as exc:
            self.logger.error(f"Exceção durante conversão de {model_id}: {exc}")
            # Limpa diretório temporário de conversão em caso de exceção
            try:
                shutil.rmtree(temp_conv_dir, ignore_errors=True)
            except Exception:
                pass
            return {"ok": False, "error": str(exc), "converted_model_validated": False}
        finally:
            self._conversion_processes.pop(model_id, None)
            self._cancel_flags.pop(model_id, None)

    def cancel_conversion(self, model_id: str) -> bool:
        """Cancela um processo de conversão em andamento."""
        ev = self._cancel_flags.get(model_id)
        if ev:
            ev.set()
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
        return bool(ev)

    def _cleanup_conversion_temp(self, model_id: str) -> None:
        """Remove diretório temporário de conversão se ainda não foi promovido."""
        temp_dir = self._temp_conversion_dirs.pop(model_id, None)
        if temp_dir:
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception as exc:
                self.logger.warning(f"Falha ao limpar temporário de conversão {temp_dir}: {exc}")

    # --------------------------------------------------------------
    # Backup e rollback para instalação transacional
    # --------------------------------------------------------------
    def _backup_existing_installation(self, final_dir: Path, model_id: str) -> Optional[Path]:
        """
        Faz backup de uma instalação existente no destino final antes de sobrescrever.

        Retorna o caminho do backup se houver algo para backup, ou None se não existir.
        O backup é criado no mesmo volume do destino final.
        """
        if not final_dir.exists():
            return None

        # Verifica se a instalação existente é válida ou não
        is_valid = self.validate_model(str(final_dir))["ok"]

        safe_model_id = model_id.replace("/", "_").replace("\\", "_").replace(":", "_")
        backup_dir = Path(
            tempfile.mkdtemp(
                prefix=f"translatevn_backup_{safe_model_id}_",
                dir=str(final_dir.parent),
            )
        )
        self._backup_dirs[model_id] = backup_dir

        try:
            # Copia a instalação existente para o backup
            for item in final_dir.iterdir():
                dest = backup_dir / item.name
                if item.is_dir():
                    shutil.copytree(str(item), str(dest))
                else:
                    shutil.copy2(str(item), str(dest))
            self.logger.info(
                f"Backup da instalação {'válida' if is_valid else 'inválida/incompleta'}"
                f" em {final_dir} criado em {backup_dir}"
            )
            return backup_dir
        except Exception as exc:
            self.logger.warning(f"Falha ao criar backup de {final_dir}: {exc}")
            # Limpa backup parcial
            try:
                shutil.rmtree(backup_dir, ignore_errors=True)
            except Exception:
                pass
            self._backup_dirs.pop(model_id, None)
            return None

    def _rollback_from_backup(self, model_id: str, final_dir: Path) -> bool:
        """
        Restaura a instalação anterior a partir do backup.

        Retorna True se o rollback foi bem-sucedido, False caso contrário.
        """
        backup_dir = self._backup_dirs.get(model_id)
        if not backup_dir or not backup_dir.exists():
            return False

        try:
            # Remove destino final atual (pode estar parcial/corrompido)
            if final_dir.exists():
                shutil.rmtree(final_dir, ignore_errors=True)

            # Restaura do backup
            shutil.copytree(str(backup_dir), str(final_dir))

            # Limpa backup
            shutil.rmtree(backup_dir, ignore_errors=True)
            self._backup_dirs.pop(model_id, None)

            self.logger.info(f"Rollback concluído: {final_dir} restaurado do backup.")
            return True
        except Exception as exc:
            self.logger.error(f"Falha no rollback de {final_dir}: {exc}")
            return False

    def _cleanup_backup(self, model_id: str) -> None:
        """Remove diretório de backup após promoção bem-sucedida."""
        backup_dir = self._backup_dirs.pop(model_id, None)
        if backup_dir:
            try:
                shutil.rmtree(backup_dir, ignore_errors=True)
            except Exception as exc:
                self.logger.warning(f"Falha ao limpar backup {backup_dir}: {exc}")

    # --------------------------------------------------------------
    # Fluxo completo de instalação (download → conversão → validação → registro)
    # --------------------------------------------------------------
    def install_model_complete(
        self,
        model_id: str,
        target_dir_override: Optional[str] = None,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        allow_patterns: Optional[List[str]] = None,
        revision: Optional[str] = None,
        expected_hashes: Optional[Dict[str, str]] = None,
        force: bool = False,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> Dict:
        """
        Executa o fluxo completo de instalação de um modelo de forma transacional:

          1. Busca hashes SHA-256 esperados da fonte confiável (Hugging Face API).
          2. Download seletivo para diretório de trabalho (mesmo volume do destino).
          3. Valida integridade dos arquivos originais (source_integrity_verified).
          4. Conversão PyTorch → CTranslate2 INT8 em diretório temporário.
          5. Validação estrutural do modelo convertido (converted_model_validated).
          6. Backup da instalação anterior (se existir).
          7. Promoção atômica para o destino final (mesmo volume).
          8. Registro no catálogo apenas após promoção bem-sucedida.

        A instalação só é declarada concluída após todas as etapas
        serem aprovadas. Em caso de falha, instalações anteriores
        válidas são restauradas via rollback e diretórios temporários
        são removidos.

        Retorna dict com:
          - ok: True se a instalação foi concluída com sucesso.
          - error: mensagem de erro se falhar.
          - model_path: caminho do modelo instalado.
          - already_installed: True se já existia instalação válida.
          - commit_hash: revisão imutável do repositório.
          - source_integrity_verified: True se SHA-256 dos arquivos originais foi verificada.
          - converted_model_validated: True se a validação estrutural do CT2 passou.
          - authenticity_verified: alias para source_integrity_verified.
        """
        entry = self.CATALOG.get(model_id)
        if entry is None:
            return {"ok": False, "error": f"Modelo não encontrado no catálogo: {model_id}"}

        # Diretório final
        if target_dir_override:
            final_dir = Path(target_dir_override)
        else:
            final_dir = self.models_dir / entry.filename

        # Se já existe e é válido, não reinstala (preserva instalação anterior),
        # exceto quando force=True (usado por "Atualizar modelo": baixa a
        # revisão mais recente e substitui de forma transacional com backup).
        if not force and final_dir.exists() and (final_dir / "model.bin").exists():
            existing_validation = self.validate_model(str(final_dir))
            if existing_validation["ok"]:
                return {
                    "ok": True,
                    "error": None,
                    "model_path": str(final_dir),
                    "already_installed": True,
                    "commit_hash": entry.commit_hash,
                    "source_integrity_verified": bool(entry.commit_hash),
                    "converted_model_validated": True,
                    "authenticity_verified": bool(entry.commit_hash),
                }
            # Instalação existente é inválida/incompleta — prosseguir com substituição
            self.logger.info(
                f"Instalação existente em {final_dir} é inválida. Será substituída."
            )

        # Diretório de staging para promoção atômica (mesmo volume do destino)
        staging_dir = Path(
            tempfile.mkdtemp(prefix=f"translatevn_stage_{model_id}_", dir=str(final_dir.parent))
        )
        self._temp_conversion_dirs[model_id] = staging_dir

        # 0. Busca hashes SHA-256 esperados da fonte confiável (se não fornecidos)
        if expected_hashes is None:
            self._emit_status(
                status_callback, "Verificando integridade dos arquivos no Hugging Face..."
            )
            expected_hashes = self.fetch_expected_hashes(
                entry.repo_id,
                revision=revision,
            )
        source_integrity_verified = expected_hashes is not None

        self._emit_status(status_callback, "Baixando arquivos do modelo...")

        try:
            # 1. Download para diretório de trabalho (mesmo volume do destino)
            dl_result = self.download_model(
                model_id,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
                target_dir_override=None,  # sempre temporário para atomicidade
                allow_patterns=allow_patterns,
                revision=revision,
                expected_hashes=expected_hashes,
            )
            if not dl_result["ok"]:
                return dl_result

            temp_dl_dir = dl_result["temp_path"]
            commit_hash = dl_result.get("commit_hash")
            source_integrity_verified = dl_result.get(
                "source_integrity_verified", source_integrity_verified
            )

            # Garante que o diretório de origem tenha o arquivo SentencePiece
            # ANTES de chamar o conversor. O ct2-transformers-converter carrega
            # o tokenizer do diretório de origem e falha com
            # RuntimeError: NOT_FOUND: "None" quando o arquivo .model está ausente.
            if not (
                list(Path(temp_dl_dir).glob("*.model"))
                + list(Path(temp_dl_dir).glob("**/*.model"))
            ):
                self.ensure_tokenizer_files(entry.repo_id, temp_dl_dir)

            # 2. Conversão PyTorch → CTranslate2 INT8 (em diretório temporário)
            self._emit_status(
                status_callback,
                "Convertendo modelo para CTranslate2 (pode demorar alguns minutos)...",
            )
            conv_result = self.convert_to_ct2(
                model_id,
                source_dir=str(temp_dl_dir),
                cancel_event=cancel_event,
                work_dir=str(final_dir.parent),  # mesmo volume do destino
            )
            if conv_result["ok"]:
                # Copia o tokenizer original para o modelo convertido ANTES
                # de remover os arquivos baixados (o conversor não faz isso).
                self.copy_tokenizer_files(temp_dl_dir, conv_result["temp_conversion_dir"])

            # Limpa arquivos originais baixados (não são mais necessários após conversão)
            try:
                shutil.rmtree(temp_dl_dir, ignore_errors=True)
            except Exception:
                pass
            self._temp_dirs.pop(model_id, None)
            if not conv_result["ok"]:
                return conv_result

            temp_conv_dir = Path(conv_result["temp_conversion_dir"])
            converted_model_validated = conv_result.get("converted_model_validated", False)

            # 3. Validação de integridade no diretório temporário de conversão
            self._emit_status(status_callback, "Validando e finalizando o modelo...")
            validation = self.validate_model(str(temp_conv_dir))
            if not validation["ok"]:
                return {
                    "ok": False,
                    "error": f"Modelo convertido não passou na validação estrutural: {validation['error']}",
                    "source_integrity_verified": source_integrity_verified,
                    "converted_model_validated": False,
                }

            # 4. Backup da instalação anterior (se existir e for inválida)
            backup_dir = self._backup_existing_installation(final_dir, model_id)

            try:
                # 5. Promoção atômica: move diretório temporário validado para o destino final
                if final_dir.exists():
                    # Remove destino final inválido antes da promoção
                    try:
                        shutil.rmtree(final_dir, ignore_errors=True)
                    except Exception as exc:
                        # Tenta rollback se houver backup
                        if backup_dir:
                            self._rollback_from_backup(model_id, final_dir)
                        return {
                            "ok": False,
                            "error": f"Não foi possível limpar destino final {final_dir}: {exc}",
                            "source_integrity_verified": source_integrity_verified,
                            "converted_model_validated": converted_model_validated,
                            "authenticity_verified": source_integrity_verified,
                        }

                self._atomic_replace(temp_conv_dir, final_dir)

            except Exception as exc:
                # Falha durante promoção: tenta rollback do backup
                if backup_dir:
                    self._rollback_from_backup(model_id, final_dir)
                return {
                    "ok": False,
                    "error": f"Falha ao promover modelo para destino final: {exc}",
                    "source_integrity_verified": source_integrity_verified,
                    "converted_model_validated": converted_model_validated,
                    "authenticity_verified": source_integrity_verified,
                }

            # 6. Limpa backup (não é mais necessário após promoção bem-sucedida)
            self._cleanup_backup(model_id)

            # 7. Registro: atualiza metadados no catálogo apenas após promoção bem-sucedida
            entry.ct2_converted = True
            entry.installed = True
            entry.local_path = final_dir
            entry.commit_hash = commit_hash or entry.commit_hash

            return {
                "ok": True,
                "error": None,
                "model_path": str(final_dir),
                "already_installed": False,
                "commit_hash": entry.commit_hash,
                "validation": validation,
                "source_integrity_verified": source_integrity_verified,
                "converted_model_validated": converted_model_validated,
                "authenticity_verified": source_integrity_verified,
            }

        finally:
            # Limpa diretório temporário de download (não toca no destino final já promovido)
            self._cleanup_temp(model_id)
            # Limpa diretório temporário de conversão se ainda existir (não foi promovido)
            self._cleanup_conversion_temp(model_id)
            # Limpa staging dir se ainda existir
            if staging_dir.exists():
                try:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                except Exception:
                    pass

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
            entry.installed = False
            entry.local_path = None
            entry.ct2_converted = False
            return {"ok": True, "error": None}
        except Exception as exc:
            self.logger.error(f"Falha ao remover modelo {model_id}: {exc}")
            return {"ok": False, "error": str(exc)}

    # --------------------------------------------------------------
    # Modelos custom do Hugging Face (repo_id arbitrário, não no CATALOG)
    # --------------------------------------------------------------
    def list_custom_models(self) -> List[Dict]:
        """Lista modelos custom do Hugging Face instalados via repo_id arbitrário."""
        self._load_custom_models()
        return list(self._custom_models.values())

    def get_custom_model(self, repo_id: str) -> Optional[dict]:
        """Retorna metadados de um modelo custom instalado pelo repo_id."""
        self._load_custom_models()
        key = self._custom_key(repo_id)
        return self._custom_models.get(key)

    def _load_custom_models(self) -> None:
        """Carrega o registro de modelos custom do disco (JSON)."""
        try:
            if self.custom_models_file.exists():
                data = json.loads(self.custom_models_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._custom_models = data
        except Exception as exc:
            self.logger.warning(f"Falha ao carregar modelos custom: {exc}")
            self._custom_models = {}

    def _save_custom_models(self) -> None:
        """Persiste o registro de modelos custom no disco (JSON)."""
        try:
            self.custom_models_file.parent.mkdir(parents=True, exist_ok=True)
            self.custom_models_file.write_text(
                json.dumps(self._custom_models, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            self.logger.error(f"Falha ao salvar modelos custom: {exc}")

    @staticmethod
    def _custom_key(repo_id: str) -> str:
        """Chave estável para um repo_id (normaliza para lowercase)."""
        return repo_id.strip().lower()

    def register_installed_model(
        self,
        repo_id: str,
        local_path: str,
        commit_hash: Optional[str] = None,
        revision: Optional[str] = None,
    ) -> None:
        """Registra um modelo instalado (catálogo ou custom) em qualquer pasta.

        Permite que "Atualizar modelo" e "Remover modelo" localizem o
        repositório de origem mesmo quando o modelo foi instalado fora de
        models_dir, e também mantém modelos do catálogo instalados em pasta
        custom rastreáveis após reiniciar o app.
        """
        repo_id = (repo_id or "").strip()
        local_path = (local_path or "").strip()
        if not repo_id or not local_path:
            return
        self._load_custom_models()
        self._custom_models[self._custom_key(repo_id)] = {
            "repo_id": repo_id,
            "local_path": local_path,
            "installed": True,
            "commit_hash": commit_hash,
            "revision": revision,
            "installed_at": time.time(),
        }
        self._save_custom_models()

    def unregister_installed_model(self, repo_id: str) -> None:
        """Remove o registro de um modelo instalado (sem apagar arquivos)."""
        repo_id = (repo_id or "").strip()
        if not repo_id:
            return
        self._load_custom_models()
        if self._custom_models.pop(self._custom_key(repo_id), None) is not None:
            self._save_custom_models()

    def unregister_installed_model_by_path(self, local_path: str) -> None:
        """Remove do registro qualquer entrada que aponte para local_path."""
        self._load_custom_models()
        target = str(Path(local_path).resolve()).lower() if local_path else ""
        if not target:
            return
        changed = False
        for key, entry in list(self._custom_models.items()):
            try:
                p = str(Path(entry.get("local_path", "")).resolve()).lower()
            except Exception:
                p = str(entry.get("local_path", "")).lower()
            if p == target:
                self._custom_models.pop(key, None)
                changed = True
        if changed:
            self._save_custom_models()

    def _infer_repo_from_hf_url(self, url: str) -> Optional[str]:
        """
        Extrai o repo_id (ex: 'facebook/m2m100_418M') de uma URL do Hugging Face.
        Aceita URLs como:
          https://huggingface.co/facebook/m2m100_418M
          https://huggingface.co/facebook/m2m100_418M/tree/main
        Retorna None se não conseguir extrair.
        """
        try:
            url = url.strip()
            # Remove protocolo
            if url.startswith("http://") or url.startswith("https://"):
                url = url.split("://", 1)[1]
            # pega somente o domínio e caminho (ignora query/fragment)
            url = url.split("?")[0].split("#")[0]
            parts = [p for p in url.split("/") if p]
            # Espera: huggingface.co/<author>/<model>[/...]
            if len(parts) >= 3 and parts[0].lower() == "huggingface.co":
                return f"{parts[1]}/{parts[2]}"
            # Formato curto: author/model
            if len(parts) == 2:
                return f"{parts[0]}/{parts[1]}"
        except Exception:
            pass
        return None

    def resolve_custom_repo_id(self, model_id: str) -> Optional[str]:
        """
        Dado um model_id ou URL do Hugging Face, resolve para um repo_id canônico.
        Retorna None se não for um repo_id válido.
        """
        model_id = (model_id or "").strip()
        if not model_id:
            return None
        # Se for uma URL, extrai o repo_id
        if model_id.startswith("http://") or model_id.startswith("https://"):
            return self._infer_repo_from_hf_url(model_id)
        # Caso já seja author/model
        if "/" in model_id and len(model_id.split("/")) == 2:
            return model_id
        return None

    # Nomes de idioma por extenso (e. "spanish", "portuguese") que o
    # banco de projeto ou o usuário podem informar. O M2M100 só aceita
    # códigos curtos ("es", "pt"), então normalizamos antes de consultar
    # o mapa. Sem isso, "spanish" não bate em nada e o motor caía no
    # fallback "en", traduzindo espanhol como se fosse inglês.
    _LANGUAGE_NAMES = {
        # português
        "portuguese": "pt", "portugues": "pt", "português": "pt",
        "pt_br": "pt", "pt-br": "pt", "pt_br": "pt", "brazilian": "pt",
        "br": "pt",
        # espanhol
        "spanish": "es", "espanhol": "es", "español": "es", "castellano": "es",
        # inglês
        "english": "en", "ingles": "en", "inglês": "en",
        # francês
        "french": "fr", "francês": "fr", "frances": "fr",
        # alemão
        "german": "de", "alemão": "de", "alemao": "de",
        # italiano
        "italian": "it", "italiano": "it",
        # japonês
        "japanese": "ja", "japones": "ja", "japonês": "ja",
        # coreano
        "korean": "ko", "coreano": "ko",
        # chinês
        "chinese": "zh", "chinês": "zh", "chines": "zh",
        # russo
        "russian": "ru", "russo": "ru",
        # árabe
        "arabic": "ar", "arabe": "ar", "árabe": "ar",
        # hindi
        "hindi": "hi",
        # turco
        "turkish": "tr", "turco": "tr",
        # polaco
        "polish": "pl", "polaco": "pl",
        # ucraniano
        "ukrainian": "uk", "ucraniano": "uk",
        # vietnamita
        "vietnamese": "vi", "vietnamita": "vi",
        # tailandês
        "thai": "th", "tailandes": "th", "tailandês": "th",
        # indonésio
        "indonesian": "id", "indonesio": "id", "indonésio": "id",
    }

    # --------------------------------------------------------------
    # Mapeamento de códigos de idioma para M2M100
    # --------------------------------------------------------------
    @classmethod
    def to_m2m100_code(cls, lang: str) -> Optional[str]:
        if not lang:
            return None
        key = str(lang).strip().lower()
        # Código direto já no mapa (ex: "es", "pt", "pt_BR", "auto").
        if key in cls.M2M100_CODE_MAP:
            return cls.M2M100_CODE_MAP[key]
        # Nome por extenso (ex: "spanish" -> "es").
        return cls._LANGUAGE_NAMES.get(key)

    @classmethod
    def supported_languages(cls) -> List[str]:
        return [c for c in cls.M2M100_CODE_MAP.values() if c is not None]

    # --------------------------------------------------------------
    # Download de modelo custom do Hugging Face (repo_id arbitrário)
    # --------------------------------------------------------------
    def download_custom_hf_model(
        self,
        repo_id: str,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        target_dir_override: Optional[str] = None,
        allow_patterns: Optional[List[str]] = None,
        revision: Optional[str] = None,
        expected_hashes: Optional[Dict[str, str]] = None,
    ) -> Dict:
        """
        Baixa um modelo de um repo_id arbitrário do Hugging Face (não precisa
        estar no CATALOG estático). Reúne a lista de arquivos via API pública
        do Hugging Face e faz download seletivo arquivo por arquivo.

        Retorna dict com ok, error, temp_path, revision, commit_hash,
        source_integrity_verified.
        """
        repo_id = self.resolve_custom_repo_id(repo_id) or repo_id
        if not repo_id or "/" not in repo_id:
            return {
                "ok": False,
                "error": f"repo_id inválido: {repo_id}. Use o formato 'autor/modelo' ou uma URL do Hugging Face.",
                "source_integrity_verified": False,
            }

        # Determina diretório de download
        if target_dir_override:
            download_dir = Path(target_dir_override)
            download_dir.mkdir(parents=True, exist_ok=True)
            atomic = False
        else:
            ref_dir = self.models_dir
            safe_repo = re.sub(
                r"[^A-Za-z0-9._-]+", "_", repo_id.replace("/", "_").replace("\\", "_")
            )
            download_dir = Path(
                tempfile.mkdtemp(
                    prefix=f"translatevn_dl_custom_{safe_repo}_", dir=str(ref_dir)
                )
            )
            self._temp_dirs[f"custom:{repo_id}"] = download_dir
            atomic = True

        try:
            import requests
        except Exception:
            if atomic:
                self._cleanup_temp(f"custom:{repo_id}")
            return {
                "ok": False,
                "error": "requests não instalado. Não é possível baixar modelos.",
                "source_integrity_verified": False,
            }

        ev = cancel_event or threading.Event()
        self._cancel_flags[f"custom:{repo_id}"] = ev

        if progress_callback:
            self._download_progress[f"custom:{repo_id}"] = {
                "callback": progress_callback,
                "downloaded": 0,
                "total": 0,
            }

        def _hf_progress(xfr_bytes: int, total_bytes: int):
            key = f"custom:{repo_id}"
            if key in self._download_progress:
                prog = self._download_progress[key]
                prog["downloaded"] = xfr_bytes
                prog["total"] = total_bytes
                cb = prog["callback"]
                if cb:
                    try:
                        cb(xfr_bytes, total_bytes)
                    except Exception:
                        pass

        patterns = allow_patterns if allow_patterns is not None else self.DEFAULT_ALLOW_PATTERNS

        # Lista todos os arquivos do repositório via API HTTP pública
        try:
            resp = requests.get(
                f"https://huggingface.co/api/models/{repo_id}",
                params={"revision": revision or "main"},
                timeout=30,
            )
            if resp.status_code != 200:
                if atomic:
                    self._cleanup_temp(f"custom:{repo_id}")
                return {
                    "ok": False,
                    "error": f"Falha ao listar arquivos do repositório: HTTP {resp.status_code}",
                    "source_integrity_verified": False,
                }
            data = resp.json()
            all_files = [s.get("rfilename") for s in (data.get("siblings") or []) if s.get("rfilename")]
        except Exception as exc:
            self.logger.error(f"Falha ao listar arquivos: {exc}")
            if atomic:
                self._cleanup_temp(f"custom:{repo_id}")
            return {
                "ok": False,
                "error": f"Falha ao listar arquivos do repositório: {exc}",
                "source_integrity_verified": False,
            }

        files_to_download = [f for f in all_files if self._matches_patterns(f, patterns)]

        if not files_to_download:
            if atomic:
                self._cleanup_temp(f"custom:{repo_id}")
            return {
                "ok": False,
                "error": self._incompatibility_message(repo_id, all_files, patterns),
                "source_integrity_verified": False,
            }

        # Calcula o tamanho total de todos os arquivos ANTES de baixar,
        # para reportar um progresso acumulado e monotônico (0% a 100%)
        # independente da quantidade ou ordem dos arquivos.
        total_bytes = 0
        file_sizes = {}
        for filename in files_to_download:
            try:
                head = requests.head(
                    f"https://huggingface.co/{repo_id}/resolve/{revision or 'main'}/{filename}",
                    timeout=(15, 30),
                    allow_redirects=True,
                )
                size = int(head.headers.get("content-length", 0) or 0)
            except Exception:
                size = 0
            file_sizes[filename] = size
            total_bytes += size

        bytes_downloaded = 0

        try:
            for idx, filename in enumerate(files_to_download):
                if ev.is_set():
                    self.logger.warning(f"Download cancelado antes do arquivo {filename}")
                    if atomic:
                        self._cleanup_temp(f"custom:{repo_id}")
                    return {
                        "ok": False,
                        "error": "Download cancelado pelo usuário.",
                        "cancelled": True,
                        "source_integrity_verified": False,
                    }

                try:
                    file_url = f"https://huggingface.co/{repo_id}/resolve/{revision or 'main'}/{filename}"
                    # timeout=(conexão, leitura): arquivos de peso podem ter
                    # vários GB e uma leitura de 60s é curta em conexões lentas.
                    file_resp = requests.get(
                        file_url, stream=True, timeout=(30, 600)
                    )
                    if file_resp.status_code != 200:
                        if atomic:
                            self._cleanup_temp(f"custom:{repo_id}")
                        return {
                            "ok": False,
                            "error": f"Falha ao baixar arquivo '{filename}': HTTP {file_resp.status_code}",
                            "source_integrity_verified": False,
                        }

                    out_path = download_dir / filename
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(out_path, "wb") as f:
                        for chunk in file_resp.iter_content(chunk_size=8192):
                            if ev.is_set():
                                self.logger.warning(f"Download cancelado durante arquivo {filename}")
                                if atomic:
                                    self._cleanup_temp(f"custom:{repo_id}")
                                return {
                                    "ok": False,
                                    "error": "Download cancelado pelo usuário.",
                                    "cancelled": True,
                                    "source_integrity_verified": False,
                                }
                            if chunk:
                                f.write(chunk)
                                bytes_downloaded += len(chunk)
                                if progress_callback and total_bytes > 0:
                                    try:
                                        progress_callback(bytes_downloaded, total_bytes)
                                    except Exception:
                                        pass
                except Exception as exc:
                    self.logger.error(f"Falha ao baixar arquivo {filename}: {exc}")
                    if atomic:
                        self._cleanup_temp(f"custom:{repo_id}")
                    return {
                        "ok": False,
                        "error": f"Falha ao baixar arquivo '{filename}': {exc}",
                        "source_integrity_verified": False,
                    }

                if ev.is_set():
                    self.logger.warning(f"Download cancelado após o arquivo {filename}")
                    if atomic:
                        self._cleanup_temp(f"custom:{repo_id}")
                    return {
                        "ok": False,
                        "error": "Download cancelado pelo usuário.",
                        "cancelled": True,
                        "source_integrity_verified": False,
                    }

        except InterruptedError:
            if atomic:
                self._cleanup_temp(f"custom:{repo_id}")
            return {
                "ok": False,
                "error": "Download cancelado pelo usuário.",
                "cancelled": True,
                "source_integrity_verified": False,
            }
        except Exception as exc:
            self.logger.error(f"Falha ao baixar modelo custom {repo_id}: {exc}")
            if atomic:
                self._cleanup_temp(f"custom:{repo_id}")
            return {"ok": False, "error": str(exc), "source_integrity_verified": False}
        finally:
            self._cancel_flags.pop(f"custom:{repo_id}", None)
            self._download_progress.pop(f"custom:{repo_id}", None)

        # Valida integridade dos arquivos originais (source integrity)
        if expected_hashes is not None:
            source_validation = self.validate_source_integrity(
                str(download_dir),
                expected_hashes=expected_hashes,
            )
            source_integrity_verified = source_validation.get("source_integrity_verified", False)
            if not source_validation["ok"]:
                if atomic:
                    self._cleanup_temp(f"custom:{repo_id}")
                return {
                    "ok": False,
                    "error": source_validation["error"],
                    "source_integrity_verified": source_integrity_verified,
                }
        else:
            source_integrity_verified = False

        # Resolve commit hash da revisão baixada
        commit_hash = None
        try:
            resp = requests.get(
                f"https://huggingface.co/api/models/{repo_id}",
                params={"revision": revision or "main"},
                timeout=30,
            )
            if resp.status_code == 200:
                data = resp.json()
                commit_hash = data.get("sha") or data.get("commit_hash")
        except Exception:
            pass

        return {
            "ok": True,
            "error": None,
            "temp_path": str(download_dir),
            "atomic": atomic,
            "revision": revision,
            "commit_hash": commit_hash,
            "already_installed": False,
            "source_integrity_verified": source_integrity_verified,
        }

    def install_custom_hf_model(
        self,
        repo_id: str,
        target_path: str,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        allow_patterns: Optional[List[str]] = None,
        revision: Optional[str] = None,
        expected_hashes: Optional[Dict[str, str]] = None,
        force: bool = False,
        status_callback: Optional[Callable[[str], None]] = None,
        allow_incompatible: bool = False,
    ) -> Dict:
        """
        Instala um modelo de um repo_id arbitrário do Hugging Face com fluxo
        completo: download → conversão → validação → registro no custom_models.json.

        Não faz download automático; só executa quando o usuário solicita.
        Com force=True (Atualizar modelo), baixa novamente a revisão mais
        recente e substitui a instalação existente com backup/rollback.
        Com allow_incompatible=True, não bloqueia repositórios cujo formato
        não é conversível (ex.: GGUF); apenas avisa e prossegue por conta do usuário.
        """
        repo_id = (self.resolve_custom_repo_id(repo_id) or repo_id or "").strip()
        if not repo_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*", repo_id):
            return {
                "ok": False,
                "error": f"repo_id inválido: {repo_id}. Use o formato 'autor/modelo' ou uma URL do Hugging Face.",
            }

        final_dir = Path(target_path)
        final_dir.mkdir(parents=True, exist_ok=True)

        # Se já existe instalação válida neste caminho, não reinstala
        # (exceto com force=True, usado por "Atualizar modelo").
        if not force and final_dir.exists() and (final_dir / "model.bin").exists():
            existing_validation = self.validate_model(str(final_dir))
            if existing_validation["ok"]:
                self._load_custom_models()
                self._custom_models[self._custom_key(repo_id)] = {
                    "repo_id": repo_id,
                    "local_path": str(final_dir),
                    "installed": True,
                    "commit_hash": None,
                    "revision": revision,
                    "installed_at": time.time(),
                }
                self._save_custom_models()
                return {
                    "ok": True,
                    "error": None,
                    "model_path": str(final_dir),
                    "already_installed": True,
                    "commit_hash": None,
                    "source_integrity_verified": bool(expected_hashes),
                    "converted_model_validated": True,
                }

        # Preflight: verifica repositórios sem arquivos conversíveis
        # (ex.: repositórios GGUF/llama.cpp ou só .safetensors). Quando
        # allow_incompatible=True o usuário autorizou o download mesmo assim.
        preflight = self._preflight_custom_repo(
            repo_id,
            revision=revision,
            allow_patterns=allow_patterns,
            status_callback=status_callback,
            allow_incompatible=allow_incompatible,
        )
        if not preflight.get("ok"):
            return {
                "ok": False,
                "incompatible": preflight.get("incompatible", False),
                "error": preflight.get("error"),
                "source_integrity_verified": False,
            }
        if preflight.get("incompatible"):
            self.logger.warning(
                f"Instalando repositório incompatível (permitido pelo usuário): {repo_id}"
            )
            self._emit_status(
                status_callback,
                preflight.get("warning") or "Atenção: formato pode não ser compatível.",
            )

        safe_repo = re.sub(
            r"[^A-Za-z0-9._-]+", "_", repo_id.replace("/", "_").replace("\\", "_")
        )
        staging_dir = Path(
            tempfile.mkdtemp(
                prefix=f"translatevn_stage_custom_{safe_repo}_", dir=str(final_dir.parent)
            )
        )

        # Busca hashes esperados da fonte confiável (se disponível)
        if expected_hashes is None:
            self._emit_status(
                status_callback, "Verificando integridade dos arquivos no Hugging Face..."
            )
            expected_hashes = self.fetch_expected_hashes(repo_id, revision=revision)
        source_integrity_verified = expected_hashes is not None

        self._emit_status(status_callback, "Baixando arquivos do modelo...")

        try:
            # 1. Download para diretório de trabalho
            dl_result = self.download_custom_hf_model(
                repo_id,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
                target_dir_override=None,
                allow_patterns=allow_patterns,
                revision=revision,
                expected_hashes=expected_hashes,
            )
            if not dl_result["ok"]:
                return dl_result

            temp_dl_dir = dl_result["temp_path"]
            commit_hash = dl_result.get("commit_hash")
            source_integrity_verified = dl_result.get(
                "source_integrity_verified", source_integrity_verified
            )

            # Garante que o diretório de origem tenha o arquivo SentencePiece
            # ANTES de chamar o conversor (mesmo motivo acima).
            if not (
                list(Path(temp_dl_dir).glob("*.model"))
                + list(Path(temp_dl_dir).glob("**/*.model"))
            ):
                self.ensure_tokenizer_files(repo_id, temp_dl_dir)

            # 2. Conversão PyTorch → CTranslate2 INT8
            self._emit_status(
                status_callback,
                "Convertendo modelo para CTranslate2 (pode demorar alguns minutos)...",
            )
            conv_result = self.convert_to_ct2(
                f"custom:{repo_id}",
                source_dir=str(temp_dl_dir),
                cancel_event=cancel_event,
                work_dir=str(final_dir.parent),
            )
            if conv_result["ok"]:
                self.copy_tokenizer_files(temp_dl_dir, conv_result["temp_conversion_dir"])
            if not conv_result["ok"]:
                return conv_result

            temp_conv_dir = Path(conv_result["temp_conversion_dir"])

            # 3. Validação estrutural do modelo convertido
            self._emit_status(status_callback, "Validando e finalizando o modelo...")
            validation = self.validate_model(str(temp_conv_dir))
            if not validation["ok"]:
                return {
                    "ok": False,
                    "error": f"Modelo convertido não passou na validação estrutural: {validation['error']}",
                    "source_integrity_verified": source_integrity_verified,
                    "converted_model_validated": False,
                }

            # 4. Backup da instalação anterior (se existir e for inválida)
            backup_dir = self._backup_existing_installation(final_dir, f"custom:{repo_id}")

            try:
                # 5. Promoção atômica para o destino final
                if final_dir.exists():
                    try:
                        shutil.rmtree(final_dir, ignore_errors=True)
                    except Exception as exc:
                        if backup_dir:
                            self._rollback_from_backup(f"custom:{repo_id}", final_dir)
                        return {
                            "ok": False,
                            "error": f"Não foi possível limpar destino final {final_dir}: {exc}",
                            "source_integrity_verified": source_integrity_verified,
                            "converted_model_validated": False,
                        }

                self._atomic_replace(temp_conv_dir, final_dir)

            except Exception as exc:
                if backup_dir:
                    self._rollback_from_backup(f"custom:{repo_id}", final_dir)
                return {
                    "ok": False,
                    "error": f"Falha ao promover modelo para destino final: {exc}",
                    "source_integrity_verified": source_integrity_verified,
                    "converted_model_validated": False,
                    "authenticity_verified": source_integrity_verified,
                }

            # 6. Limpa backup
            self._cleanup_backup(f"custom:{repo_id}")

            # 7. Registra no custom_models.json
            self._load_custom_models()
            self._custom_models[self._custom_key(repo_id)] = {
                "repo_id": repo_id,
                "local_path": str(final_dir),
                "installed": True,
                "commit_hash": commit_hash,
                "revision": revision,
                "installed_at": time.time(),
            }
            self._save_custom_models()

            return {
                "ok": True,
                "error": None,
                "model_path": str(final_dir),
                "already_installed": False,
                "commit_hash": commit_hash,
                "validation": validation,
                "source_integrity_verified": source_integrity_verified,
                "converted_model_validated": True,
                "authenticity_verified": source_integrity_verified,
            }

        finally:
            self._cleanup_temp(f"custom:{repo_id}")
            self._cleanup_conversion_temp(f"custom:{repo_id}")
            if staging_dir.exists():
                try:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                except Exception:
                    pass

    def remove_custom_model(self, repo_id: str) -> Dict:
        """Remove um modelo custom instalado do disco."""
        repo_id = self.resolve_custom_repo_id(repo_id) or repo_id
        self._load_custom_models()
        key = self._custom_key(repo_id)
        entry = self._custom_models.get(key)
        if not entry:
            return {"ok": False, "error": "Modelo custom não encontrado no registro."}
        path = Path(entry.get("local_path", ""))
        if not path.exists():
            self._custom_models.pop(key, None)
            self._save_custom_models()
            return {"ok": False, "error": "Modelo custom não instalado no disco."}
        try:
            shutil.rmtree(path)
            self._custom_models.pop(key, None)
            self._save_custom_models()
            return {"ok": True, "error": None}
        except Exception as exc:
            self.logger.error(f"Falha ao remover modelo custom {repo_id}: {exc}")
            return {"ok": False, "error": str(exc)}


__all__ = ["AIModelManager", "ModelEntry"]
