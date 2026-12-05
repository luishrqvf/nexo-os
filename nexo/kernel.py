"""Núcleo do Nexo: fila de tarefas, agentes, permissões, aprovações, snapshots e agendador."""
import asyncio
import json
import shutil
import time
import traceback
from pathlib import Path

from . import llm
from .db import DB, new_id
from .skills import Skills
from .tools import TOOLS, ToolError, call_tool, public_tools

ACTIVE = ("queued", "running")
KEEP_IMAGES = 3


def _prune_images(messages):
    """Mantém só as últimas capturas de tela no histórico (economia de tokens e de disco)."""
    seen = 0
    for m in reversed(messages):
        if m["role"] == "tool" and isinstance(m["content"], list):
            if any(b.get("type") == "image" for b in m["content"]):
                seen += 1
                if seen > KEEP_IMAGES:
                    m["content"] = [b if b.get("type") != "image" else
                                    {"type": "text", "text": "[captura antiga removida]"} for b in m["content"]]


class Ctx:
    """O que uma ferramenta enxerga durante a execução."""

    def __init__(self, kernel, task):
        self.kernel, self.task = kernel, task
        self.db, self.settings, self.skills = kernel.db, kernel.settings, kernel.skills

    def emit(self, kind, data):
        self.kernel.emit(kind, data, self.task["id"])

    def _backup_dir(self):
        sid = new_id()
        d = self.settings.home / "snapshots" / sid
        d.mkdir(parents=True, exist_ok=True)
        return sid, d

    def snapshot(self, path: Path, move=False):
        """Guarda o estado atual de `path` antes de alterar. move=True tira o original do lugar (lixeira)."""
        if path.exists():
            _, d = self._backup_dir()
            backup = d / path.name
            if move:
                shutil.move(str(path), str(backup))
            elif path.is_dir():
                shutil.copytree(path, backup)
            else:
                shutil.copy2(path, backup)
            self.db.add_snapshot(self.task["id"], str(path), str(backup), 1)
        else:
            self.db.add_snapshot(self.task["id"], str(path), "", 0)

    def snapshot_move(self, src: Path, dst: Path):
        self.db.add_snapshot(self.task["id"], str(dst), str(src), 2)


