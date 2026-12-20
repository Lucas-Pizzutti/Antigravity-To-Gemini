---
name: gemini-app-video
description: >-
  Gera vídeos operando o app web do Gemini (gemini.google.com) pelo navegador
  padrão do computador (Opera, Chrome, Edge, Brave ou Vivaldi via CDP, com
  suporte a upload de arquivos locais) e acompanha tudo em um card inline no
  chat (status ao vivo + player HTML5 embutido) usando o MCP App gemini-video.
  Ative sempre que o usuário pedir para gerar, criar ou variar um vídeo usando
  o app do Gemini.
---

# Geração de Vídeos no App do Gemini (Navegador Padrão + Card Inline)

Este fluxo usa o **MCP App `gemini-video`**, que detecta automaticamente o
**navegador padrão do Windows** (se baseado em Chromium: Opera, Opera GX,
Chrome, Edge, Brave, Vivaldi) e o conecta via CDP com um perfil dedicado e
persistente — permitindo login normal na conta Google, upload automático de
arquivos locais (`.mp4`, `.png`, `.jpg`) e download automático do vídeo gerado
direto para o **player HTML5 inline no chat**.

## Passo a passo

1. **Dispare a geração com `gemini_generate_in_browser`**
   - `prompt`: prompt completo do vídeo.
   - `title`: título curto (2 a 6 palavras).
   - `file_path`: caminho absoluto local do vídeo ou imagem base, se houver.
   - `aspect_ratio`: proporção desejada (padrão `16:9`).
   - `browser`: `"auto"` (padrão — usa o navegador padrão do PC; pode forçar `"opera"`, `"edge"`, `"chrome"`, etc. se o usuário pedir).

   A tool cria o card inline imediatamente, abre/reutiliza o navegador, ativa
   **"Crie vídeos"**, anexa o arquivo local (se houver), envia o prompt e grava
   a `chat_url` do chat no job.

2. **Trate login ou limite de cota com transparência**
   - Se o retorno indicar `waiting_login`: peça ao usuário para fazer login na
     janela aberta do navegador e avisar; depois chame
     `gemini_generate_in_browser` novamente (a sessão fica salva).
   - Se o retorno indicar `quota_limit`: informe ao usuário o horário exato de
     redefinição exibido pelo Gemini sem tentar burlar o limite.

3. **Aguarde e colete o vídeo pronto**
   - Vídeos costumam levar de 1 a 3 minutos para renderizar.
   - Aguarde ~30–45s e chame `gemini_collect_video(job_id=...)` — ela volta
     automaticamente para a `chat_url` exata daquele job, baixa o `.mp4` e
     renderiza o **card inline com player HTML5**.

4. **Rever vídeos anteriores**
   - Use `list_media_jobs(media_type="video")` e `show_video_card(job_id=...)`.

## Regras importantes

- Nunca tente burlar login, CAPTCHA, verificações anti-bot ou limites de cota.
- Sempre passe o prompt e o arquivo de referência fielmente.
