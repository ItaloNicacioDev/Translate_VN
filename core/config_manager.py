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
        # Provedor de tradução ativo (ver core/translator.py ->
        # Translator.PROVIDERS pra lista completa). "google" é o
        # padrão porque não exige nenhuma chave configurada.
        "translation_provider": "google",
        # Se True, troca automaticamente pro próximo provedor da
        # lista abaixo quando o provedor ativo parece ter bloqueado
        # as requisições (ex: Google bloqueia depois de um volume
        # grande de traduções em pouco tempo).
        "translation_fallback_enabled": True,
        "translation_fallback_order": ["google", "mymemory"],
        # Configurações por provedor (principalmente chaves de API),
        # indexado pelo id do provedor: {"deepl": {"api_key": "..."}}
        "translation_provider_settings": {},
        # Engine de tradução ativo: "google" | "local" | "api"
        "translation_engine": "google",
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
        # Configurações do motor por API (IA online)
        "api_ai": {
            "provider": "openai",
            "model": "gpt-3.5-turbo",
            "base_url": "",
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