"""Ferramentas do sistema. Cada uma declara um nível de risco:
  safe         -> executa direto (leitura, memória, rascunho de skill)
  ask          -> pede aprovação, a não ser que o usuário/skill aprovada permita
  irreversible -> SEMPRE pede aprovação (o usuário só pode bloquear, nunca liberar de vez)
"""
import asyncio
import html
import inspect
import json
import os
import platform
import re
import shutil
import time
from pathlib import Path

import httpx

TOOLS = {}


class ToolError(Exception):
    pass


def tool(name, description, params=None, risk="safe", required=None):
    params = params or {}

    def deco(fn):
        TOOLS[name] = {
            "name": name, "description": description, "risk": risk, "fn": fn,
            "schema": {"type": "object", "properties": params,
                       "required": list(params.keys()) if required is None else required},
        }
        return fn
    return deco


def S(desc, t="string"):
    return {"type": t, "description": desc}


def public_tools():
    return [{k: v for k, v in t.items() if k != "fn"} for t in TOOLS.values()]


async def call_tool(ctx, name, args):
    t = TOOLS.get(name)
    if not t:
        raise ToolError(f"Ferramenta desconhecida: {name}")
    if not isinstance(args, dict):
        raise ToolError("Argumentos inválidos.")
    sig = inspect.signature(t["fn"])
    accepted = {k: v for k, v in args.items() if k in sig.parameters}
    missing = [r for r in t["schema"]["required"] if r not in accepted]
    if missing:
        raise ToolError("Faltando argumento(s): " + ", ".join(missing))
    res = t["fn"](ctx, **accepted)
    if inspect.isawaitable(res):
        res = await res
    if isinstance(res, dict) and "_blocks" in res:
        return res["_blocks"]
    if not isinstance(res, str):
        res = json.dumps(res, ensure_ascii=False, indent=1, default=str)
    return res


# ---------------------------------------------------------------- caminhos
def _path(ctx, p, must_exist=False):
    path = Path(os.path.expanduser(str(p))).resolve()
    internal = ctx.settings.home.resolve()
    if path == internal or internal in path.parents:
        raise ToolError("A pasta interna do Nexo é protegida. Use as ferramentas de skill/memória.")
    roots = [Path(os.path.expanduser(r)).resolve() for r in ctx.settings["roots"]]
    if not any(path == r or r in path.parents for r in roots):
        raise ToolError(f"Fora das pastas permitidas ({', '.join(map(str, roots))}): {path}")
    if must_exist and not path.exists():
        raise ToolError(f"Não existe: {path}")
    return path


# ---------------------------------------------------------------- arquivos
@tool("fs_list", "Lista o conteúdo de uma pasta (nome, tipo, tamanho, data).",
      {"path": S("Caminho da pasta. ~ = pasta pessoal.")})
def fs_list(ctx, path):
    p = _path(ctx, path, True)
    if not p.is_dir():
        raise ToolError("Não é uma pasta.")
    out = []
    for e in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:500]:
        try:
            st = e.stat()
            out.append(f"{'[pasta]' if e.is_dir() else '[arq]  '} {e.name}  {st.st_size}B  "
                       f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(st.st_mtime))}")
        except OSError:
            out.append(f"[?] {e.name}")
    return f"{p}\n" + ("\n".join(out) or "(vazia)")


@tool("fs_read", "Lê um arquivo de texto.", {"path": S("Caminho do arquivo.")})
def fs_read(ctx, path):
    p = _path(ctx, path, True)
    if p.stat().st_size > 2_000_000:
        raise ToolError("Arquivo grande demais para ler inteiro (>2 MB).")
    return p.read_text(encoding="utf-8", errors="replace")


@tool("fs_write", "Cria ou sobrescreve um arquivo de texto (com snapshot para desfazer).",
      {"path": S("Caminho do arquivo."), "content": S("Conteúdo completo."),
       "append": S("true para acrescentar ao final.", "boolean")},
      risk="ask", required=["path", "content"])
