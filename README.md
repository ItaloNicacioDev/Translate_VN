# Translate VN

**Versão 2.0 — BETA** 🚀

Ferramenta de tradução de **Visual Novels (Ren'Py)** com inteligência artificial.  
Translate VN automatiza todo o pipeline de tradução de jogos Ren'Py: extração de diálogos, tradução com IA (local ou online), revisão, geração de pacote e aplicação direta no jogo.

Traduz Visual Novels feitas no engine Ren'Py com IA — local (offline) ou via API (online).

---

## 🇧🇷 Português

### O que é o Translate VN 2.0

Translate VN é um estúdio de tradução de Visual Novels Ren'Py que usa **inteligência artificial** para traduzir diálogos automaticamente. Ele extrai os scripts do jogo, traduz com IA (modelo local M2M100 ou provedores de API como Groq/OpenAI/DeepSeek), permite revisão manual e gera o pacote de tradução pronto para aplicar no jogo.

**Principais melhorias na v2.0 BETA:**

| Recurso | Descrição |
|---------|-----------|
| 🤖 **IA Local (Offline)** | Modelo M2M100 via CTranslate2 — tradução 100% offline após o download, sem chave de API |
| 🌐 **IA por API (Online)** | Groq, OpenAI, Gemini, DeepSeek, OpenRouter e qualquer endpoint compatível com OpenAI |
| 🖥️ **Interface gráfica (GUI)** | Aplicação desktop completa via pywebview (não é mais apenas CLI) |
| 🧩 **Sistema de plugins** | Instale plugins via GitHub ou pasta local, ative/desative sem reiniciar |
| 🤗 **Navegador Hugging Face** | Navegue e instale modelos de tradução compatíveis com CTranslate2 direto do Hub |
| 👤 **Perfis de criadores** | Biblioteca de perfis aprendidos automaticamente de criadores de VNs Ren'Py |
| 💾 **Memória de tradução** | Reaproveite traduções já feitas em projetos anteriores |
| 🔄 **Atualizações automáticas** | Verifique e instale novas versões via GitHub Releases |
| 🌓 **Tema claro/escuro** | Interface com suporte a dois temas e PT-BR/EN |

---

### Requisitos

- Windows 10 ou superior
- CPU x86-64 (qualquer processador moderno)
- 4 GB de RAM recomendados (2 GB reservados ao motor de IA local)
- Conexão com a internet apenas para: IA por API, download inicial de modelos locais e atualizações do app
- O executável `TranslateVN-GUI.exe` (ou `python gui_main.py`) e os arquivos `config.json` e `database.db` devem estar na mesma pasta

> As pastas `projects/`, `logs/`, `backups/`, `exports/` e `models/` são criadas automaticamente na primeira execução caso não existam.

---

### Como usar (GUI)

1. Execute o `TranslateVN-GUI.exe` (ou `python gui_main.py`).
2. Na tela inicial, crie um projeto (**Novo projeto**) informando o nome e a pasta do jogo Ren'Py.
3. Abra o projeto criado e siga as ações na barra lateral **na ordem**:
   - **Detectar jogo** — identifica a versão do Ren'Py e lista os arquivos encontrados
   - **Extrair arquivos** — descompacta `.rpa` e copia os scripts `.rpy` para o projeto
   - **Ler diálogos (indexar)** — lê todos os scripts e salva os diálogos no banco
   - **Traduzir automaticamente** — envia os diálogos para a IA (local ou API) e salva o resultado
   - **Revisar / editar diálogos** — corrige manualmente as traduções antes de gerar o pacote
   - **Gerar pacote de tradução** — compila os `.rpy` traduzidos na pasta `exports/`
   - **Aplicar tradução** — copia os arquivos gerados para dentro da pasta do jogo (com backup opcional)

---

### Motores de tradução por IA

O TranslateVN 2.0 suporta três motores, intercambiáveis via interface gráfica:

#### 1. IA Local (Offline) — recomendado para privacidade
- **Modelo:** M2M100 418M (Meta, licença MIT)
- **Cobertura:** 100+ idiomas, incluindo japonês, chinês e inglês → português brasileiro
- **Runtime:** CTranslate2 com quantização INT8
- **Execução:** CPU por padrão; GPU opcional (CUDA), nunca obrigatória
- **Limite de RAM:** máximo 2 GB (modelo + tokenizer + runtime + buffers)
- **Funcionamento:** completamente offline após o download do modelo
- **Gerenciamento:** você escolhe quando baixar, atualizar ou remover cada modelo (sem download automático)
- **Local de instalação:** qualquer pasta em qualquer disco (C:, D:, E:, etc.) via seletor nativo do Windows

#### 2. IA por API (Online)
- **Provedores:** Groq, OpenAI, Google Gemini, DeepSeek, OpenRouter e qualquer endpoint compatível com OpenAI
- **Configuração:** API Key, URL base, modelo e instruções customizadas
- **Segurança:** as API Keys são armazenadas no Windows Credential Manager (DPAPI) ou `keyring` — nunca em texto puro
- **Resiliência:** tratamento de erros 401, 429 (retry) e 5xx (retry)

#### 3. Google Tradutor (mantido)
- Gratuito, sem chave de API
- Requer conexão com a internet
- Fallback automático para MyMemory em caso de bloqueio

---

### Preservação de arquivos Ren'Py (proteção de código)

Todos os motores preservam obrigatoriamente antes de traduzir e restauram depois:

- Tags Ren'Py: `{b}`, `{/b}`, `{size=+2}`, `{color=#ffffff}`, etc.
- Interpolações: `[player_name]`, `[item_count]`, etc.
- Quebras de linha escapadas: `\n`
- Variáveis: `$ vida_atual`
- Aspas escapadas e identificadores de personagens

### Contexto narrativo e glossário (especialização Visual Novel)

O motor local aplica proteção de termos via glossário personalizado (substituição protegida: termo → placeholder → tradução → restauração), preservando nomes próprios e terminologia recorrente.

O motor por API suporta instruções customizadas com nomes de personagens, glossário personalizado, personalidade e estilo de fala, e contexto anterior/posterior.

---

### Sistema de plugins

- Instale plugins via repositório GitHub ou pasta local no computador
- Ative/desative plugins sem reiniciar o aplicativo
- Registry persistente de plugins instalados
- Gerencie pelo menu **Plugins** na tela inicial

---

### Navegador Hugging Face (modelos locais)

Navegue pelo Hugging Face Hub integrado e instale modelos de tradução compatíveis com CTranslate2 (M2M100, NLLB, MarianMT, mBART, etc.) para uso offline com a IA Local.

---

### Perfis de criadores

Biblioteca de perfis aprendidos automaticamente de criadores de VNs Ren'Py. O app reconhece a estrutura de tradução de cada jogo e adapta as regras de organização com base nos perfis cadastrados.

---

### Configurações

| Chave | Descrição |
|-------|-----------|
| `theme` | Tema da interface (`dark`, `light`) |
| `ui_language` | Idioma da interface (`pt_BR`, `en`) |
| `default_language` | Idioma de tradução padrão para novos projetos |
| `auto_backup` | Criar backup automático antes de aplicar tradução |
| `translation_cache_folder` | Pasta de cache de tradução (recomendado: disco diferente de C:\) |
| `ai_local_enabled` | Habilitar/desabilitar IA Local |
| `ai_local_model_path` | Pasta de instalação do modelo local |
| `ai_local_device` | `cpu` ou `cuda` |
| `ai_local_batch_size` | Tamanho do lote de tradução |

---

### Observações

- Jogos com muitos diálogos podem demorar alguns minutos na tradução automática.
- Arquivos `.rpyc` compilados são descompilados automaticamente usando o [unrpyc](https://github.com/CensoredUsername/unrpyc).
- O backup feito ao aplicar tradução cria um `.zip` com apenas os arquivos que serão substituídos.
- A IA Local funciona 100% offline depois que o modelo é baixado.

---

### Licenças

| Componente | Licença |
|------------|---------|
| TranslateVN (código) | MIT |
| CTranslate2 | MIT |
| M2M100 418M (modelo) | MIT |
| keyring | MIT/PSF |
| deep-translator | MIT |
| pywebview | BSD |

---

## License

MIT

---

## 🇺🇸 English

### What is Translate VN 2.0

Translate VN is a Ren'Py Visual Novel translation studio that uses **artificial intelligence** to translate dialogues automatically. It extracts game scripts, translates with AI (local M2M100 model or API providers like Groq/OpenAI/DeepSeek), allows manual review, and generates a translation package ready to apply to the game.

**Key improvements in v2.0 BETA:**

| Feature | Description |
|---------|-------------|
| 🤖 **Local AI (Offline)** | M2M100 via CTranslate2 — 100% offline translation after download, no API key required |
| 🌐 **API AI (Online)** | Groq, OpenAI, Gemini, DeepSeek, OpenRouter and any OpenAI-compatible endpoint |
| 🖥️ **Graphical User Interface (GUI)** | Full desktop application via pywebview (not just CLI anymore) |
| 🧩 **Plugin system** | Install plugins via GitHub or local folder, enable/disable without restarting |
| 🤗 **Hugging Face Browser** | Browse and install CTranslate2-compatible translation models directly from the Hub |
| 👤 **Creator Profiles** | Library of profiles automatically learned from Ren'Py VN creators |
| 💾 **Translation Memory** | Reuse translations already made in previous projects |
| 🔄 **Automatic updates** | Check and install new versions via GitHub Releases |
| 🌓 **Light/Dark theme** | Interface with two themes and PT-BR/EN support |

---

### Requirements

- Windows 10 or later
- x86-64 CPU (any modern processor)
- 4 GB RAM recommended (2 GB reserved for local AI engine)
- Internet connection only for: API AI, initial local model download, and app updates
- The `TranslateVN-GUI.exe` executable (or `python gui_main.py`) and the `config.json` and `database.db` files must be in the same folder

> The `projects/`, `logs/`, `backups/`, `exports/` and `models/` folders are created automatically on first run if they don't exist.

---

### How to use (GUI)

1. Run `TranslateVN-GUI.exe` (or `python gui_main.py`).
2. On the home screen, create a project (**New project**) entering a name and the path to the Ren'Py game folder.
3. Open the created project and follow the sidebar actions **in order**:
   - **Detect game** — identifies Ren'Py version and lists found files
   - **Extract files** — unpacks `.rpa` archives and copies `.rpy` scripts to the project
   - **Read dialogues (index)** — reads all scripts and saves dialogues to the database
   - **Translate automatically** — sends dialogues to AI (local or API) and saves results
   - **Review / edit dialogues** — manually correct translations before generating the package
   - **Generate translation package** — compiles translated `.rpy` files into the project's `exports/` folder
   - **Apply translation** — copies generated files into the game folder (with optional backup)

---

### AI Translation Engines

TranslateVN 2.0 supports three interchangeable engines via the graphical interface:

#### 1. Local AI (Offline) — recommended for privacy
- **Model:** M2M100 418M (Meta, MIT license)
- **Coverage:** 100+ languages, including Japanese, Chinese, and English → Brazilian Portuguese
- **Runtime:** CTranslate2 with INT8 quantization
- **Execution:** CPU by default; GPU optional (CUDA), never mandatory
- **RAM limit:** maximum 2 GB (model + tokenizer + runtime + buffers)
- **Operation:** completely offline after model download
- **Management:** you choose when to download, update, or remove each model (no automatic download)
- **Installation location:** any folder on any drive (C:, D:, E:, etc.) via native Windows folder picker

#### 2. API AI (Online)
- **Providers:** Groq, OpenAI, Google Gemini, DeepSeek, OpenRouter, and any OpenAI-compatible endpoint
- **Configuration:** API Key, base URL, model, and custom instructions
- **Security:** API Keys stored in Windows Credential Manager (DPAPI) or `keyring` — never in plain text
- **Resilience:** 401, 429 (retry) and 5xx (retry) error handling

#### 3. Google Translate (kept)
- Free, no API key required
- Requires internet connection
- Automatic fallback to MyMemory on block

---

### Ren'Py file preservation (code protection)

All engines mandatorily protect before translating and restore after:

- Ren'Py tags: `{b}`, `{/b}`, `{size=+2}`, `{color=#ffffff}`, etc.
- Interpolations: `[player_name]`, `[item_count]`, etc.
- Escaped line breaks: `\n`
- Variables: `$ vita_atual`
- Escaped quotes and character identifiers

### Narrative context and glossary (Visual Novel specialization)

The local engine applies protected-term protection via custom glossary (protected substitution: term → placeholder → translation → restore), preserving proper names and recurring terminology.

The API engine supports custom instructions with character names, custom glossary, personality and speaking style, and previous/posterior context.

---

### Plugin system

- Install plugins via GitHub repository or local folder on your computer
- Enable/disable plugins without restarting the application
- Persistent registry of installed plugins
- Manage from the **Plugins** menu on the home screen

---

### Hugging Face Browser (local models)

Browse the Hugging Face Hub integrated and install CTranslate2-compatible translation models (M2M100, NLLB, MarianMT, mBART, etc.) for offline use with Local AI.

---

### Creator Profiles

Library of profiles automatically learned from Ren'Py VN creators. The app recognizes each game's translation structure and adapts organization rules based on registered profiles.

---

### Settings

| Key | Description |
|-----|-------------|
| `theme` | Interface theme (`dark`, `light`) |
| `ui_language` | Interface language (`pt_BR`, `en`) |
| `default_language` | Default translation language for new projects |
| `auto_backup` | Auto-create backup before applying translation |
| `translation_cache_folder` | Translation cache folder (recommended: drive other than C:\\) |
| `ai_local_enabled` | Enable/disable Local AI |
| `ai_local_model_path` | Local model installation folder |
| `ai_local_device` | `cpu` or `cuda` |
| `ai_local_batch_size` | Translation batch size |

---

### Notes

- Games with many dialogues may take a few minutes in automatic translation.
- Compiled `.rpyc` files are automatically decompiled using [unrpyc](https://github.com/CensoredUsername/unrpyc).
- The backup created when applying translation zips only the files that will be overwritten.
- Local AI works 100% offline after the model is downloaded.

---

### Licenses

| Component | License |
|-----------|---------|
| TranslateVN (code) | MIT |
| CTranslate2 | MIT |
| M2M100 418M (model) | MIT |
| keyring | MIT/PSF |
| deep-translator | MIT |
| pywebview | BSD |

---

## License

MIT
