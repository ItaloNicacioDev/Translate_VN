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
import http.server
import socketserver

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


def _serve_ui_local(ui_dir: str) -> str:
    """Sobe um servidor HTTP local em porta livre servindo o
    diretorio ui_dir e devolve a URL do index.html.

    Necessario porque carregar o index.html como file:// (url=)
    impede a injeção da ponte pywebview.api pelo WebView2. Sem a
    ponte, window.pywebview.api fica undefined e nenhum botao da
    UI funciona. Servir via http://localhost:PORT/ faz a ponte
    ser injetada corretamente e os botoes passam a conversar com
    o backend Python.
    """

    class _Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=ui_dir, **kwargs)

        def log_message(self, format, *args):
            pass

    # Encontra uma porta livre
    with socketserver.TCPServer(("127.0.0.1", 0), _Handler) as httpd:
        port = httpd.server_address[1]

    # Reabre o servidor na porta encontrada
    httpd = socketserver.TCPServer(("127.0.0.1", port), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    return "http://127.0.0.1:{}/index.html".format(port)


def main():

    _register_app_mutex()

    api = Api()

    # Servir o index.html via HTTP local para que a ponte
    # pywebview.api seja injetada corretamente pelo WebView2.
    ui_dir = resource_path("ui")
    html_url = _serve_ui_local(ui_dir)

    window = webview.create_window(
        "Translate VN",
        html_url,
        js_api=api,
        width=1180,
        height=760,
        min_size=(860, 600)
    )

    # O handler de log e o push de progresso da Api precisam da
    # instancia da janela, que so' existe depois do create_window
    # acima -- por isso get_window e' uma funcao (lazy), nao a
    # janela direto.
    attach_gui_log_handler(lambda: window)
    api.set_window_getter(lambda: window)

    # Checa por atualizacoes em segundo plano pouco depois de abrir
    threading.Timer(2.0, api.start_background_update_check).start()

    webview.start()


if __name__ == "__main__":
    main()