def fs_write(ctx, path, content, append=False):
    p = _path(ctx, path)
    ctx.snapshot(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a" if append else "w", encoding="utf-8") as f:
        f.write(content)
    return f"Gravado: {p} ({len(content)} caracteres)."


@tool("fs_move", "Move ou renomeia um arquivo/pasta.",
      {"src": S("Origem."), "dst": S("Destino.")}, risk="ask")
def fs_move(ctx, src, dst):
    s, d = _path(ctx, src, True), _path(ctx, dst)
    if d.exists() and d.is_dir():
        d = d / s.name
    if d.exists():
        raise ToolError(f"Destino já existe: {d}")
    d.parent.mkdir(parents=True, exist_ok=True)
    ctx.snapshot_move(s, d)
    shutil.move(str(s), str(d))
    return f"Movido: {s} -> {d}"


@tool("fs_delete", "Apaga um arquivo ou pasta (vai para a lixeira do Nexo; dá para desfazer).",
      {"path": S("Caminho.")}, risk="ask")
def fs_delete(ctx, path):
    p = _path(ctx, path, True)
    ctx.snapshot(p, move=True)
    return f"Apagado (recuperável em Histórico > Desfazer): {p}"


# ---------------------------------------------------------------- shell / sistema
@tool("shell_run", "Executa um comando no terminal (bash). Use para o que as outras ferramentas não cobrem.",
      {"command": S("Comando bash."), "cwd": S("Pasta de trabalho (opcional).")},
      risk="ask", required=["command"])
async def shell_run(ctx, command, cwd=None):
    wd = _path(ctx, cwd or ctx.settings["roots"][0], True)
    argv = ["bash", "-lc", command]
    bwrap = shutil.which("bwrap")
    if ctx.settings.get("sandbox_shell") and bwrap:
        argv = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                "--tmpfs", str(ctx.settings.home)]
        for r in ctx.settings["roots"]:
            argv += ["--bind", os.path.expanduser(r), os.path.expanduser(r)]
        argv += ["--unshare-pid", "--die-with-parent", "--chdir", str(wd), "bash", "-lc", command]
    proc = await asyncio.create_subprocess_exec(*argv, cwd=str(wd), stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=180)
    except asyncio.TimeoutError:
        proc.kill()
        raise ToolError("Comando passou de 180 s e foi encerrado.")
    text = out.decode("utf-8", errors="replace")
    if len(text) > 10000:
        text = text[:5000] + "\n...[cortado]...\n" + text[-4000:]
    return f"(código de saída {proc.returncode})\n{text}"


@tool("open_target", "Abre um arquivo, pasta, programa ou endereço na tela do usuário (xdg-open).",
      {"target": S("Caminho, URL ou nome de programa.")}, risk="ask")
async def open_target(ctx, target):
    opener = shutil.which("xdg-open")
    if not opener:
        raise ToolError("xdg-open não disponível neste sistema.")
    await asyncio.create_subprocess_exec(opener, target, stdout=asyncio.subprocess.DEVNULL,
                                         stderr=asyncio.subprocess.DEVNULL)
    return f"Abrindo {target}"


@tool("system_info", "Informações do sistema: data/hora, máquina, disco, memória.", {})
def system_info(ctx):
    du = shutil.disk_usage(os.path.expanduser("~"))
    info = {"agora": time.strftime("%Y-%m-%d %H:%M:%S %Z"), "sistema": platform.platform(),
            "host": platform.node(), "disco_livre_GB": round(du.free / 1e9, 1),
            "disco_total_GB": round(du.total / 1e9, 1), "pastas_permitidas": ctx.settings["roots"]}
    try:
        mem = dict(line.split(":", 1) for line in open("/proc/meminfo").read().splitlines()[:3])
        info["memoria"] = {k: v.strip() for k, v in mem.items()}
    except OSError:
        pass
    return info


# ---------------------------------------------------------------- web
@tool("web_fetch", "Baixa uma página web e devolve o texto (somente leitura).", {"url": S("Endereço http(s).")})
async def web_fetch(ctx, url):
    if not re.match(r"^https?://", url):
        raise ToolError("Use um endereço http(s).")
    async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                 headers={"User-Agent": "NexoOS/0.1"}) as c:
        r = await c.get(url)
    body = r.text
    if "html" in r.headers.get("content-type", ""):
        body = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", body)
        body = re.sub(r"(?s)<[^>]+>", " ", body)
        body = html.unescape(re.sub(r"\s+", " ", body))
    return f"HTTP {r.status_code}\n{body[:12000]}"


# ---------------------------------------------------------------- memória
@tool("memory_remember", "Guarda um fato duradouro sobre o usuário, suas preferências ou seu ambiente.",
      {"text": S("O fato, em uma frase."), "tags": S("Palavras-chave separadas por vírgula (opcional).")},
      required=["text"])
def memory_remember(ctx, text, tags=""):
    mid = ctx.db.remember(text, tags, source=f"task:{ctx.task['id']}")
    ctx.emit("memory", {"id": mid, "text": text})
    return f"Memorizado (#{mid})."


@tool("memory_recall", "Busca na memória do sistema.", {"query": S("O que procurar.")})
def memory_recall(ctx, query):
    rows = ctx.db.recall(query, 10)
    return "\n".join(f"#{r['id']}: {r['text']}" for r in rows) or "Nada encontrado."


@tool("memory_forget", "Apaga um item da memória.", {"id": S("Número do item.", "integer")}, risk="ask")
def memory_forget(ctx, id):
    ctx.db.forget(int(id))
    return f"Item #{id} esquecido."


