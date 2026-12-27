"""
core/ai_local.py

Motor de tradução por IA local (offline) para o TranslateVN.

Implementa TranslationEngine usando:
  - CTranslate2 como runtime de inferência (licença MIT).
  - Modelo M2M100 418M quantizado INT8 (licença MIT, 100 idiomas).
  - CPU por padrão; GPU (CUDA) opcional e nunca obrigatória.
  - Carregamento sob demanda (load/unload) para controlar RAM.
  - Processamento em lotes pequenos com tamanho configurável.
  - Proteção Ren'Py compartilhada (tags, placeholders, aspas escapadas).

Limite absoluto de RAM: 2 GB para todo o processo de tradução
(modelo + tokenizer + runtime + buffers + lotes).

NÃO faz download automático de modelos. O usuário escolhe quando
baixar e instalar cada modelo via AIModelManager.
"""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import List, Tuple, Optional, Dict, Any

from core.translation_interface import TranslationEngine
from core.ai_model_manager import AIModelManager
from core.logger import Logger


# Variáveis de ambiente que controlam o CTranslate2.
# Força CPU por padrão; o usuário pode optar por CUDA via config.
DEFAULT_DEVICE = "cpu"
DEFAULT_COMPUTE_TYPE = "int8"
DEFAULT_BATCH_SIZE = 32
MIN_BATCH_SIZE = 32
MAX_BATCH_SIZE = 64

# Os parâmetros exigidos pelo harness de progresso da GUI
# (MAX_RETRY_ROUNDS, MAX_WORKERS, BATCH_SIZE, etc.) são atributos
# de classe definidos em TranslationEngine (core/translation_interface.py),
# para que todos os motores sejam intercambiáveis no mesmo harness.

# Limite absoluto de RAM (bytes) para o motor local.
# 2 GB = 2 * 1024**3
RAM_LIMIT_BYTES = 2 * 1024 ** 3

# Idiomas prioritários para validação (conforme requisito do briefing).
PRIORITY_PAIRS = [
    ("ja", "pt"),   # japonês → português
    ("en", "pt"),   # inglês → português
    ("zh", "pt"),   # chinês → português
    ("pt", "ja"),
    ("pt", "en"),
    ("pt", "zh"),
]


