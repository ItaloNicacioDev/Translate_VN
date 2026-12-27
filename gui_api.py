"""
gui_api.py

Ponte entre a interface (ui/index.html, rodando dentro do
pywebview) e o codigo Python que ja existe e ja funciona
(core/, engine/). NENHUMA classe original foi alterada -- este
arquivo so' importa e orquestra, exatamente como o main.py (CLI)
ja fazia.

Cada metodo publico da classe Api fica acessivel no JavaScript
como `pywebview.api.nome_do_metodo(args)`, retornando uma Promise.
"""

import json
import logging
import re
import shutil
import threading
import sqlite3
import subprocess
import sys
import time
import concurrent.futures
from pathlib import Path
from typing import Optional, Dict, List, Any

# ===========================================================
# core/tool_manager.py e engine/renpy/extractor.py (existentes,
# intocados) chamam o unrpyc via subprocess.run(). Quando o
# processo pai tem um console (o CLI), o processo filho so'
# usa/compartilha esse mesmo console. Mas a GUI roda em modo
# --windowed, sem console nenhum -- e quando um programa de
# linha de comando e' chamado a partir dali, o Windows cria uma
# janela preta de console SO' PRA ELE, do nada.
#
# Em vez de alterar tool_manager.py/extractor.py, "religamos"
# aqui o subprocess.Popen (que e' o que subprocess.run usa por
# baixo dos panos) pra sempre pedir ao Windows que nao crie essa
# janela. Isso vale pra qualquer chamada de processo externo
# feita durante a execucao da GUI, sem tocar no codigo que ja
# funciona no CLI.
# ===========================================================

if sys.platform == "win32":

    _original_popen_init = subprocess.Popen.__init__

    def _no_window_popen_init(self, *args, **kwargs):

        flags = kwargs.get("creationflags", 0)

        kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW

        _original_popen_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _no_window_popen_init

# ===========================================================
# O pywebview executa cada chamada JS -> Python numa thread
# interna diferente da thread principal (e as vezes diferente
# entre uma chamada e outra). O sqlite3, por padrao, so' deixa
# uma conexao ser usada na MESMA thread em que foi criada --
# dai o erro "SQLite objects created in a thread can only be
# used in that same thread".
#
# core/database.py (existente, e ja' funciona perfeitamente no
# CLI, que roda tudo numa thread so') nao precisa ser alterado:
# em vez disso, "religamos" aqui o sqlite3.connect para sempre
# usar check_same_thread=False. Isso precisa acontecer ANTES de
# qualquer Database() ser criado.
# ===========================================================

_original_sqlite_connect = sqlite3.connect


def _threadsafe_sqlite_connect(*args, **kwargs):

    kwargs.setdefault("check_same_thread", False)

    return _original_sqlite_connect(*args, **kwargs)


sqlite3.connect = _threadsafe_sqlite_connect

from core.logger import Logger
from core.project_manager import ProjectManager
from core.config_manager import ConfigManager

from engine.renpy.detector import RenPyDetector
from engine.renpy.extractor import RenPyExtractor
from engine.renpy.parser import RenPyParser
from engine.renpy.compiler import RenPyCompiler
from engine.renpy.patcher import RenPyPatcher

from core.plugin_manager import PluginManager
from core.updater import Updater
from core.version import APP_VERSION

# ===========================================================
# Novos motores de IA (local e por API)
# ===========================================================
from core.translation_interface import TranslationEngine
from core.ai_local import LocalAIEngine, PRIORITY_PAIRS
from core.groq_api import GroqApiEngine
from core.ai_model_manager import AIModelManager
from core.credential_manager import credential_manager
from core.creator_profile_system import CreatorProfileSystem


# ===========================================================
# Handler de logging que empurra cada linha logada (pelo
# Logger ja existente) para o painel de status da GUI, em
# tempo real, via window.evaluate_js. Isso e' so' um "espiao"
# anexado ao logger que ja existe -- core/logger.py continua
# 100% intocado.
# ===========================================================

class GuiLogHandler(logging.Handler):

    def __init__(self, get_window):

        super().__init__()

        self.get_window = get_window

    def emit(self, record):

        # Se o navegador HF esta ativo, nao tentamos evaluate_js
        # na janela principal (o contexto JS pode ser da pagina externa).
        if getattr(self, '_hf_browser_active', False):
            return

        window = self.get_window()

        if window is None:
            return

        payload = json.dumps({
            "level": record.levelname.lower(),
            "message": record.getMessage()
        })

        try:
            window.evaluate_js(
                f"window.onBackendLog && window.onBackendLog({payload})"
            )
        except Exception:
            pass


def attach_gui_log_handler(get_window, api=None):
    """Anexa o handler acima ao logger 'TranslateVN' que o
    core/logger.py ja cria. So' precisa ser chamado uma vez.

    Se 'api' for fornecido, o handler consegue verificar se o
    navegador HF esta ativo e pular evaluate_js para evitar
    JavascriptException.
    """
    logger = logging.getLogger("TranslateVN")
    handler = GuiLogHandler(get_window)
    if api is not None:
        handler._hf_browser_active = getattr(api, '_hf_browser_active', False)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)


# ===========================================================
# Api exposta ao JavaScript
# ===========================================================

