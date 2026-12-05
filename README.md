# Nexo OS

Sistema operacional completo, baseado no Debian 13, em que você **diz o que quer** e agentes do Claude executam,
com você no controle. É instalado do zero, por pendrive, e já vem com área de trabalho, navegador, LibreOffice
e instalador gráfico.

## O que vem na ISO

| | |
|---|---|
| **Nexo** | Abre sozinho ao ligar. Você digita ou fala o pedido, os agentes trabalham e só as decisões importantes chegam até você. |
| **Claude via API** | Motor dos agentes (padrão: `claude-opus-5-5`). Inclui busca na web nativa, cache de prompt (economia) e visão de tela. |
| **Claude Code** | No menu e no terminal, com a sua **assinatura Pro/Max**. O Nexo também pode delegar programação para ele. |
| **Claude (web)** | Atalho para o claude.ai em janela própria, também pela assinatura. |
| **Controle da tela** | O Claude vê a tela e usa mouse e teclado em qualquer programa (X11 + xdotool), com sua aprovação. |
| **Voz** | Botão 🎤. A transcrição é local (faster-whisper) e o áudio não sai da máquina. |
| **Acesso pelo celular** | HTTPS na rede de casa, com senha. Liga e desliga em Configurações. |
| **Área de trabalho** | XFCE, Chromium, LibreOffice (pt-BR), VLC, leitor de PDF, gerenciador de arquivos, Wi-Fi, Bluetooth e áudio. |
| **Hardware** | PCs e notebooks 64 bits (BIOS ou UEFI), com firmware de Wi-Fi e vídeo incluído. |
| **Região** | Português do Brasil, teclado ABNT2 e fuso de São Paulo. |

## 1. Gerar a ISO

**Opção A, pelo GitHub (não precisa de nada no seu PC):**
1. Suba este projeto para um repositório seu no GitHub.
2. Abra a aba **Actions → Gerar ISO do Nexo OS → Run workflow**.
3. Em 40 a 90 minutos, baixe o artefato **nexo-os-iso** no fim da página da execução e descompacte para obter a `.iso`.

**Opção B, em qualquer Linux com Docker** (precisa de cerca de 15 GB livres):
```bash
sudo ./iso/build-iso.sh        # resultado em dist/nexo-os-AAAAMMDD-amd64.iso
```

## 2. Instalar na máquina

1. Grave a ISO num pendrive de 8 GB ou mais com o **balenaEtcher** ou o **Rufus** (modo DD).
2. Dê boot pelo pendrive (F12, F8 ou Esc no início, conforme a placa). O sistema abre em modo de teste (usuário `nexo`, senha `live`).
3. Clique em **Install Debian** (o instalador Calamares) e siga os passos. Ele cria seu usuário e senha. Marque "login automático" se quiser que a máquina ligue direto no Nexo.
4. Reinicie sem o pendrive.

## 3. Primeiro uso

1. O Nexo abre sozinho. Informe seu nome e a **chave da API** (console.anthropic.com → API Keys).
2. Para usar a assinatura, abra **Claude Code** no menu uma vez e faça login.
3. Opcional: em **Configurações → Acesso pelo celular**, defina uma senha e abra no celular o endereço mostrado.

Custo: a API é cobrada por uso. O Opus é o mais capaz e o mais caro; o Sonnet custa bem menos e resolve a maior
parte das tarefas. Dá para trocar o modelo em Configurações a qualquer momento.

## Como funciona

| Conceito | O que é |
|---|---|
| **Tarefa** | A unidade central (como um processo): objetivo, estado, histórico, limite de passos. Pode ser pausada, cancelada e continuada. |
| **Agentes** | Vários rodam em paralelo e dividem trabalho entre si com subtarefas. |
| **Permissões** | Ações de leitura rodam sozinhas. As que alteram algo pedem aprovação, e as irreversíveis sempre pedem. Você pode liberar ("sempre permitir") ou bloquear cada ação. |
| **Caixa de decisões** | No Início aparecem só as ações que precisam de você. |
| **Desfazer** | Toda gravação, movimentação ou exclusão de arquivo vira um snapshot. Apagar manda para uma lixeira recuperável. |
| **Memória** | Fatos sobre você e seu ambiente, que você pode ver, editar e apagar. |
| **Skills** | Procedimentos reutilizáveis, escritos por você ou propostos pela IA conforme o uso. |
| **Agendamentos** | Objetivos que rodam sozinhos em intervalos, com as mesmas permissões. |
| **Auditoria** | Todo evento fica registrado em Histórico. |

### Personalização por skills

- Você cria skills em **Skills → Nova skill**.
- A IA propõe skills quando percebe uma rotina, ou quando você pede "aprenda a fazer isso".
- Uma skill proposta pela IA nasce como **rascunho**. As permissões extras dela só valem depois que você aprova.
- Se a IA editar uma skill ativa, ela volta a ser rascunho.

Arquivo `~/.nexo/skills/<nome>/SKILL.md`:
```markdown
---
name: fechar-caixa
description: "Quando pedirem o fechamento do caixa do dia."
status: active
permissions:
  fs_write: allow
---
1. Leia ~/Caixa/hoje.csv
2. Some por forma de pagamento
3. Grave o resumo em ~/Caixa/fechamentos/AAAA-MM-DD.md
```

## Segurança

- Os agentes só enxergam as pastas listadas em Configurações. A pasta `~/.nexo` é protegida.
- Comandos de terminal rodam isolados (bubblewrap): o sistema fica somente leitura e só as pastas permitidas aceitam gravação.
- Na própria máquina não há login. De outro aparelho, exige senha, sessão por cookie e atraso progressivo contra força bruta. As configurações de acesso remoto só podem ser alteradas na máquina.
- Há proteção contra sites que tentem usar o Nexo pelo seu navegador (verificação de Host contra DNS rebinding).
- Conteúdo de páginas e arquivos é tratado como dado, não como ordem. Ainda assim, o modelo pode ser enganado, por isso as ações que alteram algo passam por você.
- Clicar e digitar na tela pedem aprovação. Para tarefas longas de tela, use "Sempre permitir" e revogue depois em Permissões.

## Usar sem a ISO (num Linux que já existe)

```bash
sudo ./install.sh                  # serviço + interface em http://127.0.0.1:7070
sudo ./install.sh --kiosk          # liga direto no Nexo em tela cheia
pip install -r requirements.txt && python3 -m nexo   # modo desenvolvimento
```

## Testes

```bash
python3 tests/test_flow.py     # tarefas, aprovações, desfazer, skills, políticas
python3 tests/test_extras.py   # API do Claude, busca, tela (Xvfb), acesso remoto, voz
```

## Estrutura

```
nexo/              núcleo (kernel, ferramentas, skills, memória, API, interface)
  kernel.py        fila, agentes, permissões, aprovações, snapshots, agendador
  tools.py         ferramentas: arquivos, terminal, web, tela, Claude Code, memória, skills
  llm.py           Claude (busca, cache, imagens) e APIs compatíveis com OpenAI
  remote.py        acesso pelo celular (HTTPS + senha)
  voice.py         transcrição local
  server.py        API HTTP + eventos ao vivo
  ui/index.html    interface
iso/               receita da ISO (live-build): pacotes, hook, atalhos, build-iso.sh
.github/workflows  geração automática da ISO no GitHub
install.sh         instalação num Linux existente
```