class LocalAIEngine(TranslationEngine):
    """
    Motor de tradução local offline com M2M100 + CTranslate2.

    Características:
      - engine_id = "local"
      - Funciona completamente offline após o modelo estar instalado.
      - Suporta 100 idiomas (M2M100).
      - Detecção automática de idioma de origem (via langdetect, se
        disponível; caso contrário, o usuário deve especificar).
      - Carregamento sob demanda: load() carrega o modelo, unload()
        libera a RAM.
      - Batch configurável para controlar consumo de memória.
    """

    engine_id = "local"
    engine_label = "IA Local (Offline)"
    needs_config = True  # requer modelo instalado e selecionado

    # Parâmetros exigidos pelo harness de progresso da GUI
    # (_translate_with_progress em gui_api.py). Definidos explicitamente
    # aqui para garantir que existam na instância mesmo que a herança de
    # TranslationEngine não os exponha como esperado.
    MAX_RETRY_ROUNDS: int = 1
    RETRY_BACKOFF_SECONDS: List[float] = [2, 5, 15, 30]

    # Inferência em lote nativa via CTranslate2: o harness da GUI chama
    # translate_list() em vez de uma chamada por linha.
    supports_batched_translation = True
    MAX_WORKERS = 1
    REQUEST_DELAY_SECONDS = 0.0
    BATCH_SIZE = 32
    BATCH_PAUSE_SECONDS = 0.0
    config_fields = [
        "model_id",
        "device",
        "compute_type",
        "batch_size",
        "source_language",
        "target_language",
    ]

    def __init__(self, models_dir: Optional[str] = None):
        self.logger = Logger()
        # Quando o usuário definiu uma pasta de cache de tradução, o modelo
        # local (download, conversão CT2 e arquivos do modelo) fica nela,
        # evitando poluir o disco C:\.
        self.model_manager = (
            AIModelManager(models_dir=models_dir) if models_dir else AIModelManager()
        )

        # Estado do motor
        self._model = None              # instância ctranslate2.Translator
        self._tokenizer = None          # tokenizer (sentencepiece ou similar)
        self._model_id: Optional[str] = None
        self._device: str = DEFAULT_DEVICE
        self._compute_type: str = DEFAULT_COMPUTE_TYPE
        self._batch_size: int = DEFAULT_BATCH_SIZE
        self._lock = threading.RLock()  # protege carga/descarga e inferência
        self._loaded = False
        self._load_error: Optional[str] = None

        # Idiomas
        self._source_language: str = "auto"
        self._target_language: str = "pt"

        # Controle de ativação persistente (habilitado/desabilitado pelo usuário)
        self._enabled: bool = False

        # Caminho customizado do modelo (escolhido pelo usuário, qualquer disco)
        self._custom_model_path: Optional[str] = None

        # Estatísticas rápidas (para diagnóstico / UI)
        self.stats: Dict[str, Any] = {
            "load_time_seconds": 0.0,
            "ram_peak_mb": 0.0,
            "translations_count": 0,
            "last_error": None,
        }

    # --------------------------------------------------------------
    # Configuração de idiomas
    # --------------------------------------------------------------
    def set_source_language(self, language: str) -> None:
        self._source_language = language
        self.logger.info(f"IA Local: idioma de origem = {language}")

    def set_target_language(self, language: str) -> None:
        self._target_language = language
        self.logger.info(f"IA Local: idioma de destino = {language}")

    # --------------------------------------------------------------
    # Detecção de idioma
    # --------------------------------------------------------------
    def detect_language(self, text: str) -> str:
        """
        Detecta o idioma de origem offline.
        Tenta langdetect primeiro; se não disponível, retorna "unknown"
        (o caller deve então usar o idioma configurado no projeto).
        """
        if not text or not text.strip():
            return "unknown"
        try:
            from langdetect import detect  # type: ignore
            lang = detect(text)
            # Mapeia para código suportado pelo M2M100, se possível
            m2m_code = AIModelManager.to_m2m100_code(lang)
            return m2m_code or lang
        except Exception:
            # Sem langdetect instalado: usa heurística de script (CJK) e
            # devolve unknown apenas se não houver indício confiável.
            return self._guess_language_from_script(text) or "unknown"

    # --------------------------------------------------------------
    # Ciclo de vida do modelo
    # --------------------------------------------------------------
    def is_ready(self) -> bool:
        with self._lock:
            return self._enabled and self._loaded and self._model is not None

    # --------------------------------------------------------------
    # Controle de ativação (habilitado/desabilitado pelo usuário)
    # --------------------------------------------------------------
    def is_enabled(self) -> bool:
        """Retorna se a IA Local está habilitada pelo usuário."""
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        """Habilita ou desabilita a IA Local."""
        self._enabled = bool(enabled)
        # Se desabilitando, libera o modelo da RAM quando seguro
        if not self._enabled:
            self.unload()
        self.logger.info(
            f"IA Local: {'habilitada' if self._enabled else 'desabilitada'} pelo usuário."
        )

    # --------------------------------------------------------------
    # Caminho customizado do modelo (qualquer disco)
    # --------------------------------------------------------------
    def set_custom_model_path(self, path: Optional[str]) -> None:
        """Define o caminho customizado da pasta do modelo."""
        self._custom_model_path = path
        self.logger.info(
            f"IA Local: caminho customizado do modelo = {path or 'padrão'}"
        )

    def get_custom_model_path(self) -> Optional[str]:
        """Retorna o caminho customizado do modelo."""
        return self._custom_model_path

    def is_installed_custom(self) -> bool:
        """Verifica se o modelo está instalado no caminho customizado."""
        if self._custom_model_path:
            return self.model_manager.is_installed_custom(self._custom_model_path)
        return self.model_manager.is_installed(
            self._model_id or "m2m100_418m_int8"
        )

    def get_model_path(self) -> Optional[Path]:
        """Retorna o caminho válido do modelo (customizado ou padrão)."""
        if self._custom_model_path:
            return self.model_manager.model_path_custom(self._custom_model_path)
        return self.model_manager.model_path(
            self._model_id or "m2m100_418m_int8"
        )

    def load(self) -> bool:
        """
        Carrega o modelo CTranslate2 sob demanda.
        Retorna True se carregou com sucesso.
        """
        if not self._enabled:
            self._load_error = "IA Local está desabilitada pelo usuário."
            self.logger.warning(self._load_error)
            return False

        with self._lock:
            if self._loaded and self._model is not None:
                return True

            model_path = self.get_model_path()
            if model_path is None:
                model_id = self._model_id or "m2m100_418m_int8"
                self._load_error = (
                    f"Modelo '{model_id}' não encontrado. "
                    "Instale o modelo primeiro ou informe um caminho válido."
                )
                self.logger.error(self._load_error)
                return False

            try:
                import ctranslate2  # type: ignore
            except Exception as exc:
                self._load_error = (
                    "ctranslate2 não instalado. "
                    "Instale a dependência para usar o motor local."
                )
                self.logger.error(f"{self._load_error} ({exc})")
                return False

            start = time.time()
            try:
                self._model = ctranslate2.Translator(
                    str(model_path),
                    device=self._device,
                    compute_type=self._compute_type,
                )
                self._loaded = True
                self._load_error = None
                self.stats["load_time_seconds"] = round(time.time() - start, 2)
                self.logger.info(
                    f"IA Local: modelo carregado em "
                    f"{self.stats['load_time_seconds']}s "
                    f"(device={self._device}, compute={self._compute_type})"
                )
                return True
            except Exception as exc:
                self._load_error = f"Falha ao carregar modelo CT2: {exc}"
                self._model = None
                self._loaded = False
                self.logger.error(self._load_error)
                return False

    def unload(self) -> bool:
        """
        Libera o modelo da RAM.
        """
        with self._lock:
            self._model = None
            self._tokenizer = None
            self._loaded = False
            self._load_error = None
            # Sugere ao Python liberar memória (não garante devolução ao SO).
            import gc
            gc.collect()
            self.logger.info("IA Local: modelo descarregado da RAM.")
            return True

    # --------------------------------------------------------------
    # Tokenização / detokenização
    # --------------------------------------------------------------
    def _ensure_tokenizer(self):
        """
        Garante que um tokenizer esteja disponível.
        Tenta sentencepiece primeiro (arquivo .model na pasta do modelo),
        depois cai para tokenização por whitespace simples (fallback).
        """
        if self._tokenizer is not None:
            return self._tokenizer

        model_path = self.get_model_path()
        if model_path is None:
            return None

        # Procura por arquivo SentencePiece. Modelos instalados antes da
        # correção do copy de tokenizer podem não ter o arquivo; nesse caso
        # buscamos apenas o tokenizer do repositório do catálogo.
        sp_model = list(model_path.glob("*.model")) + list(
            model_path.glob("**/*.model")
        )
        if not sp_model:
            entry = AIModelManager.CATALOG.get(
                self._model_id or "m2m100_418m_int8"
            )
            if entry is not None:
                sp_model_path = self.model_manager.ensure_tokenizer_files(
                    entry.repo_id, model_path
                )
                sp_model = [sp_model_path] if sp_model_path else []

        if sp_model:
            sp_model.sort(
                key=lambda p: 0 if p.name == "sentencepiece.bpe.model" else 1
            )
            try:
                import sentencepiece as spm  # type: ignore
                sp = spm.SentencePieceProcessor()
                sp.load(str(sp_model[0]))
                self._tokenizer = ("sentencepiece", sp)
                return self._tokenizer
            except Exception as exc:
                self.logger.warning(
                    f"sentencepiece não disponível para tokenizar: {exc}"
                )

        # Fallback: tokenização por whitespace (menos precisa, mas funciona)
        self._tokenizer = ("whitespace", None)
        return self._tokenizer

    def _tokenize(self, text: str) -> List[str]:
        tok = self._ensure_tokenizer()
        if tok is None:
            return [text]
        kind, sp = tok
        if kind == "sentencepiece":
            return sp.encode(text, out_type=str)
        # whitespace fallback
        return text.split()

    def _detokenize(self, tokens: List[str]) -> str:
        tok = self._ensure_tokenizer()
        if tok is None:
            return " ".join(tokens)
        kind, sp = tok
        # O M2M100 devolve o token de idioma alvo no início da hipótese.
        # Ele não faz parte do texto traduzido e precisa ser removido.
        # Filtra tokens completos do tipo __pt__ antes do decode.
        clean = [t for t in tokens if not re.fullmatch(r"__[A-Za-z_]+__", t)]
        # Também remove peças quebradas do token de idioma alvo que escapam
        # do filtro acima quando o sentencepiece divide __pt__ em partes
        # menores (ex.: "_", "_pt", "__").
        target = AIModelManager.to_m2m100_code(self._target_language) or ""
        broken_target_tokens = {"_", f"_{target}", f"__{target}__", target}
        if target:
            clean = [t for t in clean if t not in broken_target_tokens]
        if kind == "sentencepiece":
            decoded = sp.decode(clean)
        else:
            # Fallback whitespace: junta os tokens e depois limpa códigos
            # de idioma alvo soltos que aparecem como palavras separadas.
            decoded = " ".join(clean)
        # Limpeza pós-decode: remove tokens de idioma alvo soltos que podem
        # aparecer quando o sentencepiece divide __pt__ em peças menores.
        if target:
            # Remove tokens de idioma alvo soltos (com ou sem espaços)
            decoded = re.sub(
                rf"\b{re.escape(target)}\b(?:\s+\b{re.escape(target)}\b)*",
                "",
                decoded,
            ).strip()
            # Colapsa espaços múltiplos deixados pela remoção
            decoded = re.sub(r"\s+", " ", decoded).strip()
        return decoded

    @staticmethod
    def _m2m_lang_token(code: str) -> str:
        """Token de idioma usado pelo M2M100 no CT2 (ex.: pt -> __pt__)."""
        return f"__{code}__"

    @staticmethod
    def _guess_language_from_script(text: str) -> Optional[str]:
        """Heurística rápida para idiomas CJK quando langdetect não está instalado."""
        if re.search(r"[\u3040-\u30ff]", text):      # Hiragana/Katakana
            return "ja"
        if re.search(r"[\uac00-\ud7af]", text):      # Hangul
            return "ko"
        if re.search(r"[\u4e00-\u9fff]", text):      # Han (Chinese)
            return "zh"
        return None

    # --------------------------------------------------------------
    # Tradução unitária
    # --------------------------------------------------------------
    def translate(self, text: str) -> Tuple[str, bool]:
        if not text or not text.strip():
            return text, True

        if not self.is_ready():
            ok = self.load()
            if not ok:
                return text, False

        # 1. Protege estruturas Ren'Py
        protected_text, protected = self.protect_renpy(text)

        # 2. Determina código de origem/destino para o M2M100
        source = self._resolve_m2m_code(self._source_language, protected_text)
        target = AIModelManager.to_m2m100_code(self._target_language)
        if target is None:
            # Idioma de destino não suportado pelo M2M100
            return text, False

        try:
            pieces = self._tokenize(protected_text)
            if not pieces:
                return text, True

            # M2M100 exige o token de idioma de origem no início da sequência
            # e o token de idioma alvo como prefixo do decoder. No vocabulário
            # do CT2 esses tokens são "__ja__", "__pt__", etc.
            # O conversor CT2 marca add_source_eos=false: o tokenizer
            # SentencePiece não adiciona </s>, então fazemos isso aqui.
            tokens = [self._m2m_lang_token(source)] + pieces + ["</s>"]
            result = self._model.translate_batch(
                [tokens],
                batch_type="examples",
                max_batch_size=self._batch_size,
                target_prefix=[[self._m2m_lang_token(target)]],
            )[0]

            best = result.hypotheses[0]
            translated = self._detokenize(best)

            # 3. Restaura estruturas Ren'Py
            translated = self.restore_renpy(translated, protected)

            self.stats["translations_count"] += 1
            return translated, True

        except Exception as exc:
            self.stats["last_error"] = str(exc)
            self.logger.error(f"IA Local: erro na tradução: {exc}")
            return text, False

    # --------------------------------------------------------------
    # Tradução em lote
    # --------------------------------------------------------------
    def translate_list(
        self,
        texts: List[str],
    ) -> Tuple[List[Tuple[str, bool]], bool]:
        if not self.is_ready():
            ok = self.load()
            if not ok:
                return [(t, False) for t in texts], False

        target = AIModelManager.to_m2m100_code(self._target_language)
        if target is None:
            return [(t, False) for t in texts], False

        results: List[Tuple[str, bool]] = []
        interrupted = False

        # Processa em pequenos lotes para controlar RAM.
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start:start + self._batch_size]

            # Protege Ren'Py em todo o lote
            protected_batch = []
            protected_lists = []
            for t in batch:
                if not t or not t.strip():
                    protected_batch.append(t)
                    protected_lists.append([])
                else:
                    pt, pl = self.protect_renpy(t)
                    protected_batch.append(pt)
                    protected_lists.append(pl)

            # Tokeniza apenas linhas não vazias (adiciona token de idioma
            # de origem por linha). Mantemos o índice original para remontar
            # o resultado na ordem correta.
            token_batch = []
            valid_indices = []
            for i, t in enumerate(protected_batch):
                if not t or not t.strip():
                    continue
                source = self._resolve_m2m_code(self._source_language, t)
                pieces = self._tokenize(t)
                token_batch.append(
                    [self._m2m_lang_token(source)] + pieces + ["</s>"]
                )
                valid_indices.append(i)

            try:
                batch_results = (
                    self._model.translate_batch(
                        token_batch,
                        batch_type="examples",
                        max_batch_size=self._batch_size,
                        target_prefix=[
                            [self._m2m_lang_token(target)] for _ in token_batch
                        ],
                    )
                    if token_batch
                    else []
                )

                translated_by_index: Dict[int, Tuple[str, bool]] = {}
                for j, result in enumerate(batch_results):
                    i = valid_indices[j]
                    translated = self._detokenize(result.hypotheses[0])
                    translated = self.restore_renpy(translated, protected_lists[i])
                    translated_by_index[i] = (translated, True)
                    self.stats["translations_count"] += 1

                for i, original in enumerate(batch):
                    if i in translated_by_index:
                        results.append(translated_by_index[i])
                    else:
                        results.append((original, True))

            except Exception as exc:
                self.stats["last_error"] = str(exc)
                self.logger.error(f"IA Local: erro no lote: {exc}")
                # Em caso de falha no lote, marca todas como falha
                for t in batch:
                    results.append((t, False))

        return results, interrupted

    # --------------------------------------------------------------
    # Teste de conexão / disponibilidade
    # --------------------------------------------------------------
    def test_connection(self) -> Tuple[bool, Optional[str]]:
        if not self.is_installed():
            return False, (
                "Nenhum modelo local instalado. "
                "Use o gerenciador de modelos para instalar o M2M100."
            )
        ok = self.load()
        if not ok:
            return False, self._load_error or "Falha ao carregar modelo local."
        self.unload()
        return True, None

    def is_installed(self) -> bool:
        return self.model_manager.is_installed(
            self._model_id or "m2m100_418m_int8"
        )

    # --------------------------------------------------------------
    # Helpers
    # --------------------------------------------------------------
    def _resolve_m2m_code(self, lang: str, text: str) -> str:
        """
        Resolve o código de idioma de origem para o M2M100.
        Se for "auto", tenta detecção; se falhar, retorna "en" como
        fallback conservador (M2M100 não aceita "auto").
        """
        if lang == "auto" or not lang:
            detected = self.detect_language(text)
            code = AIModelManager.to_m2m100_code(detected)
            if code:
                return code
            guessed = self._guess_language_from_script(text)
            return AIModelManager.to_m2m100_code(guessed) or "en"
        code = AIModelManager.to_m2m100_code(lang)
        return code or "en"

    # --------------------------------------------------------------
    # Configuração (serialização)
    # --------------------------------------------------------------
    def get_config(self) -> Dict[str, Any]:
        return {
            "model_id": self._model_id or "m2m100_418m_int8",
            "device": self._device,
            "compute_type": self._compute_type,
            "batch_size": self._batch_size,
            "source_language": self._source_language,
            "target_language": self._target_language,
            "enabled": self._enabled,
            "custom_model_path": self._custom_model_path,
        }

    def set_config(self, config: Dict[str, Any]) -> None:
        self._model_id = config.get("model_id", "m2m100_418m_int8")
        self._device = config.get("device", DEFAULT_DEVICE)
        self._compute_type = config.get("compute_type", DEFAULT_COMPUTE_TYPE)
        self._batch_size = int(
            config.get("batch_size", DEFAULT_BATCH_SIZE)
        )
        # Lotes muito pequenos tornam a tradução local drasticamente mais
        # lenta (uma chamada CTranslate2 por poucas linhas). Mantemos um
        # mínimo seguro em CPU; o modelo INT8 de 418M cabe tranquilamente.
        if self._device == "cpu" and self._batch_size < MIN_BATCH_SIZE:
            self.logger.info(
                f"IA Local: batch_size {self._batch_size} elevado para "
                f"{MIN_BATCH_SIZE} para melhor desempenho em CPU."
            )
            self._batch_size = MIN_BATCH_SIZE
        # Limita batch para não estourar RAM
        if self._batch_size > MAX_BATCH_SIZE:
            self._batch_size = MAX_BATCH_SIZE
        self._source_language = config.get("source_language", "auto")
        self._target_language = config.get("target_language", "pt")
        self._enabled = bool(config.get("enabled", False))
        self._custom_model_path = config.get("custom_model_path")

    # --------------------------------------------------------------
    # Estatísticas / diagnóstico
    # --------------------------------------------------------------
    def get_stats(self) -> Dict[str, Any]:
        return dict(self.stats)

    # --------------------------------------------------------------
    # Interface TranslationEngine
    # --------------------------------------------------------------
    def get_supported_languages(self) -> List[str]:
        """Retorna idiomas suportados pelo M2M100."""
        return AIModelManager.supported_languages()


__all__ = ["LocalAIEngine", "PRIORITY_PAIRS"]
