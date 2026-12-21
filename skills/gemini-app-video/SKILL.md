---
name: gemini-app-video
description: >-
  Gera vídeos operando o app web do Gemini (gemini.google.com) pelo navegador
  padrão do computador (Opera, Chrome, Edge, Brave ou Vivaldi via CDP),
  aplicando o modelo e esforço escolhidos pelo usuário, respeitando cooldown
  mínimo de 15s e exibindo status ao vivo + player HTML5 embutido no card inline.
  Ative sempre que o usuário pedir para gerar, criar ou variar um vídeo usando
  o app do Gemini.
---

# Geração de Vídeos no App do Gemini (Navegador Padrão + Card Inline)

Este fluxo usa o **MCP App `gemini-video`**, que detecta automaticamente o
**navegador padrão do Windows**, aplica o **modelo** e o **nível de raciocínio**
preferidos do usuário e respeita o **cooldown mínimo de 15s** entre requisições.

## Passo a passo

1. **Verifique modelo e esforço padrão (opcional na 1ª vez)**
   - Se o usuário ainda não configurou `model`/`effort` em
     `get_gemini_preferences()` e quiser escolher, pergunte e salve com
     `set_gemini_preferences(model=..., effort=...)`.

2. **Dispare a geração com `gemini_generate_in_browser`**
   - `prompt`: prompt completo do vídeo.
   - `title`: título curto (2 a 6 palavras).
   - `file_path`: caminho absoluto local do vídeo ou imagem base, se houver.
   - `aspect_ratio`: proporção desejada (padrão `16:9`).
   - `model` / `effort`: omita para usar as preferências salvas, ou passe um
     override pontual.

3. **Trate cooldown, login ou limite de cota com transparência**
   - Se o servidor retornar aviso de cooldown ou teto horário, respeite.
   - Se indicar `waiting_login`: peça ao usuário para fazer login na janela
     aberta do navegador e avisar.
   - Se indicar `quota_limit`: informe o horário exato de redefinição exibido
     pelo Gemini.

4. **Aguarde e colete o vídeo pronto**
   - Vídeos demoram bem mais que imagens no app do Gemini (normalmente de
     **3 a 6 minutos**, podendo passar disso com modelos/esforços maiores).
   - Aguarde **~120–180s (2–3 min)** antes da primeira chamada a
     `gemini_collect_video(job_id=...)` — ela volta automaticamente para a
     `chat_url` exata daquele job, baixa o `.mp4` e renderiza o **card inline
     com player HTML5**.
   - Se ainda estiver em `generating` / `Pensando…`, faça novas tentativas em
     intervalos de **60–90s** (por até **8–10 minutos** no total) antes de
     considerar travado.

## Regras importantes

- Nunca tente burlar login, CAPTCHA, cooldown ou limites de cota.
- Sempre passe o prompt e o arquivo de referência fielmente.
