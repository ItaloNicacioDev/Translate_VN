"""
gui_main.py

Ponto de entrada do Translate VN em modo GUI (desktop, via
pywebview). O main.py original (CLI) continua existindo e
funcionando exatamente como antes -- este e' um segundo ponto de
entrada, para quem preferir a interface grafica.

Para rodar em modo desenvolvimento:
    python gui_main.py

Para gerar o .exe da GUI, veja build_gui.bat.
"""

import sys
import os
import threading

import webview

# Sincroniza a versao entre VERSION (raiz) e core/version.py
# antes de qualquer coisa que use APP_VERSION
from core.version_sync import sync_if_needed
sync_if_needed()

from gui_api import Api, attach_gui_log_handler


def _register_app_mutex():
    """Cria o mesmo mutex nomeado que installer.iss usa em
    AppMutex (=TranslateVNAppMutex). Isso permite que o Inno Setup
    detecte que o app esta rodando e feche/reabra ele sozinho
    durante uma atualizacao (CloseApplications/RestartApplications),
    mesmo se o instalador for aberto manualmente em vez de pelo
    updater interno (Configuracoes > Atualizacoes)."""

    if sys.platform != "win32":
        return

    try:
        import ctypes
        ctypes.windll.kernel32.CreateMutexW(None, False, "TranslateVNAppMutex")
    except Exception:
        pass


def resource_path(relative_path: str) -> str:
    """Resolve caminho de recursos (ui/index.html) tanto rodando
    via 'python gui_main.py' quanto congelado em .exe (onefile),
    onde os arquivos de dados ficam em sys._MEIPASS."""

    base_path = getattr(sys, "_MEIPASS", None)

    if base_path is None:
        base_path = os.path.dirname(os.path.abspath(__file__))

    return os.path.join(base_path, relative_path)


def main():

    _register_app_mutex()

    api = Api()

    # Carrega o HTML como texto e injeta via html= (argumento nomeado),
    # nao como url=. Quando o WebView2 carrega um file:// local, a
    # ponte pywebview.api nao e' injetada e window.pywebview.api fica
    # undefined -- daí nenhum botao funcionar. Com html= a ponte e'
    # injetada corretamente e a UI conversa com o backend Python.
    # Nao usamos servidor HTTP local para evitar problemas de
    # firewall/antivirus/bloqueio de rede no ambiente do usuario.
    html_path = resource_path(os.path.join("ui", "index.html"))
    with open(html_path, "r", encoding="utf-8") as f:
        html_content = f.read()

    window = webview.create_window(
        "Translate VN",
        html=html_content,
        js_api=api,
        width=1180,
        height=760,
        min_size=(860, 600)
    )

    # O handler de log e o push de progresso da Api precisam da
    # instancia da janela, que so' existe depois do create_window
    # acima -- por isso get_window e' uma funcao (lazy), nao a
    # janela direto.
    attach_gui_log_handler(lambda: window, api)
    api.set_window_getter(lambda: window)

    # Armazena o HTML local para permitir recarga depois de navegar
    # para o site oficial do Hugging Face.
    api.set_huggingface_html(html_content)

    # Checa por atualizacoes em segundo plano pouco depois de abrir
    threading.Timer(2.0, api.start_background_update_check).start()

    webview.start()


if __name__ == "__main__":
    main()
