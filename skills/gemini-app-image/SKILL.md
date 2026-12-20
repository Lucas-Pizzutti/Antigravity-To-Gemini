---
name: gemini-app-image
description: >-
  Gera ou edita de 1 a 3 imagens por pedido operando o app web do Gemini
  (gemini.google.com) pelo navegador padrão do computador (Opera, Chrome, Edge,
  Brave ou Vivaldi via CDP), aplicando o modelo e nível de raciocínio escolhidos
  pelo usuário, com cooldown mínimo de 15s e card inline com zoom/pan no chat.
  Ative sempre que o usuário pedir para gerar, criar, editar ou variar imagens
  usando o app do Gemini.
---

# Geração de Imagens no App do Gemini (Navegador Padrão + Card Inline)

Este fluxo usa o **MCP App `gemini-video`**, que detecta automaticamente o
**navegador padrão do Windows**, aplica o **modelo** e o **nível de raciocínio
(esforço)** escolhidos pelo usuário, respeita um **cooldown mínimo de 15s por
requisição** e limita cada pedido a **no máximo 3 imagens**.

## Passo a passo

1. **Verifique o modelo e esforço preferidos do usuário**
   - Chame `get_gemini_preferences()` antes da primeira geração se ainda não
     souber as preferências salvas.
   - Se `model` ou `effort` ainda estiverem vazios e o usuário não tiver
     especificado no pedido, pergunte rapidamente qual **modelo** (`Auto`,
     `Hélio`, `Neon`, `Carbon`) e **nível de raciocínio** (`Baixo`, `Médio`,
     `Alto`) ele deseja salvar como padrão, e salve com
     `set_gemini_preferences(model=..., effort=...)`.
   - Se o usuário já especificou um modelo/esforço no prompt ou já há padrão
     salvo, siga direto para o passo 2.

2. **Envie o pedido com `gemini_generate_image`**
   - `prompt`: prompt completo da imagem desejada (ou instrução de edição).
   - `title`: título curto (2 a 6 palavras).
   - `file_path`: caminho absoluto local da imagem de referência/base, se houver.
   - `count`: quantidade de imagens desejadas (`1` a `3`, padrão `1`; nunca
     ultrapasse `3`). Quando `count` for `2` ou `3`, o servidor gera uma por
     vez respeitando o cooldown de `15s` entre elas e exibe abas no mesmo card
     inline.
   - `model` / `effort`: omita para usar as preferências salvas, ou informe se
     o usuário pediu um override pontual.
   - `wait_seconds`: `45` (padrão).

3. **Trate cooldown, login, cota ou geração ainda em andamento**
   - Se o servidor retornar aviso de **cooldown de 15s** ou teto horário,
     respeite o tempo informado sem tentar burlar.
   - Se indicar `waiting_login`: peça ao usuário para fazer login na janela
     aberta do navegador e avisar.
   - Se indicar `quota_limit`: informe o horário exato de redefinição exibido
     pelo Gemini.
   - Se após `wait_seconds` ainda estiver gerando: aguarde alguns segundos e
     chame `gemini_collect_image(job_id=...)`.

4. **Rever imagens anteriores ou mudar preferências**
   - Use `list_media_jobs(media_type="image")` e `show_video_card(job_id=...)`.
   - Use `set_gemini_preferences(...)` sempre que o usuário quiser trocar seu
     modelo padrão, nível de raciocínio ou cooldown (`>= 15s`).

## Regras importantes

- Nunca tente burlar login, CAPTCHA, cooldown, limite de 3 fotos por pedido ou
  limites de cota do Gemini.
- Sempre passe o prompt e o arquivo de referência fielmente.
