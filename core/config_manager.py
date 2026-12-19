"""
config_manager.py

Gerencia todas as configurações da aplicação.
"""

from pathlib import Path
import json


class ConfigManager:

    DEFAULT_CONFIG = {
        "language": "pt_BR",
        "theme": "dark",
        "projects_folder": "projects",
        "backups_folder": "backups",
        "exports_folder": "exports",
        "temp_folder": "temp",
        "auto_backup": True,
        "auto_save": True,
        "log_level": "INFO",
        # Caminho para o unrpyc.py (não existe pacote pip oficial,
        # então o usuário aponta onde baixou o script do GitHub:
        # https://github.com/CensoredUsername/unrpyc
        "unrpyc_path": "",
        # Engine de tradução ativo: "local" | "groq" | null (não selecionado)
        "translation_engine": None,
        # Configurações específicas do engine ativo
        "translation_engine_settings": {},
        # Configurações do motor local (IA offline)
        "local_ai": {
            "model_id": "m2m100_418m_int8",
            "device": "cpu",
            "compute_type": "int8",
            "batch_size": 8,
            "source_language": "auto",
            "target_language": "pt",
        },
        # IA Local habilitada/desabilitada pelo usuário (controle persistente)
        "local_ai_enabled": False,
        # Caminho da pasta onde o modelo está instalado (escolhido pelo usuário)
        "local_model_path": "",
        # Pasta de cache de tradução (arquivos temporários, memória, etc.)
        # escolhida pelo usuário para não poluir o disco C:\. Vazia = padrão do app.
        "translation_cache_folder": "",
        # Configurações do motor por API - Groq (IA online)
        "groq_api": {
            "model": "",
            "base_url": "https://api.groq.com/openai/v1",
            "api_key_stored": False,
            "instructions": "",
            "source_language": "auto",
            "target_language": "pt",
        },
    }

    def __init__(self, config_file: str = "config.json"):

        self.config_path = Path(config_file)

        if not self.config_path.exists():
            self.reset()

        self.load()

    def load(self):

        with open(self.config_path, "r", encoding="utf-8") as file:
            self.config = json.load(file)

        return self.config

    def save(self):

        with open(self.config_path, "w", encoding="utf-8") as file:
            json.dump(
                self.config,
                file,
                indent=4,
                ensure_ascii=False
            )

    def get(self, key, default=None):

        return self.config.get(key, default)

    def set(self, key, value):

        self.config[key] = value
        self.save()

    def update(self, data: dict):

        self.config.update(data)
        self.save()

    def reset(self):

        self.config = self.DEFAULT_CONFIG.copy()
        self.save()

    def all(self):

        return self.config
