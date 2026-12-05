"""API HTTP + interface do Nexo."""
import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from . import voice
from .config import Settings
from .kernel import Kernel
from .remote import RemoteServer, Sessions, check_password, hash_password, is_local, lan_ips
from .tools import public_tools

LOGIN_HTML = """<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Nexo</title>
<style>body{margin:0;height:100vh;display:grid;place-items:center;background:#0f1115;color:#e7e9ee;
font:16px system-ui,sans-serif}form{background:#171a21;border:1px solid #2a2f3a;border-radius:14px;padding:28px;
width:min(340px,90vw)}h1{margin:0 0 18px;font-size:24px}h1 span{color:#7cc4ff}input,button{width:100%;
box-sizing:border-box;font:inherit;padding:12px;border-radius:10px;border:1px solid #2a2f3a;background:#1e222b;
color:inherit;margin-top:10px}button{background:#7cc4ff;color:#04121f;font-weight:600;border:0;cursor:pointer}
#e{color:#ff7a7a;min-height:20px;margin-top:10px;font-size:14px}</style></head><body>
<form onsubmit="go(event)"><h1>ne<span>x</span>o</h1><input id="p" type="password" placeholder="Senha" autofocus>
<button>Entrar</button><div id="e"></div></form><script>
async function go(ev){ev.preventDefault();const r=await fetch('/api/login',{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({password:document.getElementById('p').value})});
if(r.ok)location.href='/';else document.getElementById('e').textContent=(await r.json()).detail||'Erro'}
</script></body></html>"""
OPEN_PATHS = {"/login", "/api/login", "/api/health"}

UI = Path(__file__).parent / "ui" / "index.html"


