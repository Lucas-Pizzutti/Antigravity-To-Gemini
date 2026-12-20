# Gemini Video & Image — Plugin + MCP App para Antigravity

Plugin **comunitário não oficial** para o **Google Antigravity** que conecta o agente ao app web do **Gemini** (`gemini.google.com`) usando o **navegador padrão Chromium** do computador (Opera, Opera GX, Chrome, Edge, Brave ou Vivaldi) via Chrome DevTools Protocol (CDP), com um **MCP App inline no chat** trazendo status ao vivo, player HTML5 para vídeos e visualizador com zoom/pan para imagens.

## Recursos

- **Comandos slash prontos:**
  - `/gemini-app-image <prompt>` — gera ou edita de **1 a 3 imagens por pedido** via **Criar imagens** no app do Gemini e exibe tudo no card inline (com abas `Imagem 1/3`, `2/3`, `3/3` e zoom/pan).
  - `/gemini-app-video <prompt>` — gera vídeos via **Crie vídeos** no app do Gemini, acompanha a renderização e exibe o player HTML5 embutido no chat.
- **Modelo e nível de raciocínio (esforço) configuráveis:** salve o modelo padrão (`Auto`, `Hélio`, `Neon`, `Carbon`) e o esforço (`Baixo`, `Médio`, `Alto`) via `set_gemini_preferences` ou variáveis de ambiente (`GEMINI_DEFAULT_MODEL`, `GEMINI_DEFAULT_EFFORT`).
- **Proteções de uso responsável embutidas:**
  - **Cooldown obrigatório mínimo de 15s** entre cada requisição ao Gemini;
  - **Limite máximo de 3 imagens por pedido** (geradas em sequência com intervalo de 15s, sem rajadas paralelas);
  - **1 execução por vez** (*single-flight*) e teto horário humano (`20 imagens/h`, `8 vídeos/h`);
  - Para imediatamente se o Gemini reportar limite de cota ou necessidade de login.
- **Navegador padrão automático (`browser="auto"`):** detecta o navegador padrão do Windows pelo registro (`winreg`), abre com um **perfil dedicado e persistente** (sem mexer no seu perfil pessoal) e mantém a janela limpa com 1 aba ativa.
- **Upload automático de arquivos locais:** permite enviar imagens (`.png`, `.jpg`, `.webp`) ou vídeos (`.mp4`) de referência direto para o compositor do Gemini.
- **Card inline no chat (MCP App):**
  - Tema claro/escuro sincronizado com o Antigravity (`@modelcontextprotocol/ext-apps`).
  - Status em tempo real, cronômetro e barra de progresso durante a geração.
  - **Vídeos:** streaming em chunks via `blob:` (respeitando o limite de 1 MiB por resultado), player `<video controls>` e botão de download do `.mp4`.
  - **Imagens:** zoom interativo (`100%`–`400%` por clique, barra flutuante `− / % / +` ou `Ctrl + scroll`) + arrastar para mover (pan).
  - Botões rápidos: **Baixar**, **Abrir arquivo**, **Copiar prompt**, **Criar variação** e **Usar no próximo prompt**.

## Pré-requisitos

