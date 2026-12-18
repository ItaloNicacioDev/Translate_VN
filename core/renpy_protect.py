"""
core/renpy_protect.py

Proteção compartilhada de estruturas Ren'Py para todos os motores
de tradução (Google, IA Local, IA por API).

Antes de enviar um texto para qualquer motor de tradução, trechos que
NUNCA devem ser traduzidos ou modificados são substituídos por
placeholders únicos. Depois da tradução, os placeholders são restaurados
para os valores originais, garantindo integridade total dos arquivos .rpy.

Elementos preservados:
  - aspas escapadas (\")
  - quebras de linha escapadas (\n)
  - barras invertidas escapadas (\\)
  - tags Ren'Py: {b}, {/b}, {size=+2}, {color=#ffffff}...
  - interpolação Ren'Py: [player_name], [item_count]...
  - variáveis e placeholders: $ variável

Não altere este arquivo sem atualizar os testes correspondentes.
"""

from __future__ import annotations

import re
from typing import List, Tuple


# Ordem importa: aspas escapadas primeiro, depois \n, \\,
# depois tags {..} e interpolações [..].
# Cada alternativa captura um trecho inteiro a ser preservado.
_PROTECTED_PATTERN = re.compile(
    r'\\"'            # aspas escapadas: \"
    r'|\\n'           # quebra de linha escapada: \n
    r'|\\\\'           # barra invertida escapada: \\
    r'|\{[^{}]*\}'     # tags Ren'Py: {b}, {/b}, {size=+2}, {color=#ffffff}...
    r'|\[[^\]]*\]'     # interpolação Ren'Py: [player_name]
    r'|\$ [A-Za-z_]\w*'  # variáveis Ren'Py com espaço: $ vida_atual, $ nome
    r'|\$[A-Za-z_]\w*'   # variáveis Ren'Py sem espaço: $vida_atual, $nome
)

# Placeholder feito só de letras/números, sem espaços ou pontuação,
# pra parecer uma "palavra desconhecida" pro tradutor e assim ter mais
# chance de sair ilesa da tradução.
_PLACEHOLDER_RE = re.compile(r'tvnph(\d+)end', re.IGNORECASE)


def protect(text: str) -> Tuple[str, List[str]]:
    """
    Substitui trechos sensíveis por placeholders antes de mandar pro
    tradutor. Retorna (texto_protegido, lista_de_trechos_originais).

    A lista de trechos originais está na mesma ordem dos placeholders
    (índice 0 = tvnph0end, índice 1 = tvnph1end, etc.).
    """
    protected: List[str] = []

    def _replace(match) -> str:
        protected.append(match.group(0))
        return f"tvnph{len(protected) - 1}end"

    protected_text = _PROTECTED_PATTERN.sub(_replace, text)
    return protected_text, protected


def restore(text: str, protected: List[str]) -> str:
    """
    Reverte os placeholders para os trechos originais, depois que o
    texto já voltou traduzido.
    """
    if not protected:
        return text

    def _replace(match) -> str:
        index = int(match.group(1))
        if 0 <= index < len(protected):
            return protected[index]
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, text)


__all__ = ["protect", "restore"]