def create_app(settings=None):
    settings = settings or Settings()
    kernel = Kernel(settings)
    sessions = Sessions()

    @asynccontextmanager
    async def lifespan(app):
        await kernel.start()
        await remote.apply()
        yield
        await remote.stop()
        await kernel.stop()

    app = FastAPI(title="Nexo OS", lifespan=lifespan)
    app.state.kernel = kernel
    remote = RemoteServer(app, settings)
    app.state.remote = remote

    @app.middleware("http")
    async def guard(request: Request, call_next):
        client = request.client.host if request.client else ""
        hostname = urlsplit("//" + request.headers.get("host", "")).hostname or ""
        local = is_local(client) and is_local(hostname)   # bloqueia DNS rebinding
        if local or request.url.path in OPEN_PATHS or sessions.valid(request.cookies.get("nexo_session")):
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "Faça login."}, status_code=401)
        return RedirectResponse("/login")

    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.get("/login")
    def login_page():
        return HTMLResponse(LOGIN_HTML)

    @app.post("/api/login")
    async def login(request: Request, body: dict = Body(...)):
        stored = settings["remote"].get("password_hash")
        ip = request.client.host if request.client else "?"
        if not stored or not check_password(body.get("password") or "", stored):
            sessions.fails[ip] = sessions.fails.get(ip, 0) + 1
            await asyncio.sleep(min(10, sessions.fails[ip]))
            raise HTTPException(401, "Senha incorreta.")
        sessions.fails.pop(ip, None)
        kernel.emit("remote_login", {"ip": ip})
        resp = JSONResponse({"ok": True})
        resp.set_cookie("nexo_session", sessions.new(), max_age=30 * 24 * 3600, httponly=True,
                        secure=True, samesite="strict")
        return resp

    @app.post("/api/logout")
    def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie("nexo_session")
        return resp

    @app.get("/api/remote")
    def remote_info():
        r = settings["remote"]
        return {"enabled": r.get("enabled"), "has_password": bool(r.get("password_hash")),
                "running": remote.running, "error": remote.error,
                "urls": [f"https://{ip}:{r['port']}" for ip in lan_ips()]}

    @app.put("/api/remote")
    async def remote_set(request: Request, body: dict = Body(...)):
        if not is_local(request.client.host if request.client else ""):
            raise HTTPException(403, "Altere o acesso remoto pela própria máquina.")
        patch = {"enabled": bool(body.get("enabled"))}
        pw = body.get("password") or ""
        if pw:
            if len(pw) < 6:
                raise HTTPException(400, "Use uma senha com pelo menos 6 caracteres.")
            patch["password_hash"] = hash_password(pw)
            sessions.clear()
        if patch["enabled"] and not (pw or settings["remote"].get("password_hash")):
            raise HTTPException(400, "Defina uma senha antes de ligar o acesso remoto.")
        settings.update({"remote": patch})
        await remote.apply()
        return remote_info()

    @app.post("/api/transcribe")
    async def transcribe(request: Request):
        audio = await request.body()
        try:
            text = await voice.transcribe(audio, settings.get("voice_model", "small"),
                                          request.headers.get("content-type", ""))
        except voice.VoiceError as e:
            raise HTTPException(501, str(e))
        return {"text": text}

    def bad(e):
        raise HTTPException(400, str(e))

    @app.get("/")
    def index():
        return FileResponse(UI)

    # ---------------- tarefas
    @app.post("/api/intent")
    def intent(body: dict = Body(...)):
        text = (body.get("text") or "").strip()
        if not text:
            bad("Diga o que você quer fazer.")
        return kernel.create_task(text)

    @app.get("/api/tasks")
    def tasks():
        return kernel.db.list_tasks()

    @app.get("/api/tasks/{tid}")
    def task(tid: str):
        t = kernel.db.get_task(tid)
        if not t:
            raise HTTPException(404, "Tarefa não encontrada.")
        t["events"] = kernel.db.events(tid, 500)
        t["snapshots"] = kernel.db.snapshots(tid)
        t["children"] = kernel.db.q("SELECT id,title,status FROM tasks WHERE parent_id=?", (tid,))
        return t

    @app.post("/api/tasks/{tid}/reply")
    def reply(tid: str, body: dict = Body(...)):
        try:
            kernel.reply(tid, (body.get("text") or "").strip())
        except ValueError as e:
            bad(e)
        return {"ok": True}

    @app.post("/api/tasks/{tid}/cancel")
    def cancel(tid: str):
        kernel.cancel(tid)
        return {"ok": True}

    # ---------------- aprovações
    @app.get("/api/approvals")
    def approvals(status: str = "pending"):
        return kernel.db.approvals(status)

    @app.post("/api/approvals/{aid}")
    def decide(aid: str, body: dict = Body(...)):
        try:
            kernel.decide(aid, bool(body.get("approve")), bool(body.get("always")))
        except ValueError as e:
            bad(e)
        return {"ok": True}

    # ---------------- skills
    @app.get("/api/skills")
    def skills():
        return list(kernel.skills.all().values())

    @app.post("/api/skills")
    def save_skill(body: dict = Body(...)):
        try:
            s = kernel.skills.write(body.get("name"), body.get("description"), body.get("instructions"),
                                    body.get("permissions") or {}, status=body.get("status", "active"),
                                    created_by="user")
        except ValueError as e:
            bad(e)
        kernel.emit("skill_saved", {"name": s["name"]})
        return s

    @app.post("/api/skills/{name}/status")
    def skill_status(name: str, body: dict = Body(...)):
        try:
            s = kernel.skills.set_status(name, "active" if body.get("active") else "draft")
        except ValueError as e:
            bad(e)
        kernel.emit("skill_status", {"name": name, "status": s["status"]})
        return s

    @app.delete("/api/skills/{name}")
    def del_skill(name: str):
        try:
            kernel.skills.delete(name)
        except ValueError as e:
            bad(e)
        return {"ok": True}

    # ---------------- memória
    @app.get("/api/memory")
    def memory(q: str = ""):
        return kernel.db.recall(q, 200)

    @app.post("/api/memory")
    def add_memory(body: dict = Body(...)):
        if not (body.get("text") or "").strip():
            bad("Texto vazio.")
        return {"id": kernel.db.remember(body["text"], body.get("tags", ""), "user")}

    @app.delete("/api/memory/{mid}")
    def del_memory(mid: int):
        kernel.db.forget(mid)
        return {"ok": True}

    # ---------------- permissões
    @app.get("/api/tools")
    def tools():
        pol = kernel.db.policies()
        return [{"name": t["name"], "description": t["description"], "risk": t["risk"],
                 "rule": pol.get(t["name"], "default")} for t in public_tools()]

    @app.put("/api/policies")
    def set_policy(body: dict = Body(...)):
        rule = body.get("rule")
        if rule not in ("default", "allow", "ask", "deny"):
            bad("Regra inválida.")
        kernel.db.set_policy(body["tool"], rule)
        return {"ok": True}

    # ---------------- snapshots / agendamentos / histórico
    @app.get("/api/snapshots")
    def snapshots():
        return kernel.db.snapshots()

    @app.post("/api/snapshots/{sid}/restore")
    def restore(sid: str):
        try:
            kernel.restore_snapshot(sid)
        except (ValueError, OSError) as e:
            bad(e)
        return {"ok": True}

    @app.get("/api/schedules")
    def schedules():
        return kernel.db.schedules()

    @app.post("/api/schedules")
    def add_schedule(body: dict = Body(...)):
        if not (body.get("goal") or "").strip():
            bad("Objetivo vazio.")
        return {"id": kernel.db.add_schedule(body["goal"], max(5, int(body.get("every_minutes", 60))))}

    @app.delete("/api/schedules/{sid}")
    def del_schedule(sid: str):
        kernel.db.x("DELETE FROM schedules WHERE id=?", (sid,))
        return {"ok": True}

    @app.get("/api/history")
    def history(limit: int = 300):
        return kernel.db.events(None, limit)

    # ---------------- configurações
    @app.get("/api/settings")
    def get_settings():
        return settings.public()

    @app.put("/api/settings")
    def put_settings(body: dict = Body(...)):
        allowed = {k: v for k, v in body.items() if k in ("llm", "workers", "max_steps", "roots", "sandbox_shell",
                                                            "user_name", "web_search", "voice_model")}
        settings.update(allowed)
        return settings.public()

    # ---------------- só para testes: roteiro do modelo simulado
    @app.post("/api/_mock")
    def mock(body: list = Body(...)):
        if settings["llm"]["provider"] != "mock":
            raise HTTPException(403, "Disponível apenas com o provedor simulado.")
        for item in body:
            if isinstance(item, dict) and "calls" in item:
                item["calls"] = [tuple(c) for c in item["calls"]]
            kernel.mock_script.append(item)
        return {"queued": len(kernel.mock_script)}

    # ---------------- eventos ao vivo (SSE)
    @app.get("/api/stream")
    async def stream():
        q = asyncio.Queue(maxsize=500)
        kernel.subscribers.add(q)

        async def gen():
            try:
                yield "retry: 2000\n\n"
                while True:
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                        yield "data: " + json.dumps(ev, ensure_ascii=False, default=str) + "\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
            finally:
                kernel.subscribers.discard(q)

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


def main():
    import uvicorn
    s = Settings()
    uvicorn.run(create_app(s), host=s["host"], port=int(s["port"]), log_level="warning",
                timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