# ---------------------------------------------------------------- skills
@tool("skill_list", "Lista as skills instaladas (ativas e rascunhos).", {})
def skill_list(ctx):
    return [{"name": s["name"], "description": s["description"], "status": s["status"]}
            for s in ctx.skills.all().values()]


@tool("skill_load", "Carrega as instruções completas de uma skill ativa para seguir nesta tarefa.",
      {"name": S("Nome da skill.")})
def skill_load(ctx, name):
    s = ctx.skills.get(name)
    if not s:
        raise ToolError("Skill não encontrada.")
    if s["status"] != "active":
        raise ToolError("Essa skill é um rascunho aguardando aprovação do usuário.")
    if name not in ctx.task["skills"]:
        ctx.task["skills"].append(name)
    return f"# Skill: {name}\n{s['instructions']}"


@tool("skill_create",
      "Cria ou atualiza uma skill (procedimento reutilizável). Fica como RASCUNHO até o usuário aprovar. "
      "Use quando o usuário pedir ou quando perceber um procedimento que vai se repetir.",
      {"name": S("Nome curto com hífens, ex.: fechar-caixa."),
       "description": S("Uma linha: quando usar esta skill."),
       "instructions": S("Passo a passo em linguagem natural, incluindo pastas, formatos e preferências."),
       "permissions": {"type": "object", "description": "Opcional: {ferramenta: allow} que a skill precisa "
                                                         "para rodar sem pedir aprovação a cada passo."}},
      required=["name", "description", "instructions"])
def skill_create(ctx, name, description, instructions, permissions=None):
    try:
        s = ctx.skills.write(name, description, instructions, permissions or {}, status="draft", created_by="ai")
    except ValueError as e:
        raise ToolError(str(e))
    ctx.emit("skill_draft", {"name": s["name"], "description": s["description"]})
    return f"Skill '{s['name']}' salva como rascunho. O usuário precisa aprovar em Skills para ativá-la."


# ---------------------------------------------------------------- tarefas / agendamento / aviso
@tool("task_spawn", "Cria uma subtarefa executada por outro agente em paralelo. Devolve o id.",
      {"goal": S("Objetivo completo e autossuficiente da subtarefa.")})
def task_spawn(ctx, goal):
    t = ctx.kernel.create_task(goal, origin="agent", parent_id=ctx.task["id"])
    return f"Subtarefa criada: {t['id']}. Consulte com task_status."


@tool("task_status", "Consulta status e resultado de uma tarefa.", {"id": S("Id da tarefa.")})
def task_status(ctx, id):
    t = ctx.db.get_task(id)
    if not t:
        raise ToolError("Tarefa não encontrada.")
    return {"id": t["id"], "status": t["status"], "resultado": t.get("result")}


@tool("schedule_create", "Agenda um objetivo para rodar sozinho periodicamente.",
      {"goal": S("O que fazer a cada execução."), "every_minutes": S("Intervalo em minutos.", "integer")},
      risk="ask")
def schedule_create(ctx, goal, every_minutes):
    every = max(5, int(every_minutes))
    sid = ctx.db.add_schedule(goal, every)
    return f"Agendado ({sid}) a cada {every} min."


@tool("notify_user", "Envia um aviso para a caixa de entrada do usuário sem encerrar a tarefa.",
      {"message": S("Mensagem curta.")})
def notify_user(ctx, message):
    ctx.emit("notify", {"message": message})
    return "Aviso enviado."


# ---------------------------------------------------------------- controle da tela (X11)
# O Claude vê a tela por capturas e age com mouse/teclado via xdotool.
# As coordenadas são sempre as da imagem de captura (já reduzida); o Nexo converte para a tela real.
SHOT_MAX_W = 1280


def _x_env():
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    return env


async def _run(*argv, timeout=20):
    p = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE, env=_x_env())
    out, err = await asyncio.wait_for(p.communicate(), timeout=timeout)
    if p.returncode != 0:
        raise ToolError(f"{argv[0]} falhou: {err.decode(errors='replace')[:300]}")
    return out.decode(errors="replace")


def _need(*bins):
    miss = [b for b in bins if not shutil.which(b)]
    if miss:
        raise ToolError("Controle de tela indisponível (faltando: " + ", ".join(miss) +
                        "). No Nexo OS já vem instalado; em outro Linux: sudo apt install xdotool scrot imagemagick")


async def _screen_size():
    w, h = (await _run("xdotool", "getdisplaygeometry")).split()
    return int(w), int(h)


