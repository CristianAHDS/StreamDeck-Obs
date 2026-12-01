# OBS Deck: Stream Deck para o OBS com iPad antigo

Transforma qualquer tablet com navegador, inclusive iPads antigos que já não instalam apps novos, num painel de botões para controlar o OBS Studio: trocar de cena, iniciar a live, gravar e silenciar o microfone.

![OBS Deck aberto num iPad deitado](docs/deck-ipad.jpg)

Apps como Stream Deck Mobile e Touch Portal pedem versões recentes do iOS. O OBS Deck é só uma página web servida pelo seu PC, então roda no Safari de iPads presos em iOS 9, 10 ou 12. Não precisa instalar nada no iPad.

## Recursos

- **Transmitir**, **Gravar** e **Pausar gravação**, com o tempo decorrido no botão.
- Um botão para cada **cena**, na mesma ordem do OBS, com a cena no ar destacada.
- **Mudo** para o microfone, o áudio da área de trabalho e as capturas de áudio.
- Iniciar ou encerrar a live e parar a gravação pedem **um segundo toque**, para evitar acidentes.
- Os botões se atualizam sozinhos quando você muda algo direto no OBS.
- A janela **Configurar imagens** personaliza os botões sem sair do deck; as imagens ficam separadas por coleção de cenas no `imagens_botoes.json`.
- Se o OBS fechar, o deck avisa e reconecta sozinho quando ele voltar.
- Sem dependências: só Python 3, sem `pip install`.

## Requisitos

- **OBS Studio 28 ou mais novo** (já vem com o WebSocket embutido).
- **Python 3.7 ou mais novo** no PC que roda o OBS.
- iPad (ou qualquer tablet/celular) no **mesmo Wi-Fi** que o PC.

## Como usar

1. **Ative o WebSocket no OBS:** vá em *Ferramentas → Configurações do servidor WebSocket*, marque *Ativar servidor WebSocket* e clique em *Mostrar informações de conexão* para copiar a senha.

2. **Baixe o projeto:**
   ```bash
   git clone https://github.com/levsan13/StreamDeck-Obs.git
   ```

3. **Coloque a senha:** copie `config.exemplo.json` para `config.json` e troque o valor de `"senha"`. O `config.json` está no `.gitignore`, então sua senha não vai parar no GitHub.

4. **Inicie o servidor:** no Windows, dê dois cliques em `iniciar.bat`. Em qualquer sistema, rode:
   ```bash
   python obs_deck.py
   ```
   O terminal mostra o endereço para abrir no iPad, por exemplo `http://192.168.0.10:8000`.

5. **Abra no iPad:** digite esse endereço no Safari.

6. **Personalize as teclas:** no deck, toque em **Configurar imagens** para abrir a janela modal. Escolha a coleção de cenas e carregue imagens para os botões desejados; depois toque em **Salvar imagens**. O arquivo `imagens_botoes.json` guarda as imagens no próprio repositório, separadas pela coleção do OBS. Aceita PNG, JPEG, GIF ou WebP de até 2 MiB por arquivo. O endereço `/configurar` também abre o deck diretamente nessa janela.

Na primeira vez, o Windows pergunta se o Python pode usar a rede: permita em **redes privadas**.

### Dicas para o iPad

- No Safari, toque em **Compartilhar → Adicionar à Tela de Início**. O deck passa a abrir em tela cheia, como um app.
- Em **Ajustes → Tela e Brilho → Bloqueio Automático**, escolha **Nunca** para a tela não apagar no meio da live.
- Deitado, o deck mostra até 5 botões por linha; em pé, 4 no tablet e 3 no celular.

## Configuração

Tudo pode ir no `config.json` ou ser passado pela linha de comando. A linha de comando tem prioridade.

| `config.json` | Linha de comando | Padrão | Para que serve |
|---|---|---|---|
| `senha` | `--senha` | vazio | Senha do WebSocket do OBS |
| `obs_host` | `--obs-host` | `localhost` | PC onde o OBS roda, se não for o mesmo do script |
| `obs_porta` | `--obs-porta` | `4455` | Porta do WebSocket do OBS |
| `porta` | `--porta` | `8000` | Porta da página que o iPad abre |
| `audio` | `--audio NOME` (pode repetir) | detecta sozinho | Fontes de áudio que aparecem no deck |

Por padrão, a seção de áudio mostra os dispositivos de áudio do OBS (mic e área de trabalho) e as fontes de captura de áudio. Se quiser escolher, liste os nomes exatamente como aparecem no mixer do OBS:

```json
"audio": ["Mic/Aux", "Áudio da área de trabalho", "Música"]
```

## Problemas comuns

| Mensagem no deck | O que fazer |
|---|---|
| *Sem conexão com o PC* | O `obs_deck.py` está rodando? O iPad está no mesmo Wi-Fi? O firewall do Windows liberou o Python em redes privadas? |
| *OBS não encontrado* | Abra o OBS e confira se o servidor WebSocket está ativado (passo 1). |
| *Senha do WebSocket incorreta* | Copie de novo a senha em *Mostrar informações de conexão* e cole no `config.json`. |
| *O OBS pede senha* | O `config.json` não existe ou está com a senha vazia. |

## Como funciona

```
iPad (Safari)  ──HTTP──▶  obs_deck.py (no PC)  ──WebSocket──▶  OBS Studio
```

- `deck.html` é a página dos botões. Foi escrita só com JavaScript ES5, `XMLHttpRequest` e CSS simples, para funcionar nos Safaris antigos. Ela consulta o estado do OBS a cada segundo.
- `obs_deck.py` serve as páginas e conversa com o OBS pelo protocolo obs-websocket v5. Usa um cliente WebSocket próprio, só com a biblioteca padrão do Python, e manda os pedidos em lote para responder rápido.
- O modal **Configurar imagens** em `deck.html` permite escolher imagens; `imagens_botoes.json` guarda cada imagem como data URL, agrupada pelo nome da coleção de cenas do OBS.

## Segurança

Qualquer aparelho no seu Wi-Fi que abrir o endereço do deck consegue controlar o OBS. Em rede de casa isso não costuma ser problema. Não deixe o servidor rodando em redes públicas.

## Arquivos

| Arquivo | Conteúdo |
|---|---|
| `obs_deck.py` | Servidor: ponte entre o iPad e o OBS |
| `deck.html` | Página dos botões |
| `imagens_botoes.json` | Imagens salvas, separadas por coleção do OBS |
| `iniciar.bat` | Atalho para iniciar no Windows |
| `config.exemplo.json` | Modelo do `config.json` |
| `docs/` | Imagens do README |
