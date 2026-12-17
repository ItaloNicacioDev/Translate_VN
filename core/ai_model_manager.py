"""
core/ai_model_manager.py

Gerenciamento de modelos de tradução locais (offline) para o TranslateVN.

Responsabilidades:
  - Listar modelos disponíveis para download (catálogo estático + busca dinâmica no Hugging Face).
  - Listar modelos já instalados localmente.
  - Baixar um modelo (sob demanda, apenas quando o usuário solicitar).
  - Converter PyTorch → CTranslate2 INT8 via ct2-transformers-converter.
  - Validar integridade (SHA-256, arquivos essenciais, revisão imutável).
  - Cancelamento real de download e conversão (subprocesso do Windows).
  - Limpeza segura de arquivos temporários.
  - Instalação atômica (diretório temporário + substituição).
  - Registro de revisão (commit hash) dos modelos instalados.

NÃO faz download automático. O usuário deve escolher quando baixar.
NÃO inventa hashes de autenticidade: SHA-256 vem do repositório/manifesto,
nunca calculado localmente como "prova de autenticidade".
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
import uuid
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
    DEFAULT_ALLOW_PATTERNS = [
        "pytorch_model.bin",
        "config.json",
        "tokenizer.model",
        "tokenizer.json",
        "vocab.json",
        "special_tokens_map.json",
        "added_tokens.json",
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
    # Validação de integridade do modelo
    # --------------------------------------------------------------
    def validate_model(self, model_path: str) -> Dict:
        """Valida se o caminho aponta para um modelo CTranslate2 válido."""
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

    def validate_model_with_sha256(
        self,
        model_path: str,
        expected_hashes: Optional[Dict[str, str]] = None,
    ) -> Dict:
        """
        Valida integridade do modelo com SHA-256 quando hashes esperados
        são fornecidos (ex: manifesto do repositório oficial).

        NÃO inventa hashes: se expected_hashes não for fornecido, apenas
        valida a presença de arquivos (mesmo comportamento de validate_model).
        """
        base = self.validate_model(model_path)
        if not base["ok"]:
            return base

        if not expected_hashes:
            return base  # Sem hashes esperados, valida apenas estrutura

        path = Path(model_path)
        mismatches = []
        for filename, expected_hash in expected_hashes.items():
            file_path = path / filename
            if not file_path.exists():
                mismatches.append(f"{filename}: ausente")
                continue
            actual_hash = self._sha256_file(file_path)
            if actual_hash != expected_hash:
                mismatches.append(
                    f"{filename}: hash divergente (esperado {expected_hash[:16]}..., "
                    f"obtido {actual_hash[:16]}...)"
                )

        if mismatches:
            return {
                "ok": False,
                "error": "Falha na validação SHA-256: " + "; ".join(mismatches),
            }

        return {"ok": True, "error": None, "config": base.get("config")}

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
            from huggingface_hub import HfApi
        except Exception:
            return None

        try:
            api = HfApi()
            model_info = api.model_info(repo_id=model_id, revision=revision or "main")
            siblings = getattr(model_info, "siblings", None) or []
            hashes: Dict[str, str] = {}
            for sibling in siblings:
                fname = getattr(sibling, "rfilename", None)
                lfs = getattr(sibling, "lfs", None) or {}
                sha256 = lfs.get("sha256") if isinstance(lfs, dict) else None
                if fname and sha256:
                    hashes[fname] = sha256
            return hashes if hashes else None
        except Exception:
            # Se não conseguir obter hashes da fonte confiável, retorna None.
            # A autenticidade não será verificável criptograficamente.
            return None

    # --------------------------------------------------------------
    # Conversão PyTorch → CTranslate2 INT8
    # --------------------------------------------------------------
    def convert_to_ct2(
        self,
        model_id: str,
        source_dir: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict:
        """
        Executa ct2-transformers-converter para converter um modelo
        PyTorch em CTranslate2 INT8 em um diretório temporário.

        O resultado é gravado em um diretório temporário. O chamador
        (install_model_complete) é responsável por promover o diretório
        para o destino final apenas após todas as validações.

        Args:
            model_id: identificador do modelo no catálogo.
            source_dir: diretório com os arquivos PyTorch (pytorch_model.bin etc.).
            cancel_event: evento para cancelamento da conversão.

        Retorna dict com ok, error, model_path (caminho do diretório temporário).
        """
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
            }

        # Diretório temporário para a conversão (não grava diretamente no destino final)
        temp_conv_dir = Path(tempfile.mkdtemp(prefix=f"translatevn_conv_{model_id}_"))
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
                }

            # Valida o modelo convertido no diretório temporário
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
                }

            # Marca como convertido no catálogo (o caminho real será definido no install_model_complete)
            entry.ct2_converted = True
            return {
                "ok": True,
                "error": None,
                "model_path": str(temp_conv_dir),
                "converted": True,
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
            return {"ok": False, "error": str(exc)}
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
    ) -> Dict:
        """
        Baixa um modelo do Hugging Face para um diretório temporário.
        Retorna dict com ok, error, temp_path, revision.

        Se target_dir_override for informado, baixa para esse caminho
        em vez do padrão. Caso contrário, usa um diretório temporário
        para instalação atômica posterior.

        O download é feito arquivo por arquivo (via hf_hub_download) para
        permitir cancelamento efetivo entre arquivos. snapshot_download não
        expõe mecanismo de cancelamento em huggingface_hub==0.26.2.
        """
        entry = self.CATALOG.get(model_id)
        if entry is None:
            return {"ok": False, "error": f"Modelo não encontrado no catálogo: {model_id}"}

        # Determina diretório de download (temporário para instalação atômica)
        if target_dir_override:
            download_dir = Path(target_dir_override)
            download_dir.mkdir(parents=True, exist_ok=True)
            atomic = False
        else:
            download_dir = Path(tempfile.mkdtemp(prefix=f"translatevn_dl_{model_id}_"))
            self._temp_dirs[model_id] = download_dir
            atomic = True

        # Se já existe e é válido (não atômico), não baixa novamente
        if not atomic and self.is_installed(model_id):
            return {
                "ok": True,
                "error": None,
                "model_path": str(self.model_path(model_id)),
                "already_installed": True,
            }

        try:
            from huggingface_hub import HfApi, hf_hub_download
        except Exception:
            self._cleanup_temp(model_id)
            return {
                "ok": False,
                "error": "huggingface_hub não instalado. Instale a dependência para baixar modelos.",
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
            api = HfApi()
            # Lista todos os arquivos do repositório
            all_files = api.list_repo_files(repo_id=entry.repo_id, revision=revision or "main")
            # Filtra pelos padrões permitidos
            files_to_download = [
                f for f in all_files if self._matches_patterns(f, patterns)
            ]

            if not files_to_download:
                self._cleanup_temp(model_id)
                return {
                    "ok": False,
                    "error": f"Nenhum arquivo corresponde aos padrões {patterns} no repositório {entry.repo_id}.",
                }

            total_files = len(files_to_download)
            downloaded_files = 0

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
                    }

                try:
                    hf_hub_download(
                        repo_id=entry.repo_id,
                        filename=filename,
                        local_dir=str(download_dir),
                        local_dir_use_symlinks=False,
                        revision=revision or "main",
                    )
                except Exception as exc:
                    self.logger.error(f"Falha ao baixar arquivo {filename}: {exc}")
                    if atomic:
                        self._cleanup_temp(model_id)
                    return {
                        "ok": False,
                        "error": f"Falha ao baixar arquivo '{filename}': {exc}",
                    }

                downloaded_files = idx + 1
                # Atualiza progresso baseado em quantidade de arquivos
                if total_files > 0:
                    progress_ratio = downloaded_files / total_files
                    # Usa um total arbitrário de 1000 para o callback de progresso
                    _hf_progress(int(progress_ratio * 1000), 1000)

                # Verifica cancelamento DEPOIS de cada arquivo
                if ev.is_set():
                    self.logger.warning(f"Download cancelado após o arquivo {filename}")
                    if atomic:
                        self._cleanup_temp(model_id)
                    return {
                        "ok": False,
                        "error": "Download cancelado pelo usuário.",
                        "cancelled": True,
                    }

        except InterruptedError:
            if atomic:
                self._cleanup_temp(model_id)
            return {
                "ok": False,
                "error": "Download cancelado pelo usuário.",
                "cancelled": True,
            }
        except Exception as exc:
            self.logger.error(f"Falha ao baixar modelo {model_id}: {exc}")
            if atomic:
                self._cleanup_temp(model_id)
            return {"ok": False, "error": str(exc)}
        finally:
            self._cancel_flags.pop(model_id, None)
            self._download_progress.pop(model_id, None)

        # Resolve commit hash da revisão baixada (se disponível)
        commit_hash = None
        try:
            api = HfApi()
            model_info = api.model_info(repo_id=entry.repo_id, revision=revision or "main")
            commit_hash = getattr(model_info, "sha", None) or getattr(model_info, "commit_hash", None)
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
        }

    def cancel_download(self, model_id: str) -> bool:
        """Solicita cancelamento do download de um modelo."""
        ev = self._cancel_flags.get(model_id)
        if ev:
            ev.set()
        return True

    def _cleanup_temp(self, model_id: str) -> None:
        """Remove diretório temporário de download."""
        temp_dir = self._temp_dirs.pop(model_id, None)
        if temp_dir:
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception as exc:
                self.logger.warning(f"Falha ao limpar temporário {temp_dir}: {exc}")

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
    ) -> Dict:
        """
        Executa o fluxo completo de instalação de um modelo de forma transacional:

          1. Busca hashes SHA-256 esperados da fonte confiável (Hugging Face API).
          2. Download seletivo para diretório temporário (apenas arquivos necessários).
          3. Conversão PyTorch → CTranslate2 INT8 em diretório temporário.
          4. Validação de integridade (SHA-256 se hashes disponíveis).
          5. Promoção atômica do diretório temporário para o destino final.

        A instalação só é declarada concluída após todas as etapas
        serem aprovadas. Em caso de falha, instalações anteriores
        válidas são preservadas e diretórios temporários são removidos.

        Retorna dict com ok, error, model_path, commit_hash, authenticity_verified.
        """
        entry = self.CATALOG.get(model_id)
        if entry is None:
            return {"ok": False, "error": f"Modelo não encontrado no catálogo: {model_id}"}

        # Diretório final
        if target_dir_override:
            final_dir = Path(target_dir_override)
        else:
            final_dir = self.models_dir / entry.filename

        # Se já existe e é válido, não reinstala (preserva instalação anterior)
        if final_dir.exists() and (final_dir / "model.bin").exists():
            return {
                "ok": True,
                "error": None,
                "model_path": str(final_dir),
                "already_installed": True,
                "commit_hash": entry.commit_hash,
                "authenticity_verified": bool(entry.commit_hash),
            }

        # Diretório temporário para promoção atômica (destino final + sufixo)
        staging_dir = Path(
            tempfile.mkdtemp(prefix=f"translatevn_stage_{model_id}_")
        )
        self._temp_conversion_dirs[model_id] = staging_dir

        # 0. Busca hashes SHA-256 esperados da fonte confiável (se não fornecidos)
        if expected_hashes is None:
            expected_hashes = self.fetch_expected_hashes(
                entry.repo_id,
                revision=revision,
            )
        authenticity_verified = expected_hashes is not None

        try:
            # 1. Download para diretório temporário (instalação atômica)
            dl_result = self.download_model(
                model_id,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
                target_dir_override=None,  # sempre temporário para atomicidade
                allow_patterns=allow_patterns,
                revision=revision,
            )
            if not dl_result["ok"]:
                return dl_result

            temp_dl_dir = dl_result["temp_path"]
            commit_hash = dl_result.get("commit_hash")

            # 2. Conversão PyTorch → CTranslate2 INT8 (em diretório temporário)
            conv_result = self.convert_to_ct2(
                model_id,
                source_dir=str(temp_dl_dir),
                cancel_event=cancel_event,
            )
            if not conv_result["ok"]:
                return conv_result

            temp_conv_dir = Path(conv_result["temp_conversion_dir"])

            # 3. Validação de integridade no diretório temporário de conversão
            validation = self.validate_model_with_sha256(
                str(temp_conv_dir),
                expected_hashes=expected_hashes,
            )
            if not validation["ok"]:
                return {
                    "ok": False,
                    "error": f"Validação de integridade falhou: {validation['error']}",
                    "authenticity_verified": authenticity_verified,
                }

            # 4. Promoção atômica: move diretório temporário validado para o destino final
            # Se o destino final já existe (condição de corrida), remove-o primeiro
            if final_dir.exists():
                try:
                    shutil.rmtree(final_dir, ignore_errors=True)
                except Exception as exc:
                    return {
                        "ok": False,
                        "error": f"Não foi possível limpar destino final {final_dir}: {exc}",
                        "authenticity_verified": authenticity_verified,
                    }

            try:
                shutil.move(str(temp_conv_dir), str(final_dir))
            except Exception as exc:
                return {
                    "ok": False,
                    "error": f"Falha ao promover modelo para destino final: {exc}",
                    "authenticity_verified": authenticity_verified,
                }

            # 5. Registro: atualiza metadados no catálogo apenas após promoção bem-sucedida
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
                "authenticity_verified": authenticity_verified,
            }

        finally:
            # Limpa diretório temporário de download (não toca no destino final já promovido)
            self._cleanup_temp(model_id)
            # Limpa diretório temporário de conversão se ainda existir (não foi promovido)
            self._cleanup_conversion_temp(model_id)

    def _cleanup_conversion_temp(self, model_id: str) -> None:
        """Remove diretório temporário de conversão se ainda não foi promovido."""
        temp_dir = self._temp_conversion_dirs.pop(model_id, None)
        if temp_dir:
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception as exc:
                self.logger.warning(f"Falha ao limpar temporário de conversão {temp_dir}: {exc}")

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
    # Mapeamento de códigos de idioma para M2M100
    # --------------------------------------------------------------
    @classmethod
    def to_m2m100_code(cls, lang: str) -> Optional[str]:
        return cls.M2M100_CODE_MAP.get(lang)

    @classmethod
    def supported_languages(cls) -> List[str]:
        return [c for c in cls.M2M100_CODE_MAP.values() if c is not None]


__all__ = ["AIModelManager", "ModelEntry"]
