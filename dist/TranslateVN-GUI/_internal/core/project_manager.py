"""
project_manager.py

Gerencia os projetos do Translate VN.
"""

from pathlib import Path
from datetime import datetime
import json

from core.database import Database
from core.logger import Logger
from core.config_manager import ConfigManager


class ProjectManager:

    def __init__(self):

        self.logger = Logger()
        self.config = ConfigManager()

        projects_folder = Path(
            self.config.get("projects_folder")
        )

        projects_folder.mkdir(
            parents=True,
            exist_ok=True
        )

        self.projects_folder = projects_folder

        self.database = Database()

        self.database.initialize()

    def create(self,
               name: str,
               engine: str,
               version: str,
               game_path: str,
               original_language: str = "",
               translation_language: str = "pt_BR"):

        project_folder = self.projects_folder / name

        if project_folder.exists():

            raise FileExistsError(
                f"O projeto '{name}' já existe."
            )

        project_folder.mkdir()

        (project_folder / "backups").mkdir()

        (project_folder / "exports").mkdir()

        (project_folder / "temp").mkdir()

        created_at = datetime.now().isoformat()

        project_data = {

            "name": name,
            "engine": engine,
            "version": version,
            "game_path": game_path,
            "language_original": original_language,
            "language_translation": translation_language,
            "created_at": created_at

        }

        with open(
            project_folder / "project.json",
            "w",
            encoding="utf-8"
        ) as file:

            json.dump(
                project_data,
                file,
                indent=4,
                ensure_ascii=False
            )

        self.database.execute(

            """
            INSERT INTO projects(

                name,
                engine,
                version,
                game_path,
                language_original,
                language_translation,
                created_at,
                updated_at

            )

            VALUES(?,?,?,?,?,?,?,?)

            """,

            (

                name,
                engine,
                version,
                game_path,
                original_language,
                translation_language,
                created_at,
                created_at

            )

        )

        self.logger.info(
            f"Projeto '{name}' criado."
        )

        return project_folder

    def open(self, name: str):

        project = self.projects_folder / name

        if not project.exists():

            raise FileNotFoundError(
                "Projeto não encontrado."
            )

        with open(
            project / "project.json",
            "r",
            encoding="utf-8"
        ) as file:

            data = json.load(file)

        self.logger.info(
            f"Projeto '{name}' aberto."
        )

        return data

    def list_projects(self):

        projects = []

        # Lê do banco de dados como fonte da verdade (evita pastas órfãs
        # que permanecem no sistema de arquivos após exclusão ou falha
        # parcial do delete).
        try:
            rows = self.database.fetch_all(
                """
                SELECT name, engine, version, game_path,
                       language_original, language_translation,
                       created_at, updated_at
                FROM projects
                ORDER BY updated_at DESC
                """
            )
            for r in rows:
                d = dict(r)
                projects.append(
                    {
                        "name": d["name"],
                        "engine": d["engine"],
                        "version": d["version"],
                        "game_path": d["game_path"],
                        "language_original": d["language_original"],
                        "language_translation": d["language_translation"],
                        "created_at": d["created_at"],
                        "updated_at": d["updated_at"],
                    }
                )
        except Exception:
            # Fallback: se o banco não estiver disponível, lê do sistema
            # de arquivos (comportamento anterior).
            for folder in self.projects_folder.iterdir():
                if folder.is_dir():
                    project_file = folder / "project.json"
                    if project_file.exists():
                        with open(
                            project_file,
                            "r",
                            encoding="utf-8",
                        ) as file:
                            projects.append(json.load(file))

        return projects

    def delete(self, name: str):

        import shutil

        project = self.projects_folder / name

        if not project.exists():

            raise FileNotFoundError(
                "Projeto não encontrado."
            )

        shutil.rmtree(project)

        self.database.execute(

            "DELETE FROM projects WHERE name=?",

            (name,)

        )

        self.logger.warning(
            f"Projeto '{name}' removido."
        )

    def exists(self, name: str):

        return (
            self.projects_folder / name
        ).exists()

    def get_id(self, name: str):
        """Retorna o id do projeto no banco de dados (necessário para o CRUD de diálogos)."""

        return self.database.get_project_id(name)

    def get_folder(self, name: str) -> Path:

        return self.projects_folder / name

    def get_temp_folder(self, name: str, cache_folder: str | None = None) -> Path:

        # Quando o usuário definiu uma pasta de cache de tradução (qualquer
        # disco, ex: D:\), usamos ela como base para não poluir o C:\. Criamos
        # uma subpasta por projeto dentro do cache para não misturar projetos.
        if cache_folder:
            base = Path(cache_folder)
            folder = base / name / "temp"
        else:
            folder = self.get_folder(name) / "temp"

        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def get_exports_folder(self, name: str) -> Path:

        folder = self.get_folder(name) / "exports"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def get_backups_folder(self, name: str) -> Path:

        folder = self.get_folder(name) / "backups"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    # ===================================================
    # CRUD de diálogos (wrappers do Database, para o resto
    # da aplicação não precisar acessar o banco diretamente)
    # ===================================================

    def save_dialogues(self, project_id: int, dialogues: list):
        """Substitui os diálogos do projeto pelos recém extraídos."""

        self.database.clear_dialogues(project_id)

        self.database.insert_dialogues_bulk(project_id, dialogues)

        return self.load_dialogues(project_id)

    def load_dialogues(self, project_id: int, status: str = None):

        rows = self.database.get_dialogues_by_project(project_id, status)

        dialogues = []

        for row in rows:

            file_path, _, line = row["character"].rpartition(":")

            dialogues.append({
                "id": row["id"],
                "file": file_path,
                "line": int(line) if line.isdigit() else 0,
                "original": row["original"],
                "translated": row["translated"] or "",
                "status": row["status"]
            })

        return dialogues

    def count_dialogues_by_status(self, project_id: int):

        return self.database.count_dialogues_by_status(project_id)

    def update_dialogue_translation(
        self,
        dialogue_id: int,
        translated: str,
        status: str = "translated"
    ):

        self.database.update_dialogue(dialogue_id, translated, status)

    def update_dialogues_translations_bulk(self, updates: list):
        """updates: lista de tuplas (translated, status, dialogue_id)."""

        self.database.update_dialogues_bulk(updates)

    def delete_dialogue(self, dialogue_id: int):

        self.database.delete_dialogue(dialogue_id)

    def get_dialogue(self, dialogue_id: int):

        row = self.database.get_dialogue(dialogue_id)

        if row is None:
            return None

        file_path, _, line = row["character"].rpartition(":")

        return {
            "id": row["id"],
            "file": file_path,
            "line": int(line) if line.isdigit() else 0,
            "original": row["original"],
            "translated": row["translated"] or "",
            "status": row["status"]
        }

    def restore_dialogue(self, dialogue_id: int):

        self.database.restore_dialogue(dialogue_id)

    def reset_all_translations(self, project_id: int) -> int:
        """Marca todos os diálogos do projeto como 'pending' para
        re-tradução completa. Retorna a quantidade de linhas afetadas."""

        return self.database.reset_all_translations(project_id)

    # ===================================================
    # CRUD de idiomas
    # ===================================================

    def add_language(self, code: str, name: str):

        language_id = self.database.insert_language(code, name)

        self.logger.info(f"Idioma '{name}' ({code}) adicionado.")

        return language_id

    def list_languages(self):

        rows = self.database.get_languages()

        return [dict(row) for row in rows]

    def edit_language(self, language_id: int, code: str, name: str):

        self.database.update_language(language_id, code, name)

        self.logger.info(f"Idioma #{language_id} atualizado.")

    def remove_language(self, language_id: int):

        self.database.delete_language(language_id)

        self.logger.warning(f"Idioma #{language_id} removido.")

    def set_default_language(self, code: str):

        self.database.set_setting("default_language", code)

        self.logger.info(f"Idioma padrão definido: {code}")

    def get_default_language(self):

        return self.database.get_setting("default_language", "pt_BR")

    def update_project(self, name: str, **updates):

        """Atualiza campos de um projeto existente (ex: language_original)."""

        project_id = self.get_id(name)

        if project_id is None:

            raise RuntimeError(

                f"Projeto '{name}' não encontrado no banco de dados."

            )

        self.database.update_project(project_id, **updates)

        self.logger.info(

            f"Projeto '{name}' atualizado: {', '.join(updates)}"

        )

    # ===================================================
    # Memória de tradução
    # ===================================================

    def save_translation_memory(
        self,
        original: str,
        translated: str,
        source_lang: str | None,
        target_lang: str
    ):
        self.database.save_translation_memory(
            original, translated, source_lang, target_lang
        )

    def save_translation_memory_bulk(self, entries: list):
        """Salva várias traduções na memória com um único commit."""
        self.database.save_translation_memory_bulk(entries)

    def clear_translation_memory(self):
        """Remove todas as entradas da memória de tradução."""
        self.database.clear_translation_memory()

    def get_translation_memory(
        self,
        original: str,
        source_lang: str | None,
        target_lang: str
    ):
        return self.database.get_translation_memory(
            original, source_lang, target_lang
        )

    def get_all_translation_memory(
        self,
        source_lang: str | None = None,
        target_lang: str | None = None
    ):
        return self.database.get_all_translation_memory(
            source_lang, target_lang
        )

    def search_translation_memory(
        self,
        query_text: str,
        source_lang: str | None,
        target_lang: str | None
    ):
        return self.database.search_translation_memory(
            query_text, source_lang, target_lang
        )