async def _capture(note=""):
    import base64
    import tempfile
    magick = shutil.which("magick") or shutil.which("convert")
    _need("xdotool", "scrot")
    if not magick:
        _need("convert")
    w, h = await _screen_size()
    scale = max(1.0, w / SHOT_MAX_W)
    with tempfile.TemporaryDirectory() as d:
        raw, out = os.path.join(d, "s.png"), os.path.join(d, "s.jpg")
        await _run("scrot", "-o", "-p", raw)
        await _run(magick, raw, "-resize", f"{int(w / scale)}x{int(h / scale)}!", "-quality", "75", out)
        data = base64.b64encode(open(out, "rb").read()).decode()
    sw, sh = int(w / scale), int(h / scale)
    _SCALE["v"] = scale
    text = (f"{note}Captura da tela: {sw}x{sh} (use coordenadas desta imagem). "
            f"Tela real: {w}x{h}.").strip()
    return {"_blocks": [{"type": "text", "text": text},
                        {"type": "image", "media_type": "image/jpeg", "data": data}]}


_SCALE = {"v": 1.0}


def _real(x, y):
    sc = _SCALE["v"]
    return str(int(round(float(x) * sc))), str(int(round(float(y) * sc)))


@tool("screen_view", "Tira uma captura da tela para ver o que está aberto. Use antes de clicar.", {})
async def screen_view(ctx):
    return await _capture()


@tool("screen_click", "Clica num ponto da tela (coordenadas da última captura). Devolve nova captura.",
      {"x": S("X na captura", "integer"), "y": S("Y na captura", "integer"),
       "button": S("left, right ou middle (padrão left)"), "double": S("true para clique duplo", "boolean")},
      risk="ask", required=["x", "y"])
async def screen_click(ctx, x, y, button="left", double=False):
    _need("xdotool")
    rx, ry = _real(x, y)
    b = {"left": "1", "middle": "2", "right": "3"}.get(button or "left", "1")
    args = ["xdotool", "mousemove", rx, ry, "click"] + (["--repeat", "2", "--delay", "120"] if double else []) + [b]
    await _run(*args)
    await asyncio.sleep(0.7)
    return await _capture(f"Cliquei em ({x},{y}). ")


@tool("screen_type", "Digita um texto no campo que está com foco. Devolve nova captura.",
      {"text": S("Texto a digitar")}, risk="ask")
async def screen_type(ctx, text):
    _need("xdotool")
    await _run("xdotool", "type", "--delay", "25", "--", text, timeout=120)
    await asyncio.sleep(0.4)
    return await _capture("Digitado. ")


@tool("screen_key", "Pressiona tecla ou atalho (ex.: Return, ctrl+s, alt+Tab, super). Devolve nova captura.",
      {"keys": S("Tecla(s) no formato xdotool; vários atalhos separados por espaço")}, risk="ask")
async def screen_key(ctx, keys):
    _need("xdotool")
    await _run("xdotool", "key", "--delay", "80", *keys.split())
    await asyncio.sleep(0.6)
    return await _capture(f"Pressionei {keys}. ")


@tool("screen_scroll", "Rola a tela no ponto indicado. Devolve nova captura.",
      {"x": S("X na captura", "integer"), "y": S("Y na captura", "integer"),
       "direction": S("up ou down"), "amount": S("Quantidade (padrão 5)", "integer")},
      risk="ask", required=["x", "y", "direction"])
async def screen_scroll(ctx, x, y, direction, amount=5):
    _need("xdotool")
    rx, ry = _real(x, y)
    await _run("xdotool", "mousemove", rx, ry, "click", "--repeat", str(max(1, int(amount))),
               "5" if direction == "down" else "4")
    await asyncio.sleep(0.5)
    return await _capture()


# ---------------------------------------------------------------- Claude Code (assinatura)
def _claude_bin():
    for c in (shutil.which("claude"), os.path.expanduser("~/.local/bin/claude"), "/usr/local/bin/claude"):
        if c and os.path.exists(c):
            return c
    return None


@tool("claude_code_run",
      "Delega um trabalho de programação/terminal ao Claude Code (usa a assinatura Pro/Max do usuário). "
      "Bom para criar ou corrigir projetos de código, scripts e automações dentro de uma pasta.",
      {"prompt": S("Instrução completa para o Claude Code."), "cwd": S("Pasta do projeto.")}, risk="ask")
async def claude_code_run(ctx, prompt, cwd):
    exe = _claude_bin()
    if not exe:
        raise ToolError("Claude Code não está instalado/logado. Abra 'Claude Code' no menu uma vez para entrar.")
    wd = _path(ctx, cwd)
    wd.mkdir(parents=True, exist_ok=True)
    p = await asyncio.create_subprocess_exec(exe, "-p", prompt, "--output-format", "text",
                                             "--permission-mode", "acceptEdits", cwd=str(wd),
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout=1800)
    except asyncio.TimeoutError:
        p.kill()
        raise ToolError("Claude Code passou de 30 minutos e foi encerrado.")
    text = out.decode(errors="replace")
    return f"(código {p.returncode})\n" + (text[-12000:] if len(text) > 12000 else text)