class Api:

    def __init__(self):

        self.logger = Logger()

        self.project_manager = ProjectManager()

        self.detector = RenPyDetector()
        self.extractor = RenPyExtractor()
        self.parser = RenPyParser()
        self.compiler = RenPyCompiler()
        self.patcher = RenPyPatcher()

        # ===================================================
        # Motores de IA (local e por API)
        # ===================================================
        # Pasta de cache de tradução definida pelo usuário (qualquer disco,
        # ex: D:\). Quando vazia, usa o padrão do app (não polui C:\ apenas se
        # o usuário escolher outro disco).
        _cache_folder = (
            self.project_manager.config.get("translation_cache_folder", "") or None
        )
        self.ai_local = LocalAIEngine(models_dir=_cache_folder)
        self.groq_api = GroqApiEngine()
        self.model_manager = AIModelManager(
            models_dir=_cache_folder or "models"
        )

        # ===================================================
        # Biblioteca de Perfis de Criadores Ren'Py
        # ===================================================
        self.creator_profile_system = CreatorProfileSystem(
            cache_folder=_cache_folder
        )

        # Registry de engines disponíveis (intercambiáveis)
        self._engines: dict = {
            "local": self.ai_local,
            "groq": self.groq_api,
        }

        # Guarda o projeto (com id resolvido) atualmente aberto na
        # tela de projeto, igual ao "project" que o main.py (CLI)
        # ia passando de metodo em metodo.
        # Precisa existir ANTES de _apply_saved_translation_engine(),
        # que consulta os idiomas do projeto ao aplicar a configuracao
        # salva do engine ativo.
        self._current_project = None

        # Engine ativo (determinado pela config salvada)
        config = self.project_manager.config
        self._active_engine_id = config.get("translation_engine", None)
        if self._active_engine_id not in self._engines:
            self._active_engine_id = None

        # Aplica as configurações salvas de cada engine
        self._apply_saved_translation_engine()

        # ===================================================
        # Inicializar gerenciador de plugins
        # ===================================================
        self.plugin_manager = PluginManager(
            plugins_dir="plugins",
            config_file="plugins/plugins_config.json",
            logger=self.logger
        )
        
        # Descobrir plugins instalados
        self.plugin_manager.discover_plugins()
        
        # Ativar plugins que estavam ativados antes
        for plugin_info in self.plugin_manager.list_plugins():
            if plugin_info.metadata.enabled:
                self.plugin_manager.enable_plugin(plugin_info.name)

        # ===================================================
        # Atualizacoes automaticas via GitHub Releases (ver
        # core/updater.py). so' guarda a instancia aqui -- a
        # checagem em segundo plano e' disparada pelo
        # gui_main.py depois que a janela ja existe (ver
        # start_background_update_check).
        # ===================================================
        self.updater = Updater()
        self._update_info = None

        # Serializa as chamadas RAPIDAS vindas do JS (CRUD de
        # projetos/idiomas/dialogos): como o pywebview pode despachar
        # cada clique numa thread diferente, este lock garante que
        # duas dessas acoes nunca mexam no SQLite ao mesmo tempo (o
        # sqlite3 aceita multi-thread com check_same_thread=False,
        # mas nao e' seguro pra escritas concorrentes sem serializar).
        #
        # Acoes LONGAS (extrair, traduzir...) NAO usam este lock,
        # senao segurariam ele o tempo inteiro e travariam qualquer
        # outra chamada nesse meio tempo -- inclusive o botao de
        # cancelar a traducao.
        self._lock = threading.Lock()

        # Preenchido depois de webview.create_window() (ver
        # gui_main.py), pra podermos empurrar eventos pro JS
        # (progresso da traducao) mesmo com a janela ainda nao
        # existindo no momento em que o Api() e' construido.
        self._window_getter = lambda: None

        # Flag indicando se o navegador Hugging Face esta ativo na janela principal.
        # Quando True, nao chamamos evaluate_js na janela principal porque o
        # contexto JS foi substituido pela pagina externa.
        self._hf_browser_active = False

        # Setado quando uma traducao esta rodando, pra
        # cancel_translation() poder sinalizar ela.
        self._translate_cancel_event = None

    def set_window_getter(self, get_window):

        self._window_getter = get_window

    def _push(self, event_name: str, payload: dict):
        """Empurra um evento assincrono pro JS (fora do fluxo normal
        de retorno de uma chamada da Api), tipo progresso de uma
        acao longa em andamento.

        Nao executa evaluate_js quando o navegador Hugging Face
        esta ativo, pois o contexto JS da janela principal nao
        e' mais o pywebview (foi substituido pela pagina externa
        anteriormente). Isso evita JavascriptException.
        """

        # Se o navegador HF esta ativo, nao tentamos evaluate_js
        # na janela principal (que pode estar mostrando o HF).
        if self._hf_browser_active:
            return

        window = self._window_getter()

        if window is None:
            return

        message = json.dumps(payload)

        try:
            window.evaluate_js(
                f"window.{event_name} && window.{event_name}({message})"
            )
        except Exception:
            pass

    # -------------------------------------------------
    # Helper interno: sempre devolve {"ok": bool, ...}
    # pro JS nao precisar lidar com excecao/Promise-reject.
    #
    # lock=True (padrao): usado pelas chamadas rapidas de CRUD.
    # lock=False: usado por acoes longas, que gerenciam elas
    # mesmas quando precisam tocar o banco (ver translate()).
    # -------------------------------------------------

    def _wrap(self, fn, *args, lock=True, **kwargs):

        try:

            if lock:
                with self._lock:
                    data = fn(*args, **kwargs)
            else:
                data = fn(*args, **kwargs)

            return {"ok": True, "data": data}

        except Exception as error:

            self.logger.error(str(error))

            return {"ok": False, "error": str(error)}

    # ===================================================
    # Projetos
    # ===================================================

    def list_projects(self):

        return self._wrap(self.project_manager.list_projects)

    def new_project(self, name: str, game_path: str):

        def _create():

            info = self.detector.detect(game_path)

            self.project_manager.create(
                name=name,
                engine=info["engine"],
                version=info["version"],
                game_path=info["root_path"],

                # Idioma de origem detectado do jogo (config.language em

                # options.rpy/gui.rpy). Serve de dica pro tradutor em vez

                # de confiar apenas em "auto" para cada linha.

                original_language=info.get("source_language") or "",

                translation_language=self.project_manager.get_default_language()
            )

            # Diagnóstico só-leitura (dry_run) logo na criação do
            # projeto: avisa cedo se o jogo já vem com algum conflito
            # (ex: um mod/patch antigo deixou glitch.rpy + glitch_ren.py
            # na mesma pasta) antes mesmo de gerar qualquer tradução.
            # Não corrige nada aqui -- o usuário ainda não pediu isso.
            from pathlib import Path
            self._run_analyzer_plugins(
                Path(info["root_path"]) / "game",
                stage="criação do projeto",
                dry_run=True,
            )

            project = self.project_manager.open(name)
            # Marca como projeto corrente para que a app reconheça o
            # recém-criado (sem isso o projeto ficava "órfano" na UI).
            self._current_project = project
            return project

        return self._wrap(_create)

    def open_project(self, name: str):

        def _open():

            project = self.project_manager.open(name)

            project_id = self.project_manager.get_id(name)

            if project_id is None:
                raise RuntimeError(
                    "Este projeto nao possui registro no banco de "
                    "dados (foi criado por uma versao antiga?). "
                    "Recrie o projeto."
                )

            project["id"] = project_id

            self._current_project = project

            return project

        return self._wrap(_open)

    def delete_project(self, name: str):

        return self._wrap(self.project_manager.delete, name)

    # ===================================================
    # Fluxo do projeto (equivalente ao project_menu do CLI)
    # ===================================================

    def detect(self):

        def _detect():

            project = self._require_current_project()

            return self.detector.detect(project["game_path"])

        return self._wrap(_detect)

    def extract(self):

        def _extract():

            project = self._require_current_project()

            info = self.detector.detect(project["game_path"])

            temp_folder = self.project_manager.get_temp_folder(
                project["name"], cache_folder=self._translation_cache_folder()
            )

            warnings = self.extractor.extract_all(info, str(temp_folder))

            # ---------- Biblioteca de Perfis de Criadores ----------
            # Após a extração, analisa a estrutura e consulta/cria
            # um perfil de criador. Isso não bloqueia a extração;
            # apenas enriquece o retorno com informações de reconhecimento.
            extracted_structure = self._analyze_extracted_structure(
                temp_folder, info
            )
            profile_result = self.creator_profile_system.process_extraction(
                info, extracted_structure, auto_create=True
            )

            return {
                "temp_folder": str(temp_folder),
                "warnings": warnings,
                "creator_profile": {
                    "action": profile_result.get("action", "none"),
                    "confidence": profile_result.get("confidence", 0.0),
                    "message": profile_result.get("message", ""),
                    "profile": profile_result.get("profile"),
                    "adaptation": profile_result.get("adaptation"),
                },
            }

        return self._wrap(_extract)

    def _analyze_extracted_structure(
        self,
        temp_folder: str,
        game_info: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Analisa a estrutura de arquivos extraídos na pasta temp e
        retorna um dicionário com características relevantes para
        geração/matching de perfis de criador.
        """
        temp_path = Path(temp_folder)

        top_level_dirs: List[str] = []
        rpy_files: List[str] = []
        tl_dirs: List[str] = []

        if temp_path.exists():
            for item in temp_path.iterdir():
                if item.is_dir() and not item.name.startswith("."):
                    top_level_dirs.append(item.name)

            for rpy in temp_path.rglob("*.rpy"):
                rpy_files.append(str(rpy))

            tl_base = temp_path / "tl"
            if tl_base.exists():
                for lang_dir in tl_base.iterdir():
                    if lang_dir.is_dir():
                        tl_dirs.append(lang_dir.name)

        return {
            "top_level_directories": top_level_dirs,
            "rpy_files": rpy_files,
            "tl_directories": tl_dirs,
            "total_rpy": len(rpy_files),
        }

    # ===================================================
    # API: Biblioteca de Perfis de Criadores
    # ===================================================

    def list_creator_profiles(self):
        """Lista todos os perfis de criador cadastrados."""

        def _list():
            return self.creator_profile_system.list_profiles()

        return self._wrap(_list)

    def get_creator_profile(self, profile_id: str):
        """Retorna o conteúdo completo de um perfil de criador."""

        def _get():
            profile = self.creator_profile_system.get_profile(profile_id)
            if profile is None:
                raise RuntimeError(f"Perfil '{profile_id}' não encontrado.")
            return profile

        return self._wrap(_get)

    def delete_creator_profile(self, profile_id: str):
        """Exclui um perfil de criador da biblioteca."""

        def _delete():
            return self.creator_profile_system.delete_profile(profile_id)

        return self._wrap(_delete)

    def rename_creator_profile(
        self, profile_id: str, new_name: str
    ):
        """Renomeia um perfil de criador."""

        def _rename():
            return self.creator_profile_system.rename_profile(
                profile_id, new_name
            )

        return self._wrap(_rename)

    def creator_profile_stats(self):
        """Retorna estatísticas da biblioteca de perfis."""

        def _stats():
            return self.creator_profile_system.get_stats()

        return self._wrap(_stats)


    def index_dialogues(self):

        def _index():

            project = self._require_current_project()

            temp_folder = self.project_manager.get_temp_folder(
                project["name"], cache_folder=self._translation_cache_folder()
            )

            dialogues = self.parser.parse_project(str(temp_folder))

            if not dialogues:
                raise RuntimeError(
                    "Nenhum dialogo encontrado. Extraia os arquivos "
                    "primeiro."
                )

            saved = self.project_manager.save_dialogues(
                project["id"],
                dialogues
            )

            return {"count": len(saved)}

        return self._wrap(_index)

    def translate(self):

        def _translate():

            with self._lock:
                project = self._require_current_project()
                dialogues = self.project_manager.load_dialogues(project["id"])

            pending = [d for d in dialogues if d["status"] == "pending"]

            if not pending:
                raise RuntimeError(
                    "Nenhum dialogo pendente. Indexe os dialogos primeiro."
                )

            target = project.get(
                "language_translation", "pt_BR"
            ).split("_")[0]

            engine = self.get_active_engine()
            if engine is None:
                raise RuntimeError(
                    "Nenhum motor de tradução selecionado. "
                    "Escolha IA Local ou Groq API em Configurações."
                )
            engine.set_target_language(target)

            # Idioma de ORIGEM detectado do projeto (ex: "en", "pt", "ja").

            # Se o detector achou config.language no options.rpy/gui.rpy,

            # usamos esse código direto. Senão, mantemos "auto" e o provedor

            # (Google etc.) detecta por linha.

            source = project.get("language_original") or "auto"

            engine.set_source_language(source)

            unique_texts = []
            text_to_indices = {}

            for index, dialogue in enumerate(pending):

                text = dialogue["original"]

                if text not in text_to_indices:
                    text_to_indices[text] = []
                    unique_texts.append(text)

                text_to_indices[text].append(index)

            # Idiomas do projeto para consultar/salvar na memória
            memory_source = project.get("language_original") or None
            memory_target = project.get("language_translation", "pt_BR").split("_")[0]

            # ---------------------------------------------------------
            # Memória de tradução: reaproveita strings já traduzidas
            # em projetos anteriores para o mesmo par de idiomas.
            # ---------------------------------------------------------
            memory_hits = 0
            memory_results = {}   # text -> (translated, True)
            texts_to_translate = []  # textos ainda não na memória

            for text in unique_texts:
                cached = self.project_manager.get_translation_memory(
                    text, memory_source, memory_target
                )
                if cached:
                    memory_results[text] = (cached, True)
                    memory_hits += 1
                else:
                    texts_to_translate.append(text)

            if memory_hits:
                self.logger.info(
                    f"{memory_hits} string(es) reaproveitada(s) da "
                    "memória de tradução (sem chamar o provedor)."
                )

            cancel_event = threading.Event()
            self._translate_cancel_event = cancel_event

            def _on_progress(success_count, total, eta_seconds):
                self._push("onTranslateProgress", {
                    "success_count": success_count,
                    "total": total,
                    "eta_seconds": eta_seconds
                })

            # Traduz apenas o que não está na memória
            new_results = []
            interrupted = False

            if texts_to_translate:
                try:
                    new_results, interrupted = self._translate_with_progress(
                        texts_to_translate,
                        cancel_event=cancel_event,
                        progress_callback=_on_progress
                    )
                finally:
                    self._translate_cancel_event = None

            # Junta memória + traduções novas, na ordem de unique_texts.
            # Índice em dict (O(1)) em vez de list.index() (O(n)): com
            # 16 mil textos o list.index() virava O(n²) e travava a GUI
            # ao finalizar/cancelar.
            new_index_by_text = {
                text: i for i, text in enumerate(texts_to_translate)
            }

            results = []
            for text in unique_texts:
                if text in memory_results:
                    results.append(memory_results[text])
                else:
                    idx = new_index_by_text[text]
                    if idx < len(new_results):
                        results.append(new_results[idx])
                    else:
                        results.append((text, False))

            # Salva as traduções novas na memória para reaproveitamento
            # futuro. UM commit só para todas (save_translation_memory_bulk)
            # -- salvar uma a uma travava a GUI por vários segundos ao
            # cancelar uma tradução grande.
            memory_entries = [
                (text, translated, memory_source, memory_target)
                for text, (translated, ok) in zip(
                    texts_to_translate, new_results
                )
                if ok and translated
            ]
            if memory_entries:
                self.project_manager.save_translation_memory_bulk(
                    memory_entries
                )
                self.logger.info(
                    f"{len(memory_entries)} string(es) salva(s) na memória "
                    "de tradução (1 commit)."
                )

            updates = []

            for text, (translated, ok) in zip(unique_texts, results):

                if not ok:
                    continue

                for pending_index in text_to_indices[text]:

                    dialogue = pending[pending_index]

                    updates.append(
                        (translated, "translated", dialogue["id"])
                    )

            if updates:

                with self._lock:
                    self.project_manager.update_dialogues_translations_bulk(
                        updates
                    )

            return {
                "translated": len(updates),
                "pending_remaining": len(pending) - len(updates),
                "interrupted": interrupted,
                "memory_hits": memory_hits
            }

        return self._wrap(_translate, lock=False)

    def cancel_translation(self):

        def _cancel():

            if self._translate_cancel_event is None:
                raise RuntimeError("Nenhuma traducao em andamento.")

            self._translate_cancel_event.set()

            return {"cancelling": True}

        return self._wrap(_cancel, lock=False)

    def reset_all_translations(self, project_name: str = None):
        """Marca todos os diálogos do projeto atual como 'pending'
        para permitir re-tradução completa."""

        def _reset():
            project = self._ensure_project_open(project_name)
            count = self.project_manager.reset_all_translations(project["id"])
            self.logger.info(
                f"{count} diálogo(s) do projeto '{project['name']}' "
                "marcado(s) como pendente para re-tradução."
            )
            return {"reset": count}

        return self._wrap(_reset, lock=False)

    # ---------------------------------------------------
    # Harness de traducao com progresso/cancelamento, exclusivo
    # da GUI. NAO duplica a logica de protecao de tags/aspas nem
    # a logica de traducao em si -- isso continua 100% dentro de
    # self.translator.translate(texto), que e' exatamente o mesmo
    # metodo unitario que core/translator.py (INTOCADO) ja usa
    # por baixo dos panos no translate_list() do CLI. Aqui so'
    # reimplementamos a camada de paralelismo/retentativa/
    # progresso por cima dele, reaproveitando as MESMAS constantes
    # publicas da classe (MAX_WORKERS, BATCH_SIZE etc.), pra manter
    # o mesmo comportamento e ritmo que o CLI ja usa.
    # ---------------------------------------------------

    def _translate_with_progress(self, texts, cancel_event, progress_callback):

        total = len(texts)

        results = [None] * total
        pending_indices = list(range(total))

        round_number = 0
        start_time = time.time()
        success_count = 0
        interrupted = False

        engine = self.get_active_engine()

        while pending_indices and round_number <= engine.MAX_RETRY_ROUNDS:

            if cancel_event is not None and cancel_event.is_set():
                interrupted = True
                break

            if round_number > 0:

                wait = engine.RETRY_BACKOFF_SECONDS[
                    min(round_number - 1, len(engine.RETRY_BACKOFF_SECONDS) - 1)
                ]

                self.logger.warning(
                    f"Retentando {len(pending_indices)} linha(s) que "
                    f"falharam (tentativa {round_number + 1}), "
                    f"aguardando {wait}s antes de continuar..."
                )

                # Espera em fatias curtas: se o usuario cancelar durante
                # o backoff, nao continua dormindo ate o fim do intervalo.
                deadline = time.time() + wait
                while time.time() < deadline:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    time.sleep(min(0.25, max(0.0, deadline - time.time())))

                if cancel_event is not None and cancel_event.is_set():
                    interrupted = True
                    break

            use_batches = getattr(engine, "supports_batched_translation", False)

            # Pedaços menores que o lote interno do motor: o cancelamento
            # só é sentido entre pedaços, então limitamos o tempo máximo
            # de espera sem perder velocidade (16 frases é o ponto ótimo
            # em CPU com M2M100 INT8).
            chunk_size = max(
                min(
                    max(getattr(engine, "BATCH_SIZE", 1), 1),
                    max(getattr(engine, "BATCH_CHECK_SIZE", 16), 1),
                ),
                1,
            )

            if use_batches:
                self.logger.info(
                    f"Traduzindo {len(pending_indices)} texto(s) "
                    f"(lotes de {chunk_size})..."
                )
            else:
                self.logger.info(
                    f"Traduzindo {len(pending_indices)} texto(s) "
                    f"({engine.MAX_WORKERS} em paralelo)..."
                )

            still_pending = []
            completed = 0
            lock = threading.Lock()

            def report_progress():
                elapsed = time.time() - start_time
                remaining_texts = total - success_count
                eta_seconds = None
                if success_count >= 5 and elapsed > 1:
                    rate = success_count / elapsed
                    eta_seconds = remaining_texts / rate if rate > 0 else None
                if progress_callback is not None:
                    try:
                        progress_callback(success_count, total, eta_seconds)
                    except Exception:
                        pass

            cancelled_this_round = False

            # Motores que suportam inferência em lote (ex.: IA Local com
            # CTranslate2) traduzem várias linhas de uma vez. Isso é muito
            # mais rápido que uma chamada por linha e evita o delay artificial
            # por texto, que só faz sentido para APIs com rate limit.
            if use_batches:

                for offset in range(0, len(pending_indices), chunk_size):

                    if cancel_event is not None and cancel_event.is_set():
                        self.logger.warning(
                            "Tradução cancelada. Abortando entre lotes."
                        )
                        cancelled_this_round = True
                        interrupted = True
                        break

                    chunk_indices = pending_indices[
                        offset:offset + chunk_size
                    ]
                    chunk_texts = [texts[i] for i in chunk_indices]
                    chunk_results, _ = engine.translate_list(chunk_texts)

                    # Aproveita o lote que já terminou, mesmo que o
                    # cancelamento tenha chegado durante a inferência.
                    # Antes essas linhas eram descartadas ("descartando o
                    # lote em andamento") e o usuario nao via o progresso
                    # feito ate ali.
                    with lock:
                        for i, (translated, ok) in zip(
                            chunk_indices, chunk_results
                        ):
                            results[i] = (translated, ok)
                            completed += 1
                            if ok:
                                success_count += 1
                            else:
                                still_pending.append(i)
                        report_progress()

                    if cancel_event is not None and cancel_event.is_set():
                        self.logger.warning(
                            "Tradução cancelada. Lote concluído aproveitado; "
                            "o restante fica pendente."
                        )
                        cancelled_this_round = True
                        interrupted = True
                        break

            else:

                def process(index):
                    time.sleep(engine.REQUEST_DELAY_SECONDS)
                    translated, ok = engine.translate(texts[index])
                    return index, translated, ok

                executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=engine.MAX_WORKERS
                )

                try:

                    pending_futures = {
                        executor.submit(process, index): index
                        for index in pending_indices
                    }

                    while pending_futures:

                        # Espera curta em vez de as_completed(): assim o
                        # cancelamento é sentido em ~0,25s mesmo se a API
                        # estiver demorando para responder.
                        done, pending_futures = concurrent.futures.wait(
                            pending_futures,
                            timeout=0.25,
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )

                        for future in done:

                            index, translated, ok = future.result()

                            results[index] = (translated, ok)

                            with lock:

                                completed += 1

                                if ok:
                                    success_count += 1
                                else:
                                    still_pending.append(index)

                                report_progress()

                                if (
                                    engine.BATCH_PAUSE_SECONDS > 0
                                    and completed % engine.BATCH_SIZE == 0
                                    and completed != len(pending_indices)
                                ):

                                    self.logger.info(
                                        f"Pausa de {engine.BATCH_PAUSE_SECONDS}s "
                                        f"a cada {engine.BATCH_SIZE} linhas, "
                                        "pra evitar bloqueio por uso excessivo..."
                                    )

                                    time.sleep(engine.BATCH_PAUSE_SECONDS)

                        if cancel_event is not None and cancel_event.is_set():

                            self.logger.warning(
                                "Tradução cancelada. Tarefas pendentes "
                                "abortadas; as concluídas são aproveitadas."
                            )

                            # wait=False: não congela a GUI esperando as
                            # chamadas de API que já estavam em voo.
                            executor.shutdown(
                                wait=False, cancel_futures=True
                            )

                            cancelled_this_round = True

                            interrupted = True

                            break

                    if not cancelled_this_round:
                        executor.shutdown(wait=True)

                except Exception:

                    executor.shutdown(wait=False, cancel_futures=True)

                    raise

            pending_indices = still_pending
            round_number += 1

            if interrupted:
                break

        for index in range(total):

            if results[index] is None:
                results[index] = (texts[index], False)

        total_elapsed = time.time() - start_time

        failures = sum(1 for r in results if not r[1])

        if interrupted:

            self.logger.warning(
                f"Tradução cancelada após {int(total_elapsed)}s. "
                f"{success_count} de {total} traduzidos e já podem ser "
                "salvos; o restante fica pendente."
            )

        elif failures:

            self.logger.warning(
                f"Tradução concluída em {int(total_elapsed)}s com "
                f"{failures} falha(s) persistente(s) de {total}. Essas "
                "linhas continuam como pendentes."
            )

        else:

            self.logger.info(
                f"Tradução concluída em {int(total_elapsed)}s, todas as "
                "linhas com sucesso."
            )

        return results, interrupted

    def list_dialogues(self, project_name: str = None, status: str = None):

        def _list():

            # A UI chama list_dialogues(project_name, filtro). Mantemos
            # compatibilidade com a chamada antiga list_dialogues(filtro).
            p_name = project_name
            status_filter = status
            if status_filter is None and p_name in (
                "pending", "translated", "reviewed"
            ):
                p_name, status_filter = None, p_name

            project = self._ensure_project_open(p_name)

            return self.project_manager.load_dialogues(
                project["id"],
                status=status_filter
            )

        return self._wrap(_list)

    def dialogue_counts(self):

        def _counts():

            project = self._require_current_project()

            return self.project_manager.count_dialogues_by_status(
                project["id"]
            )

        return self._wrap(_counts)

    def update_dialogue(self, dialogue_id: int, translated: str):

        return self._wrap(
            self.project_manager.update_dialogue_translation,
            int(dialogue_id),
            translated,
            "reviewed"
        )

    def restore_dialogue(self, project_name=None, dialogue_id=None):

        def _restore():
            d_id = dialogue_id
            if d_id is None:
                d_id = project_name
            else:
                self._ensure_project_open(str(project_name))
            return self.project_manager.restore_dialogue(int(d_id))

        return self._wrap(_restore)

    def delete_dialogue_translation(self, project_name=None, dialogue_id=None):

        def _delete():
            d_id = dialogue_id
            if d_id is None:
                d_id = project_name
            else:
                self._ensure_project_open(str(project_name))
            return self.project_manager.delete_dialogue(int(d_id))

        return self._wrap(_delete)

    def generate_package(self):

        def _generate():

            project = self._require_current_project()

            dialogues = self.project_manager.load_dialogues(project["id"])

            translated = [d for d in dialogues if d["translated"]]

            if not translated:
                raise RuntimeError(
                    "Nenhum dialogo traduzido para gerar o pacote."
                )

            temp_folder = self.project_manager.get_temp_folder(
                project["name"], cache_folder=self._translation_cache_folder()
            )

            exports_folder = self.project_manager.get_exports_folder(
                project["name"]
            )

            target = project.get(
                "language_translation", "pt_BR"
            ).split("_")[0]

            self.compiler.compile(
                translated,
                str(exports_folder),
                source_base=str(temp_folder),
                language_code=target
            )

            return {"exports_folder": str(exports_folder)}

        return self._wrap(_generate)

    def apply_translation(self, create_backup: bool = True):

        def _apply():

            project = self._require_current_project()

            from pathlib import Path

            exports_folder = self.project_manager.get_exports_folder(
                project["name"]
            )

            if not any(exports_folder.rglob("*")):
                raise RuntimeError(
                    "Nenhum pacote gerado ainda. Gere o pacote primeiro."
                )

            game_folder = Path(project["game_path"]) / "game"

            # Antes de copiar qualquer arquivo de tradução para dentro
            # de game/, roda todos os plugins "analyzer" instalados
            # (ex: FixTranslateVN) para detectar e corrigir conflitos
            # já existentes na pasta (base_name duplicado, .rpyc
            # órfão, encoding inconsistente, etc). Isso evita que uma
            # sujeira pré-existente vire um crash tipo "X.rpy and
            # X_ren.py conflict" na hora de abrir o jogo.
            self._run_analyzer_plugins(game_folder, stage="pré-instalação")

            self.patcher.apply_patch(
                str(exports_folder),
                str(game_folder),
                create_backup=bool(create_backup)
            )

            # Roda de novo depois de copiar os arquivos: pega qualquer
            # conflito que a própria cópia da tradução tenha introduzido
            # (ex: um arquivo de tradução com o mesmo base_name de um
            # script nativo do jogo).
            self._run_analyzer_plugins(game_folder, stage="pós-instalação")

            return {"applied": True}

        return self._wrap(_apply)

    def _run_analyzer_plugins(self, game_folder, stage: str, dry_run: bool = False):
        """Roda todos os plugins ativados do tipo 'analyzer' (ex:
        FixTranslateVN) contra a pasta game/ do jogo-alvo.

        Com dry_run=False (padrão, usado antes/depois de aplicar uma
        tradução), aplica correções automáticas de forma segura --
        tudo que é movido vai para _quarantine/, nada é apagado de
        verdade, e dá pra desfazer. Com dry_run=True (usado na criação
        do projeto), só relata os problemas sem tocar em nada.

        É uma camada de proteção best-effort: se não houver nenhum
        plugin analyzer instalado/ativado, ou se um plugin falhar, o
        fluxo principal do Translate VN NUNCA é bloqueado por causa
        disso -- só registramos no log.
        """
        try:
            analyzers = self.plugin_manager.get_plugins_by_type("analyzer")
        except Exception as exc:
            self.logger.warning(
                f"Não foi possível consultar plugins analyzer ({stage}): {exc}"
            )
            return

        if not analyzers:
            return

        for plugin in analyzers:
            plugin_name = plugin.get_metadata().name

            try:
                result = plugin.analyze({
                    "game_path": str(game_folder),
                    "dry_run": dry_run,
                })
            except Exception as exc:
                self.logger.error(
                    f"Plugin '{plugin_name}' falhou durante diagnóstico "
                    f"({stage}): {exc}"
                )
                continue

            if not result.get("success"):
                self.logger.warning(
                    f"Plugin '{plugin_name}' reportou erro ({stage}): "
                    f"{result.get('error')}"
                )
                continue

            found = result.get("issues_found", 0)
            applied = result.get("issues_applied", 0)

            if not found:
                continue

            if dry_run:
                self.logger.warning(
                    f"[{plugin_name}] {found} problema(s) encontrado(s) "
                    f"em game/ ({stage}). Nada foi alterado ainda -- "
                    f"serão corrigidos automaticamente quando a tradução "
                    f"for aplicada. Log: {result.get('log_path')}"
                )
                continue

            if applied:
                self.logger.info(
                    f"[{plugin_name}] {applied}/{found} problema(s) "
                    f"corrigido(s) automaticamente em game/ ({stage}). "
                    f"Log: {result.get('log_path')}"
                )

            manual = found - applied
            if manual:
                self.logger.warning(
                    f"[{plugin_name}] {manual} problema(s) em game/ "
                    f"precisam de revisão manual ({stage}). "
                    f"Log: {result.get('log_path')}"
                )

    def remove_translation(self):

        def _remove():

            project = self._require_current_project()

            from pathlib import Path

            game_folder = Path(project["game_path"]) / "game"

            if not self.patcher.is_patched(str(game_folder)):
                raise RuntimeError(
                    "Este jogo nao possui traducao aplicada."
                )

            removed = self.patcher.remove_patch(str(game_folder))

            # Depois de remover a tradução, roda os analyzers de novo:
            # a remoção pode deixar .rpyc órfão (sem o .rpy que o
            # gerou) para trás.
            self._run_analyzer_plugins(game_folder, stage="pós-remoção")

            return {"removed": removed}

        return self._wrap(_remove)

    # ===================================================
    # Idiomas
    # ===================================================

    def list_languages(self):

        return self._wrap(self.project_manager.list_languages)

    def get_default_language(self):

        return self._wrap(self.project_manager.get_default_language)

    def add_language(self, code: str, name: str):

        return self._wrap(self.project_manager.add_language, code, name)

    def edit_language(self, language_id: int, code: str, name: str):

        return self._wrap(
            self.project_manager.edit_language,
            int(language_id),
            code,
            name
        )

    def remove_language(self, language_id: int):

        return self._wrap(
            self.project_manager.remove_language,
            int(language_id)
        )

    def set_default_language(self, code: str):

        return self._wrap(self.project_manager.set_default_language, code)

    def update_project_language(self, code: str):

        """Permite ao usuário sobrescrever o idioma de ORIGEM detectado

        do projeto (ex: forçar "en" quando o detector não achou, ou

        corrigir um código errado lido do options.rpy)."""

        def _update():

            project = self._require_current_project()

            self.project_manager.update_project(

                project["name"],

                language_original=code

            )

            return {"language_original": code}

        return self._wrap(_update)

    # ===================================================
    # Memória de tradução
    # ===================================================

    def get_translation_memory(self):
        """Lista a memória de tradução do projeto (filtrada pelos idiomas do projeto)."""

        def _get():
            project = self._require_current_project()
            source = project.get("language_original") or None
            target = project.get("language_translation", "pt_BR").split("_")[0]
            rows = self.project_manager.get_all_translation_memory(source, target)
            return [
                {
                    "original": r["original"],
                    "translated": r["translated"],
                    "source_lang": r["source_lang"],
                    "target_lang": r["target_lang"],
                    "usage_count": r["usage_count"],
                }
                for r in rows
            ]

        return self._wrap(_get)

    def search_translation_memory(self, query_text: str):
        """Busca na memória de tradução do projeto."""

        def _search():
            project = self._require_current_project()
            source = project.get("language_original") or None
            target = project.get("language_translation", "pt_BR").split("_")[0]
            rows = self.project_manager.search_translation_memory(
                query_text, source, target
            )
            return [
                {
                    "original": r["original"],
                    "translated": r["translated"],
                    "source_lang": r["source_lang"],
                    "target_lang": r["target_lang"],
                    "usage_count": r["usage_count"],
                }
                for r in rows
            ]

        return self._wrap(_search)

    # ===================================================
    # Configuracoes
    # ===================================================

    def _translation_cache_folder(self) -> str | None:
        """Retorna a pasta de cache de tradução definida pelo usuário (ou None)."""
        return (
            self.project_manager.config.get("translation_cache_folder", "") or None
        )

    def get_settings(self):

        return self._wrap(lambda: self.project_manager.config.all())

    def save_settings(self, data: dict):

        return self._wrap(self.project_manager.config.update, data)

    # ===================================================
    # Groq API - configuração e gerenciamento
    # ===================================================

    def get_groq_models(self):
        """Consulta a API Groq para obter lista de modelos disponíveis."""
        def _get():
            ok, models, error = self.groq_api.fetch_available_models()
            return {
                "ok": ok,
                "models": models,
                "error": error,
            }

        return self._wrap(_get)

    def save_groq_api_key(self, api_key: str):
        """Grava a API Key da Groq no cofre seguro e persiste o marcador."""
        def _save():
            ok = self.groq_api.save_api_key(api_key)
            if not ok:
                raise RuntimeError("Falha ao gravar a chave da Groq no cofre seguro.")

            # Persistir o marcador de chave armazenada no config.json
            config = self.project_manager.config
            groq_cfg = config.get("groq_api", {}) or {}
            groq_cfg["api_key_stored"] = True
            config.update({"groq_api": groq_cfg})

            return {"saved": True, "backend": credential_manager.storage_backend()}

        return self._wrap(_save, lock=False)

    def clear_groq_api_key(self):
        """Remove a API Key da Groq do cofre seguro."""
        def _clear():
            ok = self.groq_api.clear_api_key()
            if not ok:
                raise RuntimeError("Falha ao remover a chave da Groq do cofre seguro.")

            # Persistir o marcador de chave removida no config.json
            config = self.project_manager.config
            groq_cfg = config.get("groq_api", {}) or {}
            groq_cfg["api_key_stored"] = False
            config.update({"groq_api": groq_cfg})

            return {"cleared": True}

        return self._wrap(_clear, lock=False)

    def get_groq_credential_status(self):
        """
        Retorna o estado da credencial da Groq no cofre seguro.

        Retorna dict com:
          - stored: bool, se a chave está no cofre
          - backend: str, nome do backend de armazenamento
          - can_read: bool, se a chave pode ser lida do cofre
        """
        def _get():
            # Verificar se há marcador no config
            config = self.project_manager.config
            groq_cfg = config.get("groq_api", {}) or {}
            stored_in_config = bool(groq_cfg.get("api_key_stored", False))

            # Tentar ler a chave real do cofre
            api_key = self.groq_api._get_api_key()
            can_read = api_key is not None and len(api_key) > 0

            # O estado real é: chave está no cofre E pode ser lida
            stored = can_read

            return {
                "stored": stored,
                "backend": credential_manager.storage_backend(),
                "can_read": can_read,
                "stored_in_config": stored_in_config,
            }

        return self._wrap(_get)

    def open_groq_console(self):
        """Abre o console da Groq no navegador padrão para criar uma API Key."""
        def _open():
            import webbrowser
            webbrowser.open("https://console.groq.com/keys")
            return {"opened": True, "url": "https://console.groq.com/keys"}

        return self._wrap(_open, lock=False)

    def test_groq_connection(self):
        """Testa a conexão com a API Groq."""
        def _test():
            # Verificar se há chave no cofre antes de tentar
            api_key = self.groq_api._get_api_key()
            if not api_key:
                raise RuntimeError(
                    "Nenhuma API Key da Groq configurada no cofre seguro."
                )

            ok, error = self.groq_api.test_connection()
            if not ok:
                raise RuntimeError(
                    error or "Falha ao testar a conexão com a Groq."
                )
            return {"ok": True, "connected": True}

        return self._wrap(_test, lock=False)

    # ===================================================
    # Validação de chave digitada e busca de modelos
    # ===================================================
    def validate_and_fetch_groq_models(self, api_key: str):
        """
        Valida uma API Key digitada (não salva) e consulta a lista
        de modelos disponíveis na Groq.

        Usado pela consulta automática ao colar a chave na interface.

        Retorna dict com:
          - ok: bool
          - models: lista de modelos com metadados (inclui free_tier)
          - error: mensagem de erro, se houver
          - authenticated: bool, se a chave autenticou com sucesso
        """
        def _validate_and_fetch():
            # Primeiro, testa se a chave é válida fazendo uma requisição
            # simples de listagem de modelos (que requer autenticação)
            ok, models, error = self.groq_api.fetch_available_models(
                api_key=api_key
            )
            if not ok:
                return {
                    "ok": False,
                    "models": [],
                    "error": error,
                    "authenticated": False,
                }

            return {
                "ok": True,
                "models": models,
                "error": None,
                "authenticated": True,
            }

        return self._wrap(_validate_and_fetch, lock=False)

    # ===================================================
    # Provedores de tradução (compatibilidade com UI antiga)
    # ===================================================
    def get_translation_providers(self):
        """
        Retorna dados de provedores para a tela de Provedores de Tradução.

        Como a nova arquitetura oferece apenas IA Local e Groq API,
        a lista de provedores tradicionais está vazia. A UI pode
        usar get_translation_engines() para obter os motores disponíveis.
        """
        def _get():
            config = self.project_manager.config
            return {
                "providers": [],
                "active_provider": None,
                "provider_settings": {},
                "fallback_enabled": False,
                "fallback_order": [],
            }

        return self._wrap(_get)

    def save_translation_providers(
        self,
        active_provider: str,
        provider_settings: dict,
        fallback_enabled: bool,
        fallback_order: list,
    ):
        """
        Salva preferências de provedores de tradução.
        Mantido para compatibilidade com a UI antiga; não altera
        o comportamento dos motores IA Local e Groq API.
        """
        def _save():
            config = self.project_manager.config
            config.update({
                "translation_provider": active_provider,
                "translation_provider_settings": provider_settings,
                "translation_fallback_enabled": bool(fallback_enabled),
                "translation_fallback_order": fallback_order,
            })
            return {"applied": True}

        return self._wrap(_save, lock=False)

    # ===================================================
    # Engine de tradução ativo (Local / Groq)
    # ===================================================
    def _apply_saved_translation_engine(self):
        """
        Aplica no engine ativo as preferências salvas no config.json
        (chamado ao iniciar a Api e toda vez que o usuário salva
        a tela de Engines de Tradução).
        """
        config = self.project_manager.config

        engine_id = config.get("translation_engine", None)
        if engine_id is not None and engine_id not in self._engines:
            engine_id = None
        self._active_engine_id = engine_id

        # Se não há engine ativo, não aplica configurações
        if engine_id is None:
            return

        engine = self._engines[engine_id]

        # Configurações específicas do engine
        engine_config = config.get("translation_engine_settings", {}) or {}

        if engine_id == "local":
            local_cfg = config.get("local_ai", {}) or {}
            engine_config.update(local_cfg)
            engine_config["enabled"] = bool(
                config.get("local_ai_enabled", engine_config.get("enabled", False))
            )
            local_path = (config.get("local_model_path", "") or "").strip()
            if local_path:
                engine_config["custom_model_path"] = local_path

        if engine_id == "groq":
            groq_cfg = config.get("groq_api", {}) or {}
            engine_config.update(groq_cfg)
            # Se há marcador de chave armazenada, a key está no cofre
            if groq_cfg.get("api_key_stored"):
                engine.api_key_stored = True
            # Restaura instruções de contexto narrativo
            if groq_cfg.get("instructions"):
                engine._instructions = groq_cfg["instructions"]

        engine.set_config(engine_config)

        # Define idiomas do projeto atual, se houver
        project = self._current_project
        if project:
            source = project.get("language_original") or "auto"
            target = project.get("language_translation", "pt_BR").split("_")[0]
            engine.set_source_language(source)
            engine.set_target_language(target)

    def get_active_engine(self) -> TranslationEngine:
        """Retorna a instância do engine de tradução atualmente ativo."""
        return self._engines.get(self._active_engine_id)

    def get_translation_engines(self):
        """
        Devolve tudo que a tela de Engines de Tradução precisa:
        lista de engines, qual está ativo, configurações de cada um
        e status de instalação de modelos locais.
        """
        def _get():
            config = self.project_manager.config
            engines_info = []
            for eid, engine in self._engines.items():
                engines_info.append({
                    "id": eid,
                    "label": engine.engine_label,
                    "needs_config": engine.needs_config,
                    "config_fields": engine.config_fields,
                    "is_active": eid == self._active_engine_id,
                    "is_ready": engine.is_ready(),
                    "config": engine.get_config(),
                })

            # Status dos modelos locais
            local_models = []
            for m in self.model_manager.list_available():
                local_models.append({
                    "model_id": m.model_id,
                    "name": m.name,
                    "languages": m.languages,
                    "size_mb": m.size_mb,
                    "ram_mb_estimate": m.ram_mb_estimate,
                    "license": m.license,
                    "installed": self.model_manager.is_installed(m.model_id),
                })

            return {
                "engines": engines_info,
                "active_engine": self._active_engine_id,
                "local_models": local_models,
                "credential_backend": credential_manager.storage_backend(),
                "is_windows": credential_manager.is_windows(),
            }

        return self._wrap(_get)

    def save_translation_engine(
        self,
        engine_id: str,
        engine_settings: dict,
    ):
        """
        Salva a escolha de engine de tradução e suas configurações,
        aplicando imediatamente.
        """
        def _save():
            if engine_id is not None and engine_id not in self._engines:
                raise ValueError(f"Engine de tradução desconhecido: {engine_id}")

            # Se for engine local, exige que haja um modelo instalado —
            # seja no caminho padrão do catálogo, seja em um caminho
            # customizado válido previamente escolhido pelo usuário.
            if engine_id == "local":
                model_id = engine_settings.get("model_id", "m2m100_418m_int8")
                model_installed_default = self.model_manager.is_installed(model_id)

                # Caminho customizado já pode estar salvo no config
                # (via set_local_model_path ou install_local_model_to_path).
                config = self.project_manager.config
                custom_path = (
                    config.get("local_model_path", "")
                    or engine_settings.get("custom_model_path", "")
                    or (config.get("local_ai", {}) or {}).get("custom_model_path", "")
                )
                custom_path_valid = bool(custom_path) and self.model_manager.validate_model(custom_path)["ok"]

                if not model_installed_default and not custom_path_valid:
                    raise ValueError(
                        f"Modelo local '{model_id}' não instalado. "
                        "Use o gerenciador de modelos para instalá-lo primeiro."
                    )

            self.project_manager.config.update({
                "translation_engine": engine_id,
                "translation_engine_settings": engine_settings,
            })

            # Salva config específica por engine
            if engine_id == "local":
                self.project_manager.config.update({
                    "local_ai": engine_settings,
                })
            elif engine_id == "groq":
                self.project_manager.config.update({
                    "groq_api": engine_settings,
                })

            self._apply_saved_translation_engine()
            return {"applied": True, "active_engine": engine_id}

        return self._wrap(_save)

    def engine_status(self, engine_id: str):
        """Retorna o status detalhado de um engine (pronto / carregando / erro)."""
        def _get():
            engine = self._engines.get(engine_id)
            if not engine:
                raise ValueError(f"Engine desconhecido: {engine_id}")
            return {
                "id": engine_id,
                "label": engine.engine_label,
                "is_ready": engine.is_ready(),
                "needs_config": engine.needs_config,
                "stats": engine.get_stats() if hasattr(engine, "get_stats") else {},
            }
        return self._wrap(_get)

    # ===================================================
    # Gerenciamento de modelos locais (IA Local)
    # ===================================================
    # ---------- helpers internos de modelos locais ----------
    def _local_models_dir(self) -> Path:
        return Path(getattr(self.model_manager, "models_dir", "models"))

    @staticmethod
    def _safe_model_folder(model_id: str) -> str:
        """Converte 'autor/modelo' em nome de pasta seguro para o Windows."""
        raw = (model_id or "").strip().replace("\\", "/")
        if "huggingface.co/" in raw:
            raw = raw.split("huggingface.co/", 1)[1]
        raw = raw.split("?")[0].split("#")[0].strip("/")
        parts = [p for p in raw.split("/") if p]
        if len(parts) > 2:
            parts = parts[:2]
        raw = "_".join(parts)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._")
        return safe or "modelo_local"

    def _catalog_entry_for_repo(self, repo_id: str):
        if not repo_id:
            return None
        low = repo_id.strip().lower()
        for entry in self.model_manager.CATALOG.values():
            if entry.repo_id.lower() == low:
                return entry
        return None

    def _list_installed_local_models(self, active_path: str = "") -> list:
        """Lista modelos locais instalados (catálogo, registrados e caminho ativo)."""
        manager = self.model_manager
        models = []
        seen = set()
        active_norm = ""
        if active_path:
            try:
                active_norm = str(Path(active_path).resolve()).lower()
            except Exception:
                active_norm = str(active_path).lower()

        def _add(item):
            p = item.get("path")
            if not p:
                return
            try:
                key = str(Path(p).resolve()).lower()
            except Exception:
                key = str(p).lower()
            if key in seen:
                return
            try:
                validation = manager.validate_model(p)
            except Exception:
                validation = {"ok": False}
            if not validation.get("ok"):
                return
            seen.add(key)
            item["is_active"] = (key == active_norm)
            models.append(item)

        # 1) catálogo instalado no caminho padrão
        for entry in manager.CATALOG.values():
            if manager.is_installed(entry.model_id):
                mp = manager.model_path(entry.model_id)
                _add({
                    "model_id": entry.model_id,
                    "repo_id": entry.repo_id,
                    "name": entry.name,
                    "path": str(mp),
                    "source": "catalog",
                    "compatibility": entry.compatibility,
                    "compatibility_reason": entry.compatibility_reason,
                    "commit_hash": entry.commit_hash,
                    "has_repo": True,
                })

        # 2) modelos registrados (custom_models.json), inclusive catálogo em pasta custom
        try:
            registered = manager.list_custom_models()
        except Exception:
            registered = []
        for reg in registered:
            path = reg.get("local_path")
            repo_id = (reg.get("repo_id") or "").strip()
            if not path:
                continue
            cat = self._catalog_entry_for_repo(repo_id)
            _add({
                "model_id": cat.model_id if cat else (repo_id or "custom"),
                "repo_id": repo_id,
                "name": cat.name if cat else (repo_id.split("/")[-1] or Path(path).name),
                "path": path,
                "source": "catalog" if cat else "custom",
                "compatibility": "tested" if cat else "untested",
                "compatibility_reason": "",
                "commit_hash": reg.get("commit_hash"),
                "has_repo": bool(repo_id),
            })

        # 3) caminho configurado manualmente (ex.: pasta copiada de outro lugar)
        if active_path:
            _add({
                "model_id": "custom_path",
                "repo_id": "",
                "name": Path(active_path).name or active_path,
                "path": active_path,
                "source": "manual",
                "compatibility": "tested",
                "compatibility_reason": "Modelo em pasta personalizada.",
                "commit_hash": None,
                "has_repo": False,
            })

        # ativos primeiro
        models.sort(key=lambda m: (not m.get("is_active"), (m.get("name") or "").lower()))
        return models

    def _list_available_local_models(self) -> list:
        manager = self.model_manager
        try:
            registered = manager.list_custom_models()
        except Exception:
            registered = []
        registered_repos = {
            (r.get("repo_id") or "").strip().lower()
            for r in registered
            if r.get("local_path")
        }
        available = []
        for m in manager.list_available():
            available.append({
                "model_id": m.model_id,
                "name": m.name,
                "repo_id": m.repo_id,
                "languages": m.languages,
                "size_mb": m.size_mb,
                "ram_mb_estimate": m.ram_mb_estimate,
                "license": m.license,
                "compatibility": m.compatibility,
                "compatibility_reason": m.compatibility_reason,
                "installed": (
                    manager.is_installed(m.model_id)
                    or m.repo_id.strip().lower() in registered_repos
                ),
            })
        return available

    def _find_installed_local_entry(self, model_id: str = "", path: str = ""):
        config = self.project_manager.config
        cfg_path = (config.get("local_model_path", "") or "").strip()
        search_path = (path or cfg_path or "").strip()
        models = self._list_installed_local_models(search_path)
        if search_path:
            try:
                target = str(Path(search_path).resolve()).lower()
            except Exception:
                target = search_path.lower()
            for m in models:
                mp = m.get("path") or ""
                try:
                    mp_norm = str(Path(mp).resolve()).lower()
                except Exception:
                    mp_norm = mp.lower()
                if mp_norm == target:
                    return m
        if model_id:
            mid = model_id.strip().lower()
            for m in models:
                if (
                    (m.get("model_id") or "").lower() == mid
                    or (m.get("repo_id") or "").lower() == mid
                ):
                    return m
        return None

    def _make_local_progress_cbs(self, model_id: str):
        """Cria callbacks de progresso (bytes) e de estágio (texto) para a UI."""
        state = {"time": 0.0, "pct": 0}

        def _push_progress(pct, status, done=False):
            self._push("onLocalModelProgress", {
                "percent": int(pct),
                "status": status,
                "model_id": model_id,
                "done": bool(done),
            })

        def _cb(downloaded, total):
            try:
                downloaded = int(downloaded or 0)
                total = int(total or 0)
            except Exception:
                return
            if total <= 0:
                return
            pct = max(1, min(99, int(downloaded * 100 / total)))
            now = time.time()
            if pct != state["pct"] and (now - state["time"] >= 0.25 or pct >= 99):
                state["pct"] = pct
                state["time"] = now
                _push_progress(pct, "Baixando modelo...")

        def _status(message):
            pct = max(1, min(99, int(state["pct"] or 1)))
            _push_progress(pct, str(message))

        return _cb, _status

    def _install_local_model_impl(
        self,
        model_id: str,
        target_path: str = "",
        force: bool = False,
        allow_incompatible: bool = False,
    ) -> dict:
        """
        Implementação comum de instalação/atualização de modelo local.
        Aceita tanto um model_id do catálogo quanto um repo_id/URL do Hugging Face.
        """
        model_id = (model_id or "").strip()
        target_path = (target_path or "").strip()
        if not model_id:
            raise ValueError(
                "Informe o modelo que deseja baixar (ex.: facebook/m2m100_418M)."
            )

        manager = self.model_manager
        entry = manager.CATALOG.get(model_id)
        repo_id = ""
        resolved_target = target_path

        if entry is not None:
            repo_id = entry.repo_id
        else:
            repo_id = manager.resolve_custom_repo_id(model_id) or ""
            if not repo_id:
                raise ValueError(
                    f"Modelo '{model_id}' não está no catálogo e não é um repositório "
                    "válido do Hugging Face. Use o formato autor/modelo "
                    "(ex.: facebook/m2m100_418M)."
                )
            if not resolved_target:
                resolved_target = str(
                    self._local_models_dir() / self._safe_model_folder(repo_id)
                )

        progress_cb, status_cb = self._make_local_progress_cbs(model_id)
        status_cb("Preparando instalação do modelo...")

        if entry is not None:
            result = manager.install_model_complete(
                model_id,
                target_dir_override=(resolved_target or None),
                progress_callback=progress_cb,
                force=force,
                status_callback=status_cb,
            )
            installed_path = (
                result.get("model_path")
                or resolved_target
                or (str(manager.model_path(model_id)) if manager.model_path(model_id) else "")
            )
        else:
            result = manager.install_custom_hf_model(
                repo_id,
                resolved_target,
                progress_callback=progress_cb,
                force=force,
                status_callback=status_cb,
                allow_incompatible=allow_incompatible,
            )
            installed_path = result.get("model_path") or resolved_target

        if not result.get("ok"):
            if result.get("incompatible"):
                # Avisa a UI que o formato é incompatível; ela decide se prossegue.
                return {
                    "incompatible": True,
                    "warning": result.get("error") or "Formato de modelo incompatível.",
                }
            raise RuntimeError(result.get("error") or "Falha ao instalar o modelo.")

        installed_path = str(Path(installed_path))
        try:
            manager.register_installed_model(
                repo_id,
                installed_path,
                commit_hash=result.get("commit_hash"),
            )
        except Exception as exc:
            self.logger.warning(f"Falha ao registrar modelo instalado: {exc}")

        config = self.project_manager.config
        local_ai = dict(config.get("local_ai", {}) or {})
        model_id_for_engine = entry.model_id if entry is not None else repo_id
        local_ai["model_id"] = model_id_for_engine
        enabled = bool(config.get("local_ai_enabled", False))
        config.update({
            "local_model_path": installed_path,
            "local_ai": local_ai,
        })

        # Descarta instância antiga (se carregada) e aponta o motor para o novo modelo
        self.ai_local.unload()
        self.ai_local.set_config({
            **local_ai,
            "enabled": enabled,
            "custom_model_path": installed_path,
        })

        self._push("onLocalModelProgress", {
            "percent": 100,
            "status": "Concluído.",
            "model_id": model_id,
            "done": True,
        })

        return {
            "installed": True,
            "updated": bool(force),
            "model_id": model_id_for_engine,
            "repo_id": repo_id,
            "name": entry.name if entry is not None else (repo_id.split("/")[-1] or repo_id),
            "path": installed_path,
            "already_installed": bool(result.get("already_installed")),
            "commit_hash": result.get("commit_hash"),
        }

    def get_local_models(self):
        """Lista modelos locais disponíveis e instalados."""
        def _get():
            return {
                "models": self._list_available_local_models(),
                "installed": self._list_installed_local_models(
                    (self.project_manager.config.get("local_model_path", "") or "")
                    or self._effective_local_model_path()
                ),
            }

        return self._wrap(_get)

    def _effective_local_model_path(self) -> str:
        config = self.project_manager.config
        model_path = (config.get("local_model_path", "") or "").strip()
        if model_path and self.model_manager.validate_model(model_path)["ok"]:
            return model_path
        local_ai = config.get("local_ai", {}) or {}
        model_id = local_ai.get("model_id", "m2m100_418m_int8")
        if self.model_manager.is_installed(model_id):
            mp = self.model_manager.model_path(model_id)
            return str(mp) if mp else ""
        return ""

    def install_local_model(self, model_id: str = "", target_path: str = "", allow_incompatible: bool = False):
        """
        Instala (baixa) um modelo local sob demanda do usuário.
        Não faz download automático.
        Com allow_incompatible=True, não bloqueia repositórios cujo formato
        não é conversível (ex.: GGUF); apenas avisa e prossegue por conta do usuário.
        """
        def _install():
            return self._install_local_model_impl(
                model_id, target_path, force=False,
                allow_incompatible=allow_incompatible
            )

        return self._wrap(_install, lock=False)

    def update_local_model(self, model_id: str = "", path: str = ""):
        """
        Atualiza o modelo instalado: baixa novamente a revisão mais recente
        do repositório de origem e substitui a instalação com backup/rollback.
        """
        def _update():
            search_path = (path or "").strip()
            mid = (model_id or "").strip()
            entry = self._find_installed_local_entry(mid, search_path)
            if entry is None and not mid and not search_path:
                entry = self._find_installed_local_entry(
                    "", (self.project_manager.config.get("local_model_path", "") or "")
                )
            if entry is None:
                raise RuntimeError(
                    "Nenhum modelo instalado encontrado para atualizar. "
                    "Baixe um modelo na lista de modelos disponíveis."
                )
            repo_id = (entry.get("repo_id") or "").strip()
            if not repo_id:
                raise ValueError(
                    "Este modelo foi instalado manualmente em uma pasta e não está "
                    "vinculado a um repositório do Hugging Face, portanto não pode ser "
                    "atualizado automaticamente. Baixe novamente um modelo na lista "
                    "de modelos disponíveis."
                )
            target_path = entry.get("path") or search_path
            if not target_path:
                raise RuntimeError("Caminho do modelo não encontrado.")
            cat = self._catalog_entry_for_repo(repo_id)
            install_id = cat.model_id if cat is not None else repo_id
            return self._install_local_model_impl(
                install_id, target_path, force=True
            )

        return self._wrap(_update, lock=False)

    def remove_local_model(self, model_id: str = "", path: str = ""):
        """
        Remove um modelo instalado do disco.
        Aceita model_id do catálogo, repo_id custom OU o caminho (path) da pasta.
        """
        def _remove():
            mid = (model_id or "").strip()
            req_path = (path or "").strip()
            config = self.project_manager.config
            cfg_path = (config.get("local_model_path", "") or "").strip()

            if not mid and not req_path:
                if cfg_path and self.model_manager.validate_model(cfg_path)["ok"]:
                    req_path = cfg_path
                else:
                    local_ai = config.get("local_ai", {}) or {}
                    mid = local_ai.get("model_id", "m2m100_418m_int8")

            if req_path:
                p = Path(req_path)
                if not p.exists():
                    self.model_manager.unregister_installed_model_by_path(str(p))
                    if cfg_path and self._same_path(cfg_path, str(p)):
                        config.update({"local_model_path": ""})
                        self.ai_local.unload()
                        self.ai_local.set_custom_model_path(None)
                    raise RuntimeError("Pasta do modelo não encontrada no disco.")

                resolved = p.resolve()
                models_dir = self._local_models_dir()
                try:
                    models_dir_resolved = models_dir.resolve()
                except Exception:
                    models_dir_resolved = models_dir
                if resolved.parent == resolved:
                    raise RuntimeError("Caminho inválido para remoção.")
                if self._same_path(str(resolved), str(models_dir_resolved)):
                    raise RuntimeError("Não é permitido remover a pasta raiz de modelos.")
                if not (p / "model.bin").exists():
                    raise RuntimeError(
                        "A pasta informada não parece ser um modelo CTranslate2 "
                        "válido (model.bin ausente). Nada foi removido."
                    )

                catalog_match = None
                for entry in self.model_manager.CATALOG.values():
                    mp = self.model_manager.model_path(entry.model_id)
                    if mp and self._same_path(str(mp), str(resolved)):
                        catalog_match = entry

                self.ai_local.unload()
                try:
                    shutil.rmtree(p)
                except Exception as exc:
                    raise RuntimeError(f"Falha ao remover a pasta do modelo: {exc}")

                self.model_manager.unregister_installed_model_by_path(str(p))
                if catalog_match is not None:
                    catalog_match.installed = False
                    catalog_match.local_path = None
                    catalog_match.ct2_converted = False
                if cfg_path and self._same_path(cfg_path, str(resolved)):
                    config.update({"local_model_path": ""})
                    self.ai_local.set_custom_model_path(None)
                    local_ai = dict(config.get("local_ai", {}) or {})
                    self.ai_local.set_config({
                        **local_ai,
                        "enabled": bool(config.get("local_ai_enabled", False)),
                        "custom_model_path": None,
                    })
                return {"removed": True, "model_id": mid, "path": str(resolved)}

            if mid in self.model_manager.CATALOG:
                mp = self.model_manager.model_path(mid)
                result = self.model_manager.remove_model(mid)
                if not result["ok"]:
                    raise RuntimeError(result["error"])
                if mp:
                    self.model_manager.unregister_installed_model_by_path(str(mp))
                if cfg_path and mp and self._same_path(cfg_path, str(mp)):
                    config.update({"local_model_path": ""})
                    self.ai_local.set_custom_model_path(None)
                return {"removed": True, "model_id": mid}

            repo_id = self.model_manager.resolve_custom_repo_id(mid) or mid
            reg = self.model_manager.get_custom_model(repo_id)
            if reg is None and repo_id not in self.model_manager.CATALOG:
                raise RuntimeError(
                    "Nenhum modelo instalado encontrado para remover."
                )
            result = self.model_manager.remove_custom_model(repo_id)
            if not result["ok"]:
                raise RuntimeError(result["error"])
            if reg and reg.get("local_path") and cfg_path and self._same_path(cfg_path, reg["local_path"]):
                config.update({"local_model_path": ""})
                self.ai_local.set_custom_model_path(None)
            return {"removed": True, "model_id": mid, "repo_id": repo_id}

        return self._wrap(_remove, lock=False)

    @staticmethod
    def _same_path(a: str, b: str) -> bool:
        try:
            return str(Path(a).resolve()).lower() == str(Path(b).resolve()).lower()
        except Exception:
            return str(a).strip().lower() == str(b).strip().lower()

    def search_hf_models(
        self,
        search: Optional[str] = None,
        author: Optional[str] = None,
        task: Optional[str] = None,
        limit: int = 50,
    ):
        """
        Busca modelos no Hugging Face Hub para o browser de modelos.
        Retorna dict com ok, data (lista de modelos), error.
        """
        def _search():
            try:
                results = self.model_manager.search_hf_models(
                    search=search,
                    author=author,
                    task=task,
                    limit=limit,
                )
                for item in results:
                    text = (
                        (item.get("model_id") or "") + " "
                        + " ".join(item.get("tags") or [])
                    ).lower()
                    if "m2m100" in text or "m2m_100" in text:
                        item["compatibility"] = "untested"
                        item["compatibility_reason"] = (
                            "Família M2M100 — mesma arquitetura do modelo de "
                            "referência do motor local."
                        )
                    elif any(k in text for k in ("nllb", "marian", "mbart", "t5")):
                        item["compatibility"] = "untested"
                        item["compatibility_reason"] = (
                            "Arquitetura potencialmente compatível com CTranslate2; "
                            "não testada."
                        )
                    else:
                        item["compatibility"] = "incompatible"
                        item["compatibility_reason"] = (
                            "Compatibilidade não confirmada com o motor local "
                            "(prefira modelos da família M2M100)."
                        )
                return {"ok": True, "data": results, "error": None}
            except Exception as exc:
                return {"ok": False, "data": [], "error": str(exc)}

        return self._wrap(_search)

    def save_local_ai_config(self, settings: dict):
        """Salva e aplica as configurações da IA Local (habilitado, modelo, lote, idiomas)."""
        def _save():
            data = settings if isinstance(settings, dict) else {}
            config = self.project_manager.config
            local_ai = dict(config.get("local_ai", {}) or {})

            if data.get("model_id"):
                local_ai["model_id"] = data["model_id"]
            if "device" in data:
                dev = str(data.get("device") or "cpu").lower()
                local_ai["device"] = "cuda" if dev in ("cuda", "gpu") else "cpu"
            if data.get("compute_type"):
                local_ai["compute_type"] = data["compute_type"]
            if "batch_size" in data:
                try:
                    local_ai["batch_size"] = max(1, min(64, int(data["batch_size"])))
                except Exception:
                    pass
            if "source_language" in data or "source_lang" in data:
                local_ai["source_language"] = (
                    data.get("source_language")
                    or data.get("source_lang")
                    or "auto"
                )
            if "target_language" in data or "target_lang" in data:
                local_ai["target_language"] = (
                    data.get("target_language")
                    or data.get("target_lang")
                    or "pt"
                )

            enabled = bool(data.get("enabled", config.get("local_ai_enabled", False)))
            model_path = data.get("model_path", config.get("local_model_path", "")) or ""
            model_path = str(model_path).strip()
            if model_path:
                if not Path(model_path).exists():
                    raise ValueError(f"A pasta do modelo não existe: {model_path}")
                validation = self.model_manager.validate_model(model_path)
                if not validation.get("ok"):
                    raise ValueError(
                        "A pasta escolhida não contém um modelo CTranslate2 válido: "
                        + str(validation.get("error") or "modelo inválido")
                    )

            old_path = (config.get("local_model_path", "") or "").strip()
            config.update({
                "local_ai": local_ai,
                "local_ai_enabled": enabled,
                "local_model_path": model_path,
            })
            if old_path != model_path:
                self.ai_local.unload()
            self.ai_local.set_config({
                **local_ai,
                "enabled": enabled,
                "custom_model_path": model_path or None,
            })
            self.ai_local.set_enabled(enabled)
            return {
                "saved": True,
                "enabled": enabled,
                "model_path": model_path,
                "config": local_ai,
            }

        return self._wrap(_save)

    # ===================================================
    # IA Local - configuração persistente (habilitado, caminho)
    # ===================================================
    def get_local_ai_config(self):
        """Retorna configuracao completa da IA Local (habilitado, caminho, modelo instalado)."""
        def _get():
            config = self.project_manager.config
            local_ai = dict(config.get("local_ai", {}) or {})
            enabled = bool(config.get("local_ai_enabled", False))
            model_path = (config.get("local_model_path", "") or "").strip()
            model_id = local_ai.get("model_id", "m2m100_418m_int8") or "m2m100_418m_int8"

            effective_path = None
            installed = False
            validation = None

            if model_path:
                validation = self.model_manager.validate_model(model_path)
                installed = bool(validation.get("ok"))
                effective_path = model_path if installed else None
            if not effective_path and self.model_manager.is_installed(model_id):
                installed = True
                mp = self.model_manager.model_path(model_id)
                effective_path = str(mp) if mp else None

            # Mantém o motor sincronizado com a configuração persistida
            self.ai_local.set_config({
                **local_ai,
                "model_id": model_id,
                "enabled": enabled,
                "custom_model_path": model_path or None,
            })
            self.ai_local.set_enabled(enabled)

            model_name = ""
            if effective_path:
                entry = self._find_installed_local_entry("", effective_path)
                if entry:
                    model_name = entry.get("name") or ""
                if not model_name:
                    model_name = Path(effective_path).name

            installed_models = self._list_installed_local_models(effective_path or "")
            available_models = self._list_available_local_models()
            drives = self.model_manager.get_available_drives()

            return {
                "enabled": enabled,
                "model_path": model_path,
                "effective_path": effective_path,
                "installed": installed,
                "model_installed": installed,
                "model_id": model_id,
                "model_name": model_name,
                "validation": validation,
                "model_config": local_ai,
                "device": local_ai.get("device", "cpu"),
                "compute_type": local_ai.get("compute_type", "int8"),
                "batch_size": local_ai.get("batch_size", 32),
                "source_lang": local_ai.get("source_language", "auto"),
                "target_lang": local_ai.get("target_language", "pt"),
                "installed_models": installed_models,
                "available_models": available_models,
                "models_dir": str(self._local_models_dir()),
                "drives": drives,
            }

        return self._wrap(_get)

    def set_local_ai_enabled(self, enabled: bool):
        """Habilita ou desabilita a IA Local (persistente)."""
        def _set():
            config = self.project_manager.config
            config.update({
                "local_ai_enabled": bool(enabled),
            })
            self.ai_local.set_enabled(bool(enabled))
            return {"enabled": bool(enabled)}

        return self._wrap(_set)

    def set_local_model_path(self, path: str):
        """Define o caminho da pasta do modelo ativo (qualquer disco)."""
        def _set():
            target_path = (path or "").strip()
            config = self.project_manager.config

            if not target_path:
                old_path = (config.get("local_model_path", "") or "").strip()
                config.update({"local_model_path": ""})
                if old_path:
                    self.ai_local.unload()
                self.ai_local.set_custom_model_path(None)
                local_ai = dict(config.get("local_ai", {}) or {})
                self.ai_local.set_config({
                    **local_ai,
                    "enabled": bool(config.get("local_ai_enabled", False)),
                    "custom_model_path": None,
                })
                return {"path": "", "valid": False, "error": "Caminho vazio."}

            validation = self.model_manager.validate_model(target_path)
            if not validation.get("ok"):
                return {
                    "path": target_path,
                    "valid": False,
                    "error": validation.get("error"),
                }

            entry = self._find_installed_local_entry("", target_path)
            local_ai = dict(config.get("local_ai", {}) or {})
            if entry and entry.get("model_id"):
                local_ai["model_id"] = entry["model_id"]
            old_path = (config.get("local_model_path", "") or "").strip()
            config.update({
                "local_model_path": target_path,
                "local_ai": local_ai,
            })
            if old_path != target_path:
                self.ai_local.unload()
            self.ai_local.set_config({
                **local_ai,
                "enabled": bool(config.get("local_ai_enabled", False)),
                "custom_model_path": target_path,
            })
            return {
                "path": target_path,
                "valid": True,
                "error": None,
            }

        return self._wrap(_set)

    def get_translation_cache_folder(self) -> str:
        """Retorna a pasta de cache de tradução salva (pode estar vazia)."""
        def _get():
            config = self.project_manager.config
            return {"path": config.get("translation_cache_folder", "") or ""}

        return self._wrap(_get, lock=False)

    def set_translation_cache_folder(self, path: str):
        """Define a pasta de cache de tradução (qualquer disco). Cria a pasta se necessário."""
        def _set():
            config = self.project_manager.config
            path = (path or "").strip()
            config.update({
                "translation_cache_folder": path,
            })
            if path:
                try:
                    Path(path).mkdir(parents=True, exist_ok=True)
                except Exception as exc:
                    return {"path": path, "ok": False, "error": str(exc)}
            return {"path": path, "ok": True}

        return self._wrap(_set)

    def pick_folder_for_model(self):
        """Abre seletor nativo de pasta do Windows para escolha do modelo."""
        def _pick():
            import webview
            result = webview.windows[0].create_file_dialog(
                webview.FOLDER_DIALOG
            )
            if not result:
                return {"ok": True, "data": None}
            return {"ok": True, "data": result[0]}

        return self._wrap(_pick, lock=False)

    def validate_model_path(self, path: str):
        """Valida se um caminho contem um modelo CTranslate2 valido."""
        def _validate():
            validation = self.model_manager.validate_model(path)
            return validation

        return self._wrap(_validate)

    def get_available_drives(self):
        """Lista unidades de disco disponiveis."""
        def _get():
            drives = self.model_manager.get_available_drives()
            return {"drives": drives}

        return self._wrap(_get)

    def install_local_model_to_path(self, model_id: str, target_path: str = "", force: bool = False):
        """
        Instala (baixa e converte) um modelo em caminho específico
        escolhido pelo usuário. Aceita model_id do catálogo ou repo_id/URL
        do Hugging Face. Não faz download automático.
        """
        def _install():
            return self._install_local_model_impl(
                model_id, target_path, force=bool(force)
            )

        return self._wrap(_install, lock=False)

    def cancel_model_installation(self, model_id: str):
        """Cancela download e/ou conversão de um modelo em andamento."""
        def _cancel():
            self.model_manager.cancel_download(model_id)
            self.model_manager.cancel_conversion(model_id)
            return {"cancelled": True, "model_id": model_id}

        return self._wrap(_cancel, lock=False)

    # ===================================================
    # Navegação: incorporar site oficial do Hugging Face
    # ===================================================
    def set_huggingface_html(self, html_content: str):
        """Armazena o conteúdo HTML local do TranslateVN para recarga posterior."""
        self._hf_return_html = html_content
        return {"ok": True}

    def load_huggingface_models(self, url: Optional[str] = None):
        """Carrega o site oficial do Hugging Face na janela principal do TranslateVN.

        Usa load_url() para navegar para https://huggingface.co/models dentro
        da mesma janela pywebview. Se `url` for informado, navega para essa
        URL (preserva pagina e filtros do Hugging Face). Como o WebView2 ocupa
        toda a area cliente da janela, uma barra de navegacao propria do
        TranslateVN e injetada via evaluate_js no documento carregado, ficando
        visivel acima do conteudo do Hugging Face (sem janela secundaria, sem
        iframe e sem recriar a janela). O site oficial e carregado inalterado;
        apenas adicionamos um overlay proprio da TranslateVN.
        """
        def _load():
            window = self._window_getter() if self._window_getter else None
            if window is None:
                return {"ok": False, "error": "Janela pywebview nao disponivel."}
            target_url = url or "https://huggingface.co/models"
            try:
                window.load_url(target_url)
                self._hf_browser_active = True
                # Barra de navegacao propria do TranslateVN, sobreposta ao
                # conteudo do Hugging Face. O WebView2 da pywebview ocupa
                # toda a area cliente da janela, entao a unica forma de
                # manter um controle do app visivel acima do site oficial
                # (sem janela secundaria, sem iframe e sem recriar a janela)
                # e injetar essa barra no documento carregado, via evaluate_js.
                # O site oficial e carregado inalterado; apenas adicionamos
                # um overlay proprio da TranslateVN.
                try:
                    self._inject_hf_toolbar(window)
                except Exception as inject_exc:
                    self.logger.warning(
                        "Falha ao injetar barra do TranslateVN no Hugging Face: %s",
                        inject_exc,
                    )
                return {"ok": True, "url": target_url}
            except Exception as exc:
                self.logger.error(f"Falha ao carregar Hugging Face: {exc}")
                self._hf_browser_active = False
                return {"ok": False, "error": str(exc)}

        return self._wrap(_load, lock=False)

    def _inject_hf_toolbar(self, window):
        """Injeta uma barra de navegação própria do TranslateVN no topo do
        documento do Hugging Face (carregado via load_url).

        O WebView2 da pywebview ocupa toda a área cliente da janela nativa,
        então não há como reservar uma faixa superior com HTML/CSS local:
        o documento do Hugging Face é o que preenche a janela. Por isso a
        barra é injetada via evaluate_js no próprio documento carregado,
        ficando visível acima do conteúdo do Hugging Face. O site oficial
        é carregado diretamente e sem alterações; só adicionamos um overlay
        próprio da TranslateVN."""
        js = r"""
(function tvnHFToolbar(){
  var id = 'tvn-hf-toolbar';
  var statusId = 'tvn-hf-status';
  var pageId = 'tvn-hf-page';
  function $ (sel){ return document.querySelector(sel); }

  function create(){
    if (document.getElementById(id)) { return; }
    if (!document.body || !document.documentElement) { setTimeout(create, 50); return; }

    // Remove status orfao de recriacoes anteriores (se houver).
    var oldStatus = document.getElementById(statusId);
    if (oldStatus && oldStatus.parentNode) { oldStatus.parentNode.removeChild(oldStatus); }

    // Barra fixa no topo, acima do conteudo do Hugging Face.
    var bar = document.createElement('div');
    bar.id = id;
    bar.setAttribute('aria-label', 'Navegacao TranslateVN');
    bar.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:2147483647;display:flex;align-items:center;gap:7px;padding:9px 12px;background:#1B1730;border:1px solid #332C55;border-bottom:none;border-radius:0 0 10px 10px;box-shadow:0 4px 16px rgba(0,0,0,0.45);font-family:Manrope,sans-serif;font-size:12.5px;color:#F1EEFB;';

    // Indicador da pagina atual do Hugging Face (somente informativo).
    var pageLabel = document.createElement('span');
    pageLabel.id = pageId;
    pageLabel.style.cssText = 'font-size:11px;color:#948FB8;font-family:Manrope,sans-serif;min-width:70px;text-align:right;';
    bar.appendChild(pageLabel);

    // Separador visual.
    var sep = document.createElement('span');
    sep.textContent = '|';
    sep.style.cssText = 'color:#332C55;margin:0 8px;font-size:12px;';
    bar.appendChild(sep);

    // Pequeno feedback de status abaixo da barra.
    var status = document.createElement('div');
    status.id = statusId;
    status.style.cssText = 'position:fixed;top:36px;left:0;right:0;z-index:2147483646;padding:6px 12px;font-family:Manrope,sans-serif;font-size:11px;color:#948FB8;display:none;pointer-events:none;';
    document.body.insertBefore(status, document.body.firstChild);

    function showStatus(msg, ms){
      status.textContent = msg;
      status.style.display = 'block';
      if(ms){ setTimeout(function(){ status.style.display = 'none'; }, ms); }
    }

    function setEnabled(btn, enabled){
      btn.disabled = !enabled;
      btn.style.opacity = enabled ? '1' : '0.45';
      btn.style.cursor = enabled ? 'pointer' : 'not-allowed';
    }

    function updatePageLabel(){
      try{
        var page = getPage();
        if(pageLabel) pageLabel.textContent = 'Pagina ' + page;
      }catch(e){}
    }

    // ---------- Navegacao dentro do Hugging Face (somente HF, nao toca no TranslateVN) ----------
    function getPage(){
      try{
        // Fonte da verdade: o parametro ?p=N na URL atual do Hugging Face.
        // O Hugging Face usa p 0-based (p=0 => pagina 1, p=1 => pagina 2, ...).
        // Exibimos/contamos em 1-based para o usuario.
        var p = new URLSearchParams(window.location.search).get('p');
        if (p === null || p === '') return 1;
        var n = parseInt(p, 10);
        if (isNaN(n) || n < 0) return 1;
        return n + 1;
      }catch(e){ return 1; }
    }

    function navigateToPageViaPython(displayPage){
      if(displayPage < 1) displayPage = 1;
      try{
        showStatus('Pagina ' + displayPage + ' do Hugging Face', 1000);
        // Navega via Python para que o WebView2 recarregue a pagina e o
        // Python re-injeite a barra do TranslateVN apos o carregamento,
        // evitando que a barra suma ao mudar de pagina.
        var url = new URL(window.location.href);
        var hfP = displayPage - 1; // HF usa p 0-based
        if (hfP <= 0) {
          url.searchParams.delete('p');
        } else {
          url.searchParams.set('p', String(hfP));
        }
        if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.load_huggingface_models === 'function'){
          window.pywebview.api.load_huggingface_models(url.toString());
        } else {
          window.location.href = url.toString();
        }
      }catch(e){
        showStatus('Nao foi possivel navegar para a pagina ' + displayPage, 2500);
      }
    }

    function refreshPageState(){
      try{
        var backBtn = $('#btnHfBack');
        var page = getPage();
        if(backBtn) setEnabled(backBtn, page > 1);
        updatePageLabel();
      }catch(e){}
    }

    function btn(label, css, onclick, idName){
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = label;
      if(idName) b.id = idName;
      b.style.cssText = 'border:1px solid #332C55;background:#191531;color:#F1EEFB;padding:6px 10px;border-radius:8px;cursor:pointer;font-family:Manrope,sans-serif;font-size:12.5px;font-weight:600;' + (css ? ';' + css : '');
      b.onclick = function(ev){
        ev.preventDefault();
        ev.stopImmediatePropagation();
        try{ onclick(); }catch(err){ showStatus('Erro: ' + (err && err.message ? err.message : String(err)), 2500); }
      };
      b.onmouseenter = function(){ this.style.borderColor = '#9C8FFF;'; };
      b.onmouseleave = function(){ this.style.borderColor = '#332C55;'; };
      bar.appendChild(b);
      return b;
    }

    btn('\u2190 Voltar ao TranslateVN', 'background:#3A3568;color:#9C8FFF;border-color:#9C8FFF;', function(){
      var attempt = function(){
        if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.load_translatevn_ui === 'function'){
          window.pywebview.api.load_translatevn_ui();
        } else {
          setTimeout(attempt, 60);
        }
      };
      attempt();
    }, 'btnHfReturn');

    var btnBack = btn('\u2190 P\u00e1gina anterior', '', function(){
      // Navega so dentro do Hugging Face (pagina anterior). Nao afeta o TranslateVN.
      navigateToPageViaPython(getPage() - 1);
    }, 'btnHfBack');

    var btnFwd = btn('Pr\u00f3xima p\u00e1gina \u2192', '', function(){
      // Navega so dentro do Hugging Face (proxima pagina). Nao afeta o TranslateVN.
      navigateToPageViaPython(getPage() + 1);
    }, 'btnHfForward');

    btn('\u21BB Atualizar', '', function(){
      // Recarrega a pagina atual do Hugging Face via Python (preserva a pagina e filtros),
      // e re-injeta a barra do TranslateVN apos o carregamento. Nao afeta o restante do app.
      try{
        showStatus('Atualizando Hugging Face...', 1000);
        if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.load_huggingface_models === 'function'){
          window.pywebview.api.load_huggingface_models(window.location.href);
        } else {
          window.location.href = window.location.href;
        }
      }catch(e){ showStatus('Nao foi possivel atualizar.', 2500); }
    }, 'btnHfRefresh');

    document.body.insertBefore(bar, document.body.firstChild);

    refreshPageState();

    // Re-afericao periodica leve por seguranca (recria a barra se sumir apos navegacao no HF).
    setInterval(function(){
      if (!document.getElementById(id)) { create(); }
      else { refreshPageState(); }
    }, 500);
  }

  if (document.readyState === 'loading'){
    document.addEventListener('DOMContentLoaded', create);
  } else {
    create();
  }
})();
"""
        window.evaluate_js(js)

    def load_translatevn_ui(self):
        """Recarrega a interface local do TranslateVN na mesma janela.

        Usa load_html() para restaurar o HTML local armazenado, saindo do
        contexto do Hugging Face e reabilitando a ponte pywebview.api.
        """
        def _load():
            self._hf_browser_active = False

            window = self._window_getter() if self._window_getter else None
            if window is None:
                return {"ok": False, "error": "Janela pywebview não disponível."}
            html = getattr(self, "_hf_return_html", None)
            if not html:
                return {"ok": False, "error": "HTML local não armazenado."}
            try:
                window.load_html(html)
                # Restaura a navegação para a tela de provedores (de onde o
                # usuário abriu "Explorar Modelos"). 'nav' só existe no HTML
                # local, que está sendo (re)carregado, então o script polla
                # até ela estar definida.
                try:
                    window.evaluate_js(
                        "(function tryNav(){"
                        "if(typeof nav==='function'){nav('providers');}"
                        "else{setTimeout(tryNav,50);}"
                        "})();"
                    )
                except Exception:
                    pass
                return {"ok": True}
            except Exception as exc:
                self.logger.error(f"Falha ao recarregar UI do TranslateVN: {exc}")
                return {"ok": False, "error": str(exc)}

        return self._wrap(_load, lock=False)

    def validate_model_integrity(self, model_path: str, expected_hashes: Optional[dict] = None):
        """Valida integridade de um modelo instalado, com SHA-256 opcional."""
        def _validate():
            result = self.model_manager.validate_model_with_sha256(
                model_path,
                expected_hashes=expected_hashes,
            )
            return result

        return self._wrap(_validate)

    def get_model_commit_hash(self, model_id: str):
        """Retorna o commit hash armazenado para um modelo instalado."""
        def _get():
            entry = self.model_manager.CATALOG.get(model_id)
            if not entry:
                return {"ok": False, "error": "Modelo não encontrado no catálogo."}
            return {
                "ok": True,
                "model_id": model_id,
                "commit_hash": entry.commit_hash,
                "installed": entry.installed,
                "local_path": str(entry.local_path) if entry.local_path else None,
            }

        return self._wrap(_get)

    # ===================================================
    # Hugging Face - compatibilidade e instalação
    # ===================================================
    def classify_hf_model_compatibility(self, model_id: str):
        """
        Classifica um modelo do Hugging Face quanto à compatibilidade
        com o mecanismo local do TranslateVN (CTranslate2).

        Retorna dict com:
          - compatibility: "tested" | "untested" | "incompatible" | "no_adapter"
          - compatibility_reason: explicação
          - model_id: id do modelo
        """
        def _classify():
            info = {
                "model_id": model_id,
                "tags": [],
                "task": "",
            }
            result = self.model_manager.classify_compatibility(info)
            return {
                "ok": True,
                "model_id": model_id,
                "compatibility": result.get("compatibility", "untested"),
                "compatibility_reason": result.get("compatibility_reason", ""),
            }

        return self._wrap(_classify)

    def install_hf_model(self, model_id: str, target_path: str):
        """
        Instala um modelo do Hugging Face com fluxo completo:
        download → conversão → validação → registro.

        Não faz download automático; só executa quando o usuário
        solicita explicitamente.

        Retorna dict com:
          - ok: bool
          - model_path: caminho do modelo instalado
          - commit_hash: revisão imutável do repositório
          - source_integrity_verified: bool
          - converted_model_validated: bool
          - already_installed: bool
          - error: mensagem de erro, se houver
        """
        def _install():
            # Busca hashes esperados da fonte confiável (se disponível)
            expected_hashes = self.model_manager.fetch_expected_hashes(
                model_id,
                revision=None,
            )

            result = self.model_manager.install_model_complete(
                model_id,
                target_dir_override=target_path,
                expected_hashes=expected_hashes,
            )
            if not result["ok"]:
                return result

            return {
                "ok": True,
                "model_path": result.get("model_path"),
                "commit_hash": result.get("commit_hash"),
                "source_integrity_verified": result.get(
                    "source_integrity_verified", False
                ),
                "converted_model_validated": result.get(
                    "converted_model_validated", False
                ),
                "already_installed": result.get("already_installed", False),
                "validation": result.get("validation"),
            }

        return self._wrap(_install, lock=False)

    # ===================================================
    # Hugging Face - modelo custom (repo_id arbitrário, não no CATALOG)
    # ===================================================
    def list_custom_hf_models(self):
        """Lista modelos custom do Hugging Face instalados via repo_id arbitrário."""
        def _get():
            models = self.model_manager.list_custom_models()
            return {"ok": True, "models": models, "error": None}
        return self._wrap(_get)

    def get_custom_hf_model(self, repo_id: str):
        """Retorna metadados de um modelo custom instalado pelo repo_id."""
        def _get():
            entry = self.model_manager.get_custom_model(repo_id)
            if not entry:
                return {"ok": False, "error": "Modelo custom não encontrado.", "model": None}
            return {"ok": True, "error": None, "model": entry}
        return self._wrap(_get)

    def install_custom_hf_model(self, repo_id: str, target_path: str):
        """
        Instala um modelo de um repo_id arbitrário do Hugging Face (não precisa
        estar no catálogo estático) com fluxo completo:
        download → conversão → validação → registro.

        Não faz download automático; só executa quando o usuário solicita.
        """
        def _install():
            result = self.model_manager.install_custom_hf_model(
                repo_id,
                target_path,
            )
            if not result["ok"]:
                return result
            return result

        return self._wrap(_install, lock=False)

    def remove_custom_hf_model(self, repo_id: str):
        """Remove um modelo custom instalado do disco."""
        def _remove():
            result = self.model_manager.remove_custom_model(repo_id)
            if not result["ok"]:
                raise RuntimeError(result["error"])
            return result
        return self._wrap(_remove, lock=False)

    # ===================================================
    # API Key (cofre seguro - nunca em texto puro)
    # ===================================================
    def save_api_key(self, provider: str, api_key: str):
        """Grava a API Key no cofre seguro (DPAPI/keyring)."""
        def _save():
            engine = self._engines.get("api")
            if not isinstance(engine, APIAIEngine):
                raise RuntimeError("Engine de API não disponível.")
            # Define o provedor antes de gravar a chave
            engine.set_config({"provider": provider})
            ok = engine.save_api_key(api_key)
            if not ok:
                raise RuntimeError("Falha ao gravar a chave no cofre seguro.")
            return {"saved": True, "provider": provider, "backend": credential_manager.storage_backend()}

        return self._wrap(_save, lock=False)

    def clear_api_key(self, provider: str):
        """Remove a API Key do cofre seguro."""
        def _clear():
            engine = self._engines.get("api")
            if not isinstance(engine, APIAIEngine):
                raise RuntimeError("Engine de API não disponível.")
            engine.set_config({"provider": provider})
            ok = engine.clear_api_key()
            if not ok:
                raise RuntimeError("Falha ao remover a chave do cofre seguro.")
            return {"cleared": True, "provider": provider}

        return self._wrap(_clear, lock=False)

    def test_api_connection(self, provider: str, model: str, base_url: str = ""):
        """Testa a conexão com o provedor de API configurado."""
        def _test():
            engine = self._engines.get("api")
            if not isinstance(engine, APIAIEngine):
                raise RuntimeError("Engine de API não disponível.")
            engine.set_config({
                "provider": provider,
                "model": model,
                "base_url": base_url,
            })
            ok, error = engine.test_connection()
            return {"ok": ok, "error": error}

        return self._wrap(_test, lock=False)

    # ===================================================
    # Utilitario: escolher pasta via dialogo nativo do SO

    # (evita usar <input type=file webkitdirectory>, que no
    # pywebview nao devolve caminho absoluto real do sistema)
    # ===================================================

    def pick_folder(self):

        import webview

        result = webview.windows[0].create_file_dialog(
            webview.FOLDER_DIALOG
        )

        if not result:
            return {"ok": True, "data": None}

        return {"ok": True, "data": result[0]}

    def quit_app(self):
        """Fecha a janela de verdade. window.close() do lado do
        JavaScript nao funciona dentro do pywebview (restricao do
        proprio motor de navegador embutido) -- por isso o botao
        'Sair' precisa passar por aqui, do lado do Python."""

        import webview

        def _close_later():
            webview.windows[0].destroy()

        # Roda numa thread separada com um pequeno delay: se a gente
        # chamar destroy() direto aqui, ainda dentro da propria
        # chamada de API que o JS esta aguardando, a resposta nunca
        # chega de volta pro JS (a janela some no meio do caminho).
        threading.Timer(0.15, _close_later).start()

        return {"ok": True, "data": None}

    def open_url(self, url: str):
        """Abre uma URL no navegador padrão do sistema operacional.
        Usado pela tela Sobre para abrir links externos (GitHub, Issues)
        sem depender do window.open() do pywebview, que não funciona
        para URLs externas na maioria das configurações."""
        import webbrowser
        webbrowser.open(url)
        return {"ok": True, "data": None}

    # ===================================================
    # Atualizacoes (via GitHub Releases -- core/updater.py)
    # ===================================================

    def get_app_version(self):
        """Devolve a versao atual do app, pra tela Sobre."""

        return self._wrap(lambda: APP_VERSION)

    def check_for_updates(self):
        """Checagem MANUAL (botao 'Verificar atualizacao'). Devolve
        o resultado direto pro JS, sem depender de eventos."""

        def _check():
            info = self.updater.check_for_update()
            self._update_info = info
            return info

        return self._wrap(_check, lock=False)

    def start_background_update_check(self):
        """Checagem AUTOMATICA, disparada uma vez pelo gui_main.py
        pouco depois do app abrir. Roda numa thread separada pra
        nao atrasar a primeira tela; se achar uma versao mais nova,
        avisa a UI via evento (window.onUpdateAvailable) em vez de
        devolver um valor de retorno normal."""

        def _run():
            info = self.updater.check_for_update()
            self._update_info = info
            if info.get("available"):
                self._push("onUpdateAvailable", info)

        threading.Thread(target=_run, daemon=True).start()

        return {"ok": True, "data": None}

    def download_update(self):
        """Baixa o instalador da ultima release em segundo plano,
        empurrando progresso incremental pro JS via
        onUpdateProgress ate terminar (onUpdateReady) ou falhar
        (onUpdateError)."""

        def _run():
            try:
                info = self._update_info or self.updater.check_for_update()
                self.logger.info(f"Download info: available={info.get('available')}, url={info.get('download_url')}")

                if not info.get("available") or not info.get("download_url"):
                    self._push("onUpdateError", {
                        "error": "Nenhuma atualizacao disponivel para baixar no momento."
                    })
                    return

                def _progress(downloaded, total):
                    self._push("onUpdateProgress", {
                        "downloaded": downloaded,
                        "total": total,
                        "percent": (
                            round(downloaded * 100 / total, 1) if total else None
                        )
                    })

                self.logger.info(f"Iniciando download do instalador: {info['download_url']}")
                installer_path = self.updater.download_installer(info["download_url"], _progress)
                self.logger.info(f"Instalador baixado com sucesso em: {installer_path}")

                self._push("onUpdateReady", {
                    "version": info.get("latest_version")
                })

            except Exception as error:
                self.logger.error(f"Erro ao baixar atualização: {str(error)}")
                self._push("onUpdateError", {"error": str(error)})

        threading.Thread(target=_run, daemon=True).start()

        return {"ok": True, "data": None}

    def install_update(self):
        """Dispara o instalador interativo (com interface visual)
        e fecha o app atual logo em seguida, pra liberar os arquivos
        que o Inno Setup precisa sobrescrever. O usuario vera a tela
        normal do instalador e podera clicar em 'Proximo', 'Instalar',
        etc. O proprio instalador reabre o app sozinho ao terminar
        (ver installer.iss)."""

        # Guarda explícita: só prossegue se o download foi concluído
        # com sucesso (updater._download_path preenchido por
        # download_installer). Evita reiniciar o app sem ter um
        # instalador válido em mãos.
        if not self.updater._download_path:
            msg = "O download ainda não foi concluído. Aguarde ou tente novamente."
            self.logger.error(msg)
            return {"ok": False, "error": msg}

        try:
            installer_path = self.updater._download_path
            self.logger.info(f"Iniciando instalação do arquivo: {installer_path}")
            self.updater.install_and_restart()
            self.logger.info("Processo de instalação disparado com sucesso")
        except Exception as error:
            error_msg = str(error)
            self.logger.error(f"Erro ao instalar: {error_msg}")
            return {"ok": False, "error": error_msg}

        import webview

        def _close_later():
            try:
                self.logger.info("Fechando aplicação para liberar arquivos")
                webview.windows[0].destroy()
            except Exception as e:
                self.logger.error(f"Erro ao fechar janela: {str(e)}")

        # Delay aumentado: o Inno Setup precisa de tempo para:
        # 1. Extrair arquivos
        # 2. Fechar a aplicação via mutex
        # 3. Sobrescrever os arquivos
        threading.Timer(2.0, _close_later).start()

        return {"ok": True, "data": None}

    # ===================================================
    # Plugins
    # ===================================================

    def list_plugins(self):
        """Lista todos os plugins instalados"""
        def _list():
            plugins = self.plugin_manager.list_plugins()
            return [
                {
                    "name": info.metadata.name,
                    "version": info.metadata.version,
                    "author": info.metadata.author,
                    "description": info.metadata.description,
                    "plugin_type": info.metadata.plugin_type,
                    "enabled": info.enabled,
                    "min_version": info.metadata.min_version,
                    "dependencies": info.metadata.dependencies,
                }
                for info in plugins
            ]
        return self._wrap(_list)

    def get_plugin_details(self, plugin_name: str):
        """Retorna detalhes completos de um plugin"""
        def _get():
            info = self.plugin_manager.get_plugin_info(plugin_name)
            if not info:
                raise RuntimeError(f"Plugin não encontrado: {plugin_name}")
            return {
                "name": info.metadata.name,
                "version": info.metadata.version,
                "author": info.metadata.author,
                "description": info.metadata.description,
                "plugin_type": info.metadata.plugin_type,
                "enabled": info.enabled,
                "path": str(info.path),
                "min_version": info.metadata.min_version,
                "dependencies": info.metadata.dependencies,
                "config_schema": info.metadata.config_schema,
                "config": info.instance.config if info.instance else {},
            }
        return self._wrap(_get)

    def install_plugin_github(self, repo_url: str):
        """Instala um plugin de um repositório GitHub"""
        def _install():
            success = self.plugin_manager.install_from_github(repo_url)
            if not success:
                raise RuntimeError("Falha ao instalar plugin. Verifique o link e tente novamente.")
            self.plugin_manager.discover_plugins()
            return {"message": "Plugin instalado com sucesso"}
        
        return self._wrap(_install, lock=False)

    def install_plugin_local(self, local_path: str):
        """Instala um plugin de uma pasta local"""
        def _install():
            success = self.plugin_manager.install_from_local(local_path)
            if not success:
                raise RuntimeError("Pasta inválida ou plugin.json não encontrado.")
            self.plugin_manager.discover_plugins()
            return {"message": "Plugin instalado com sucesso"}
        
        return self._wrap(_install, lock=False)

    def enable_plugin(self, plugin_name: str):
        """Ativa um plugin"""
        def _enable():
            success = self.plugin_manager.enable_plugin(plugin_name)
            if not success:
                raise RuntimeError(f"Erro ao ativar '{plugin_name}'. Verifique os logs.")
            return {"message": f"Plugin '{plugin_name}' ativado"}
        
        return self._wrap(_enable, lock=False)

    def disable_plugin(self, plugin_name: str):
        """Desativa um plugin"""
        def _disable():
            success = self.plugin_manager.disable_plugin(plugin_name)
            if not success:
                raise RuntimeError(f"Erro ao desativar '{plugin_name}'.")
            return {"message": f"Plugin '{plugin_name}' desativado"}
        
        return self._wrap(_disable, lock=False)

    def uninstall_plugin(self, plugin_name: str):
        """Desinstala um plugin"""
        def _uninstall():
            success = self.plugin_manager.uninstall_plugin(plugin_name)
            if not success:
                raise RuntimeError(f"Erro ao desinstalar '{plugin_name}'.")
            return {"message": f"Plugin '{plugin_name}' removido"}
        
        return self._wrap(_uninstall, lock=False)

    def update_plugin_config(self, plugin_name: str, config: dict):
        """Atualiza configurações de um plugin"""
        def _update():
            plugin = self.plugin_manager.get_plugin(plugin_name)
            if not plugin:
                raise RuntimeError("Plugin não ativado ou não encontrado.")
            plugin.config.update(config)
            config_file = plugin.plugin_dir / "config.json"
            plugin.save_config(config_file)
            return {"message": "Configuração atualizada"}
        
        return self._wrap(_update, lock=False)

    def reload_plugins(self):
        """Redescobre e recarrega plugins"""
        def _reload():
            self.plugin_manager.discover_plugins()
            return {"reloaded": True}
        
        return self._wrap(_reload, lock=False)

    # ===================================================
    # Compatibilidade com a UI (aliases / adaptadores)
    # ===================================================
    # A UI (ui/index.html) chama alguns nomes de método que não
    # existiam no backend Python. Estes adaptadores traduzem cada
    # chamada para os métodos já existentes, mantendo o formato
    # {ok, data/error} esperado pelo callApi() do JavaScript.

    def _ensure_project_open(self, project_name: str = None):
        """Garante que o projeto informado (ou o corrente) está aberto."""
        name = (project_name or "").strip()
        if not name:
            return self._require_current_project()

        current = self._current_project
        if current is not None and current.get("name") == name:
            return current

        project = self.project_manager.open(name)
        project_id = self.project_manager.get_id(name)
        if project_id is None:
            raise RuntimeError(
                "Este projeto não possui registro no banco de dados "
                "(foi criado por uma versão antiga?). Recrie o projeto."
            )
        project["id"] = project_id
        self._current_project = project

        # Mantém os idiomas do projeto sincronizados no motor ativo.
        engine = self.get_active_engine()
        if engine is not None:
            engine.set_source_language(project.get("language_original") or "auto")
            engine.set_target_language(
                project.get("language_translation", "pt_BR").split("_")[0]
            )
        return project

    def run_action(self, key: str, project_name: str = "", options: dict = None):
        """Despacha as ações do painel do projeto chamadas pela UI."""
        def _run():
            opts = options if isinstance(options, dict) else {}
            self._ensure_project_open(project_name)
            action = (key or "").strip().lower()

            if action == "detectar":
                result = self.detect()
            elif action == "extrair":
                result = self.extract()
            elif action == "ler":
                result = self.index_dialogues()
            elif action == "traduzir":
                result = self.translate()
            elif action == "gerar":
                result = self.generate_package()
            elif action == "aplicar":
                result = self.apply_translation(
                    create_backup=bool(opts.get("backup", True))
                )
            elif action == "remover":
                result = self.remove_translation()
            elif action == "revisar":
                raise ValueError(
                    "A ação 'revisar' é feita na própria interface."
                )
            else:
                raise ValueError(f"Ação desconhecida: {key}")

            if not isinstance(result, dict):
                return result
            if not result.get("ok"):
                raise RuntimeError(
                    result.get("error") or f"Falha ao executar a ação '{key}'."
                )
            return result.get("data")

        return self._wrap(_run, lock=False)

    def get_engines(self):
        """Devolve os motores de tradução no formato usado pela UI."""
        def _get():
            res = self.get_translation_engines()
            if not res.get("ok"):
                raise RuntimeError(
                    res.get("error") or "Falha ao carregar os motores."
                )
            data = dict(res.get("data") or {})
            active = data.get("active_engine")
            engines = data.get("engines") or []
            active_info = next(
                (e for e in engines if e.get("id") == active), None
            )
            if active_info is None:
                status = "Nenhum motor selecionado."
            else:
                ready = bool(active_info.get("is_ready"))
                status = f"{active_info.get('label') or active}: " + (
                    "pronto." if ready else "não configurado/pronto."
                )
            data["active"] = active
            data["status"] = status
            return data

        return self._wrap(_get, lock=False)

    def set_active_engine(self, name: str):
        """Define o motor ativo ('local' ou 'groq'), aplicando na hora."""
        def _set():
            engine_id = (name or "").strip().lower()
            if engine_id not in ("local", "groq"):
                raise ValueError(f"Motor de tradução desconhecido: {name}")

            config = self.project_manager.config
            if engine_id == "local":
                settings = dict(config.get("local_ai", {}) or {})
                custom_path = (config.get("local_model_path", "") or "").strip()
                if custom_path:
                    settings["custom_model_path"] = custom_path
                model_id = settings.get("model_id") or "m2m100_418m_int8"
                if model_id not in self.model_manager.CATALOG and not custom_path:
                    model_id = "m2m100_418m_int8"
                settings["model_id"] = model_id
                settings["enabled"] = bool(
                    config.get("local_ai_enabled", True)
                )
            else:
                settings = dict(config.get("groq_api", {}) or {})
                if not settings.get("instructions"):
                    settings["instructions"] = (
                        self.groq_api._default_instructions()
                    )
                if not settings.get("base_url"):
                    settings["base_url"] = "https://api.groq.com/openai/v1"

            res = self.save_translation_engine(engine_id, settings)
            if not res.get("ok"):
                raise RuntimeError(
                    res.get("error")
                    or f"Falha ao ativar o motor '{engine_id}'."
                )
            return res.get("data")

        return self._wrap(_set, lock=False)

    def get_groq_config(self):
        """Configuração da Groq no formato esperado pela UI."""
        def _get():
            config = self.project_manager.config
            groq_cfg = dict(config.get("groq_api", {}) or {})
            try:
                api_cfg = self.groq_api.get_config() or {}
            except Exception:
                api_cfg = {}

            base_url = (
                groq_cfg.get("base_url")
                or api_cfg.get("base_url")
                or "https://api.groq.com/openai/v1"
            )
            model = groq_cfg.get("model") or api_cfg.get("model") or ""

            instructions = groq_cfg.get("instructions")
            if instructions is None:
                instructions = api_cfg.get("instructions")
            if instructions is None:
                instructions = self.groq_api._default_instructions()

            source_lang = (
                groq_cfg.get("source_language")
                or api_cfg.get("source_language")
                or "auto"
            )
            target_lang = (
                groq_cfg.get("target_language")
                or api_cfg.get("target_language")
                or "pt"
            )

            try:
                has_key = bool((self.groq_api._get_api_key() or "").strip())
            except Exception:
                has_key = bool(groq_cfg.get("api_key_stored", False))

            models = []
            for cached in getattr(self.groq_api, "_available_models", []) or []:
                if isinstance(cached, dict):
                    models.append(cached)
                else:
                    models.append({"id": str(cached)})
            if model and not any(
                (m.get("id") or m.get("name")) == model
                for m in models if isinstance(m, dict)
            ):
                models.insert(0, {"id": model})

            return {
                "base_url": base_url,
                "model": model,
                "instructions": instructions,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "models": models,
                "has_key": has_key,
                "api_key_stored": bool(
                    groq_cfg.get("api_key_stored", has_key)
                ),
            }

        return self._wrap(_get, lock=False)

    def save_groq_config(self, payload: dict):
        """Salva a configuração da Groq enviada pela tela da UI."""
        def _save():
            data = payload if isinstance(payload, dict) else {}
            config = self.project_manager.config

            api_key = str(data.get("api_key") or "").strip()
            if api_key:
                res = self.save_groq_api_key(api_key)
                if not res.get("ok"):
                    raise RuntimeError(
                        res.get("error")
                        or "Falha ao salvar a API Key da Groq."
                    )

            current = dict(config.get("groq_api", {}) or {})
            updated = dict(current)

            if str(data.get("base_url") or "").strip():
                updated["base_url"] = str(data["base_url"]).strip()
            if "model" in data:
                updated["model"] = str(data.get("model") or "").strip()
            if "instructions" in data:
                updated["instructions"] = str(
                    data.get("instructions") or ""
                )
            if "source_lang" in data or "source_language" in data:
                updated["source_language"] = str(
                    data.get("source_lang")
                    or data.get("source_language")
                    or "auto"
                )
            if "target_lang" in data or "target_language" in data:
                updated["target_language"] = str(
                    data.get("target_lang")
                    or data.get("target_language")
                    or "pt"
                )
            if api_key:
                updated["api_key_stored"] = True

            engine_settings = {
                "model": updated.get("model", ""),
                "base_url": updated.get("base_url")
                or "https://api.groq.com/openai/v1",
                "api_key_stored": bool(updated.get("api_key_stored", False)),
                "instructions": updated.get("instructions")
                or self.groq_api._default_instructions(),
                "source_language": updated.get("source_language", "auto"),
                "target_language": updated.get("target_language", "pt"),
            }

            config.update({"groq_api": updated})
            if config.get("translation_engine") == "groq":
                config.update({
                    "translation_engine_settings": engine_settings,
                })
            self.groq_api.set_config(engine_settings)
            return {"saved": True, "config": engine_settings}

        return self._wrap(_save, lock=False)

    def list_groq_models(self):
        """Lista os modelos da Groq como array (formato usado pela UI)."""
        def _list():
            res = self.get_groq_models()
            if not res.get("ok"):
                raise RuntimeError(
                    res.get("error") or "Falha ao listar modelos da Groq."
                )
            data = res.get("data") or {}
            if not data.get("ok"):
                raise RuntimeError(
                    data.get("error")
                    or "Não foi possível listar os modelos da Groq."
                )
            models = data.get("models") or []
            normalized = []
            for m in models:
                if isinstance(m, dict):
                    normalized.append(m)
                else:
                    normalized.append({"id": str(m)})
            return normalized

        return self._wrap(_list, lock=False)

    def set_language_override(self, project_name: str, code: str):
        """Salva o idioma de origem sobrescrito para o projeto."""
        def _set():
            self._ensure_project_open(project_name)
            res = self.update_project_language((code or "").strip())
            if not res.get("ok"):
                raise RuntimeError(
                    res.get("error") or "Falha ao salvar o idioma."
                )
            return res.get("data")

        return self._wrap(_set, lock=False)

    def save_dialogue(self, project_name: str, dialogue_id, translated: str):
        """Salva a tradução editada de um diálogo (tela de revisão)."""
        def _save():
            self._ensure_project_open(project_name)
            res = self.update_dialogue(dialogue_id, translated)
            if not res.get("ok"):
                raise RuntimeError(
                    res.get("error") or "Falha ao salvar o diálogo."
                )
            return res.get("data")

        return self._wrap(_save, lock=False)

    def list_translation_memory(self, project_name: str = "", term: str = ""):
        """Lista/pesquisa a memória de tradução do projeto."""
        def _list():
            self._ensure_project_open(project_name)
            query = (term or "").strip()
            if query:
                res = self.search_translation_memory(query)
            else:
                res = self.get_translation_memory()
            if not res.get("ok"):
                raise RuntimeError(
                    res.get("error")
                    or "Falha ao carregar a memória de tradução."
                )
            rows = res.get("data") or []
            out = []
            for row in rows:
                item = dict(row)
                item["source"] = row.get("original", "")
                item["target"] = row.get("translated", "")
                out.append(item)
            return out

        return self._wrap(_list, lock=False)

    def clear_translation_memory(self):
        """Limpa toda a memória de tradução (útil se houver entradas ruins)."""
        def _clear():
            self.project_manager.clear_translation_memory()
            return {"cleared": True}

        return self._wrap(_clear, lock=False)

    def toggle_plugin(self, name: str, enabled: bool = True):
        """Alias usado pela UI para ativar/desativar um plugin."""
        if enabled:
            return self.enable_plugin(name)
        return self.disable_plugin(name)

    def remove_plugin(self, name: str):
        """Alias usado pela UI para desinstalar um plugin."""
        return self.uninstall_plugin(name)

    def start_update_download(self):
        """Alias usado pela UI para baixar a atualização em segundo plano."""
        res = self.download_update()
        if isinstance(res, dict) and res.get("ok"):
            return {"ok": True, "data": {"started": True}}
        return res

    def exit_app(self):
        """Alias usado pela UI para fechar o aplicativo."""
        return self.quit_app()

    # ===================================================

    def _require_current_project(self):

        if self._current_project is None:
            raise RuntimeError("Nenhum projeto aberto.")

        return self._current_project