- **Windows** (detecção automática de navegador e atalho `.bat` testados no Windows 10/11)
- **Google Antigravity** (Desktop App / IDE / CLI)
- **[uv](https://docs.astral.sh/uv/)** instalado no `PATH` (Python 3.11+ gerenciado automaticamente pelo `uv`)
- Um navegador baseado em **Chromium** instalado (Opera, Opera GX, Chrome, Edge, Brave ou Vivaldi)
- Uma conta Google com acesso ao [gemini.google.com](https://gemini.google.com/app)

## Instalação

1. Clone este repositório dentro da pasta de plugins do Antigravity:

   **Windows (PowerShell):**
   ```powershell
   git clone https://github.com/Lucas-Pizzutti/Antigravity-To-Gemini.git "$env:USERPROFILE\.gemini\config\plugins\gemini-video"
   ```

   **macOS / Linux:**
   ```bash
   git clone https://github.com/Lucas-Pizzutti/Antigravity-To-Gemini.git ~/.gemini/config/plugins/gemini-video
   ```

2. (Opcional, recomendado para primeira inicialização mais rápida) Pré-instale as dependências Python:
   ```powershell
   uv sync --directory "$env:USERPROFILE\.gemini\config\plugins\gemini-video"
   ```

3. O Antigravity descobre o plugin automaticamente em **Plugins / Customizations** como **Gemini Video & Image**.

## Primeiro uso

1. No chat do Antigravity, execute:
   ```text
   /gemini-app-image Um gato frajola astronauta em estilo cinematográfico
   ```
2. Na primeira execução, o plugin abrirá uma janela dedicada do seu navegador padrão em `https://gemini.google.com/app`.
3. Faça login na sua conta Google **uma única vez** nessa janela (a sessão fica salva no perfil isolado em `~/.gemini/antigravity/plugin_data/gemini-video/`).
4. Avise no chat que fez login — nas próximas vezes tudo roda automaticamente já autenticado.

> **Dica:** você também pode abrir a janela dedicada manualmente clicando duas vezes em `open-gemini-browser.bat` (Windows).

## Variáveis de ambiente opcionais

| Variável | Padrão | Descrição |
| --- | --- | --- |
| `GEMINI_VIDEO_BROWSER` | `auto` | Força um navegador específico (`opera`, `opera_gx`, `chrome`, `edge`, `brave`, `vivaldi`). |
| `GEMINI_DEFAULT_MODEL` | *(atual)* | Modelo padrão no Gemini (`auto`, `helio`, `neon`, `carbon`). |
| `GEMINI_DEFAULT_EFFORT` | *(atual)* | Nível de raciocínio padrão (`baixo`, `medio`, `alto`). |
| `GEMINI_COOLDOWN_SECONDS` | `15` | Cooldown mínimo entre requisições (piso rígido de `15s`). |
| `GEMINI_VIDEO_CDP_PORT` | `9222` | Porta CDP inicial (com fallback automático para `9222–9226`). |
| `GEMINI_VIDEO_DATA_DIR` | `${PLUGIN_DATA}` | Pasta onde jobs, mídias e perfil do navegador são salvos. |
| `GEMINI_VIDEO_APP_HTML` | `ui/card.html` | Caminho alternativo para iterar a UI sem reiniciar o servidor. |

## Estrutura do projeto

```text
gemini-video/
├── plugin.json                    # Manifesto do plugin Antigravity
├── mcp_config.json                # Configuração do servidor MCP (via uv)
├── pyproject.toml                 # Dependências Python (mcp + playwright)
├── uv.lock                        # Lockfile reproduzível
├── server.py                      # Servidor MCP + tools de vídeo/imagem + chunks
├── cdp_browser.py                 # Automação CDP + detecção de navegador padrão
├── open-gemini-browser.bat        # Atalho opcional no Windows
├── assets/
│   └── logo.svg                   # Ícone do plugin
├── skills/
│   ├── gemini-app-image/SKILL.md  # Skill /gemini-app-image
│   └── gemini-app-video/SKILL.md  # Skill /gemini-app-video
└── ui/
    ├── card.template.html         # Fonte da UI do MCP App
    ├── build.py                   # Compila o HTML autocontido embutindo o SDK
    └── card.html                  # Bundle pronto (não requer Node.js)
```

### Recompilando a UI (para desenvolvimento)

O arquivo `ui/card.html` já vai pré-compilado com o bundle browser de `@modelcontextprotocol/ext-apps`. Se editar `ui/card.template.html`:

1. Baixe o bundle `app-with-deps.js` de `@modelcontextprotocol/ext-apps` em `ui/ext-apps.bundle.js`.
2. Execute:
   ```powershell
   uv run python ui/build.py
   ```

## Privacidade e segurança

- O plugin **nunca** lê nem copia cookies, senhas ou dados do seu perfil pessoal do navegador.
- Toda a autenticação acontece diretamente na janela oficial do seu navegador, em um diretório de perfil separado e local.
- O plugin não tenta burlar login, CAPTCHA ou limites de cota do Gemini; caso ocorra limite de uso ou necessidade de login, o status é exibido diretamente no card.

## Aviso importante (Disclaimer)

- Este é um **projeto independente e não oficial**, sem afiliação, patrocínio ou endosso do Google. "Google", "Gemini" e "Antigravity" são marcas registradas de seus respectivos proprietários.
- O plugin foi criado apenas para **uso pessoal e educacional**, operando a interface web na própria sessão autenticada do usuário e respeitando integralmente os limites da conta.
- Não utilize esta ferramenta para automação em massa, scraping, uso comercial ou para contornar restrições/cotas do serviço. Para integrações programáticas em produção ou em escala, utilize a **[Gemini API oficial](https://ai.google.dev/)** (Google AI Studio / Vertex AI).
- O uso é de responsabilidade do usuário e deve respeitar os [Termos de Serviço do Google](https://policies.google.com/terms) e os termos aplicáveis ao Gemini. Por depender da interface web, alterações no site podem exigir ajustes nos seletores.

## Licença

MIT — consulte [LICENSE](LICENSE).