class Kernel:
    def __init__(self, settings):
        self.settings = settings
        self.db = DB(settings.home / "nexo.db")
        self.skills = Skills(settings)
        self.queue = asyncio.Queue()
        self.subscribers = set()
        self.mock_script = []
        self._running = set()
        self._bg = []

    # ------------------------------------------------------------ ciclo de vida
    async def start(self):
        for t in self.db.q("SELECT id FROM tasks WHERE status IN ('queued','running')"):
            self.db.set_status(t["id"], "queued")
            self.queue.put_nowait(t["id"])
        self._bg = [asyncio.create_task(self._worker()) for _ in range(int(self.settings["workers"]))]
        self._bg.append(asyncio.create_task(self._scheduler()))
        self.emit("system", {"message": "Nexo iniciado"})

    async def stop(self):
        for t in self._bg:
            t.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)

    def emit(self, kind, data, task_id=None):
        ev = self.db.add_event(kind, data, task_id)
        for q in list(self.subscribers):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass
        return ev

    # ------------------------------------------------------------ API de tarefas
    def create_task(self, goal, origin="user", parent_id=None):
        t = self.db.create_task(goal, origin, parent_id)
        self.emit("task_created", {"title": t["title"], "origin": origin, "parent_id": parent_id}, t["id"])
        self.queue.put_nowait(t["id"])
        return t

    def reply(self, task_id, text):
        t = self.db.get_task(task_id)
        if not t:
            raise ValueError("Tarefa não encontrada.")
        if t["status"] in ACTIVE or t["status"] == "waiting_approval":
            raise ValueError("A tarefa ainda está em andamento.")
        t["messages"].append({"role": "user", "content": text})
        t["status"] = "queued"
        t["steps"] = 0
        self.db.save_task(t)
        self.emit("user_reply", {"text": text}, task_id)
        self.queue.put_nowait(task_id)

    def cancel(self, task_id):
        self.db.set_status(task_id, "cancelled", "Cancelada pelo usuário.")
        for a in self.db.q("SELECT id FROM approvals WHERE task_id=? AND status='pending'", (task_id,)):
            self.db.decide_approval(a["id"], False)
        self.emit("task_cancelled", {}, task_id)

    def decide(self, approval_id, approve, always=False):
        a = self.db.get_approval(approval_id)
        if not a or a["status"] != "pending":
            raise ValueError("Aprovação inexistente ou já decidida.")
        self.db.decide_approval(approval_id, approve)
        if always and approve and TOOLS.get(a["tool"], {}).get("risk") != "irreversible":
            self.db.set_policy(a["tool"], "allow")
        self.emit("approval_decided", {"tool": a["tool"], "approved": approve, "always": always}, a["task_id"])
        t = self.db.get_task(a["task_id"])
        if t and t["status"] == "waiting_approval":
            self.db.set_status(t["id"], "queued")
            self.queue.put_nowait(t["id"])

    def restore_snapshot(self, sid):
        rows = self.db.q("SELECT * FROM snapshots WHERE id=?", (sid,))
        if not rows:
            raise ValueError("Snapshot não encontrado.")
        s = rows[0]
        if s["restored"]:
            raise ValueError("Já desfeito.")
        p = Path(s["path"])

        def _rm(x):
            if x.is_dir() and not x.is_symlink():
                shutil.rmtree(x)
            elif x.exists() or x.is_symlink():
                x.unlink()

        if s["existed"] == 2:                      # movimento: volta para a origem
            if p.exists():
                shutil.move(str(p), s["backup"])
        elif s["existed"] == 1:                    # existia: recoloca a cópia
            _rm(p)
            p.parent.mkdir(parents=True, exist_ok=True)
            b = Path(s["backup"])
            shutil.copytree(b, p) if b.is_dir() else shutil.copy2(b, p)
        else:                                      # não existia: remove o que foi criado
            _rm(p)
        self.db.x("UPDATE snapshots SET restored=1 WHERE id=?", (sid,))
        self.emit("undo", {"path": s["path"]}, s["task_id"])

    # ------------------------------------------------------------ permissões
    def permission(self, tool_name, task):
        t = TOOLS.get(tool_name)
        if not t:
            return "allow"  # call_tool devolve o erro de ferramenta desconhecida
        policy = self.db.policies().get(tool_name)
        if policy == "deny":
            return "deny"
        if t["risk"] == "irreversible":
            return "ask"
        if policy in ("allow", "ask"):
            return policy
        for name in task["skills"]:
            s = self.skills.get(name)
            if s and s["status"] == "active" and s["permissions"].get(tool_name) == "allow":
                return "allow"
        return "allow" if t["risk"] == "safe" else "ask"

    # ------------------------------------------------------------ agente
    def system_prompt(self, task):
        skills = self.skills.active()
        mem = self.db.recall(task["goal"], 8)
        user = self.settings.get("user_name") or "o usuário"
        lines = [
            f"Você é o Nexo, o sistema operacional de {user}. Você transforma pedidos em ações reais "
            "usando as ferramentas disponíveis, com cuidado e transparência.",
            f"Hoje: {time.strftime('%d/%m/%Y')} (hora exata: system_info). Pastas que você pode usar: {', '.join(self.settings['roots'])}.",
            "",
            "Como trabalhar:",
            "- Investigue antes de agir (liste, leia). Prefira o menor número de passos.",
            "- Ações que alteram algo podem exigir aprovação do usuário; o sistema cuida disso, apenas chame a ferramenta.",
            "- Se uma ação for negada, não insista: siga sem ela ou explique o que precisaria.",
            "- Para trabalhos grandes e independentes, use task_spawn para dividir entre agentes.",
            *(["- Para fatos atuais, notícias, preços ou documentação, pesquise na web (web_search) e cite as fontes."]
              if self.settings["llm"]["provider"] == "anthropic" and self.settings.get("web_search", True)
              else ["- Para ler páginas da web use web_fetch."]),
            "- Controle da tela (screen_*): use só quando não houver ferramenta direta (arquivos, terminal, "
            "open_target). Sempre veja a tela (screen_view) antes de clicar e confira o resultado depois. "
            "A janela do Nexo pode estar visível: não clique nela.",
            "- Trabalhos de programação maiores: delegue ao Claude Code (claude_code_run) numa pasta de projeto.",
            "- Termine com uma resposta curta em português dizendo o que foi feito e o resultado.",
            "",
            "Personalização (o sistema aprende com o uso):",
            "- Quando o usuário revelar uma preferência ou fato duradouro, guarde com memory_remember.",
            "- Quando o usuário pedir, ou quando um procedimento claramente vai se repetir, registre-o com "
            "skill_create (vira rascunho até o usuário aprovar). Escreva instruções concretas: pastas, formatos, critérios.",
            "- Se uma skill abaixo se aplica ao pedido, chame skill_load antes de agir e siga as instruções dela.",
            "",
            "Skills ativas:",
        ]
        lines += [f"- {s['name']}: {s['description']}" for s in skills] or ["- (nenhuma)"]
        if mem:
            lines += ["", "Memória relevante:"] + [f"- {m['text']}" for m in mem]
        return "\n".join(lines)

    async def run(self, task_id):
        t = self.db.get_task(task_id)
        if not t or t["status"] in ("done", "failed", "cancelled"):
            return
        t["status"] = "running"
        self.db.save_task(t)
        self.emit("task_running", {}, task_id)
        ctx = Ctx(self, t)
        max_steps = int(self.settings["max_steps"])

        if await self._process_pending(ctx) == "paused":
            return
        tools = public_tools()
        while t["steps"] < max_steps:
            if self._cancelled(task_id):
                return
            resp = await llm.chat(self.settings, self.system_prompt(t), t["messages"], tools, self.mock_script)
            if self._cancelled(task_id):
                return
            t["steps"] += 1
            msg = {"role": "assistant", "content": resp.text, "tool_calls": resp.tool_calls}
            if resp.raw:
                msg["raw"] = resp.raw
                for b in resp.raw:
                    if b.get("type") == "server_tool_use" and b.get("name") == "web_search":
                        self.emit("tool", {"tool": "web_search", "args": b.get("input", {}), "decision": "allow",
                                           "result": "(busca feita pela Anthropic)"}, task_id)
            t["messages"].append(msg)
            if resp.text:
                self.emit("assistant", {"text": resp.text}, task_id)
            if resp.pause and not resp.tool_calls:
                self.db.save_task(t)
                continue
            if not resp.tool_calls:
                t["status"], t["result"] = "done", resp.text or "Concluído."
                self.db.save_task(t)
                self.emit("task_done", {"result": t["result"]}, task_id)
                return
            t["pending"] = list(resp.tool_calls)
            self.db.save_task(t)
            if await self._process_pending(ctx) == "paused":
                return
        t["status"], t["result"] = "failed", f"Parei: limite de {max_steps} passos atingido."
        self.db.save_task(t)
        self.emit("task_failed", {"error": t["result"]}, task_id)

    async def _process_pending(self, ctx):
        t = ctx.task
        while t["pending"]:
            if self._cancelled(t["id"]):
                return "paused"
            call = t["pending"][0]
            decision = self.permission(call["name"], t)
            if decision == "ask":
                ap = self.db.approval_for_call(t["id"], call["id"])
                if not ap:
                    risk = TOOLS.get(call["name"], {}).get("risk", "ask")
                    ap = self.db.create_approval(t["id"], call, risk)
                    self.emit("approval_needed", {"approval_id": ap["id"], "tool": call["name"],
                                                  "args": call.get("args", {})}, t["id"])
                if ap["status"] == "pending":
                    t["status"] = "waiting_approval"
                    self.db.save_task(t)
                    return "paused"
                decision = "allow" if ap["status"] == "approved" else "deny"
            if decision == "deny":
                result = "NEGADO: o usuário ou a política do sistema não permitiu esta ação."
            else:
                try:
                    result = await call_tool(ctx, call["name"], call.get("args", {}))
                except ToolError as e:
                    result = f"ERRO: {e}"
                except Exception as e:
                    result = f"ERRO inesperado: {e}"
            if self._cancelled(t["id"]):
                return "paused"
            if isinstance(result, str) and len(result) > 14000:
                result = result[:14000] + "\n...[cortado]"
            summary = result if isinstance(result, str) else " ".join(
                b.get("text", "[imagem]") if b.get("type") == "text" else "[imagem]" for b in result)
            self.emit("tool", {"tool": call["name"], "args": call.get("args", {}), "decision": decision,
                               "result": summary[:600]}, t["id"])
            t["messages"].append({"role": "tool", "tool_call_id": call["id"], "name": call["name"],
                                  "content": result})
            _prune_images(t["messages"])
            t["pending"].pop(0)
            t["status"] = "running"
            self.db.save_task(t)
        return "ok"

    def _cancelled(self, tid):
        return self.db.get_task(tid)["status"] == "cancelled"

    # ------------------------------------------------------------ workers
    async def _worker(self):
        while True:
            tid = await self.queue.get()
            if tid in self._running:
                continue
            self._running.add(tid)
            try:
                await self.run(tid)
            except asyncio.CancelledError:
                raise
            except llm.LLMError as e:
                self.db.set_status(tid, "failed", str(e))
                self.emit("task_failed", {"error": str(e)}, tid)
            except Exception as e:
                traceback.print_exc()
                self.db.set_status(tid, "failed", f"Erro interno: {e}")
                self.emit("task_failed", {"error": str(e)}, tid)
            finally:
                self._running.discard(tid)

    async def _scheduler(self):
        while True:
            now = time.time()
            for s in self.db.q("SELECT * FROM schedules WHERE enabled=1 AND next_run<=?", (now,)):
                self.db.x("UPDATE schedules SET next_run=? WHERE id=?", (now + s["every_minutes"] * 60, s["id"]))
                self.create_task(s["goal"], origin="schedule")
            await asyncio.sleep(20)
