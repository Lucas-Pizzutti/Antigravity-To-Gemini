---
name: gemini-app-image
description: >-
  Gera ou edita imagens operando o app web do Gemini (gemini.google.com) pelo
  navegador padrão do computador (Opera, Chrome, Edge, Brave ou Vivaldi via
  CDP, com suporte a upload de imagem de referência) e exibe o resultado em
  alta resolução em um card inline no chat usando o MCP App gemini-video. Ative
  sempre que o usuário pedir para gerar, criar, editar ou variar uma imagem
  usando o app do Gemini.
---

# Geração de Imagens no App do Gemini (Navegador Padrão + Card Inline)

Este fluxo usa o **MCP App `gemini-video`**, que detecta automaticamente o
**navegador padrão do Windows** (Opera, Opera GX, Chrome, Edge, Brave ou
Vivaldi) via CDP para acionar **Criar imagens** no `gemini.google.com` e exibir
o resultado em alta resolução direto no card inline do chat.

## Passo a passo

1. **Envie o pedido com `gemini_generate_image`**
   - `prompt`: prompt completo da imagem desejada (ou instrução de edição).
   - `title`: título curto (2 a 6 palavras).
   - `file_path`: caminho absoluto local da imagem de referência/base, se houver.
   - `aspect_ratio`: proporção desejada (padrão `1:1`).
   - `wait_seconds`: `45` (padrão — na maioria dos casos já baixa e renderiza a
     imagem pronta no card inline em uma única chamada).
   - `browser`: `"auto"` (padrão — usa o navegador padrão do computador; pode
     sobrescrever com `"opera"`, `"edge"`, `"chrome"`, etc. se o usuário pedir).

2. **Trate login, cota ou geração ainda em andamento**
   - Se o retorno indicar `waiting_login`: peça ao usuário para fazer login na
     janela aberta do navegador e avisar; depois chame `gemini_generate_image`
     novamente.
   - Se o retorno indicar `quota_limit`: informe o horário exato de redefinição
     exibido pelo Gemini sem tentar burlar o limite.
   - Se após `wait_seconds` a imagem ainda estiver gerando: aguarde alguns
     segundos e chame `gemini_collect_image(job_id=...)` para baixar e exibir
     na conversa.

3. **Rever imagens anteriores**
   - Use `list_media_jobs(media_type="image")` e `show_video_card(job_id=...)`.

## Regras importantes

- Nunca tente burlar login, CAPTCHA, verificações anti-bot ou limites de cota.
- Sempre passe o prompt e o arquivo de referência fielmente.
