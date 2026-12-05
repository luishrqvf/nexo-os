"""Testes dos recursos do Nexo OS: conversão para a API do Claude, pausa de busca, capturas,
controle de tela (precisa de Xvfb), acesso remoto com senha e voz. Rode: python3 tests/test_extras.py"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nexo import llm  # noqa: E402
from nexo.config import Settings  # noqa: E402
from nexo.kernel import Kernel, _prune_images  # noqa: E402


def test_anthropic_conversion():
    raw = [{"type": "text", "text": "Vou pesquisar."},
           {"type": "server_tool_use", "id": "srv1", "name": "web_search", "input": {"query": "x"}},
           {"type": "web_search_tool_result", "tool_use_id": "srv1", "content": []},
           {"type": "tool_use", "id": "t1", "name": "screen_view", "input": {}}]
    msgs = [{"role": "user", "content": "oi"},
            {"role": "assistant", "content": "Vou pesquisar.", "tool_calls": [{"id": "t1", "name": "screen_view",
                                                                               "args": {}}], "raw": raw},
            {"role": "tool", "tool_call_id": "t1", "name": "screen_view",
             "content": [{"type": "text", "text": "tela"}, {"type": "image", "media_type": "image/jpeg", "data": "AAA"}]}]
    out = llm.anthropic_messages(msgs)
    assert out[1]["content"][1]["type"] == "server_tool_use"           # blocos de busca preservados
    tr = out[2]["content"][0]
    assert tr["type"] == "tool_result" and tr["content"][1]["source"]["data"] == "AAA"
    assert "cache_control" in tr                                          # cache incremental
    out2 = llm.anthropic_messages(msgs + [{"role": "assistant", "content": "ok", "raw": [{"type": "text", "text": "ok"}]}])
    assert "cache_control" not in json.dumps(msgs)                       # nada gravado no histórico
    assert sum(json.dumps(m).count("cache_control") for m in out2) == 1
    print("✓ conversão Claude (busca preservada, imagens, cache)")


def test_openai_conversion():
    msgs = [{"role": "user", "content": "oi"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "screen_view", "args": {}},
                                                                {"id": "b", "name": "fs_list", "args": {}}]},
            {"role": "tool", "tool_call_id": "a", "content": [{"type": "text", "text": "t"},
                                                               {"type": "image", "media_type": "image/jpeg", "data": "Z"}]},
            {"role": "tool", "tool_call_id": "b", "content": "lista"}]
    out = llm.openai_messages("sys", msgs)
    roles = [m["role"] for m in out]
    assert roles == ["system", "user", "assistant", "tool", "tool", "user"], roles  # imagem só depois dos tool
    print("✓ conversão OpenAI-compatível (imagens após resultados)")


def test_prune():
    img = lambda: {"role": "tool", "tool_call_id": "x", "content": [{"type": "image", "media_type": "i", "data": "D"}]}
    msgs = [img() for _ in range(6)]
    _prune_images(msgs)
    kept = sum(1 for m in msgs if m["content"][0]["type"] == "image")
    assert kept == 3 and msgs[0]["content"][0]["text"] == "[captura antiga removida]"
    print("✓ limpeza de capturas antigas")


async def test_pause_and_screen():
    tmp = Path(tempfile.mkdtemp())
    (tmp / "home").mkdir()
    s = Settings(tmp / ".nexo")
    s.update({"llm": {"provider": "mock"}, "roots": [str(tmp / "home")], "sandbox_shell": False})
    k = Kernel(s)
    await k.start()
    k.mock_script += [{"text": "pesquisando…", "pause": True}, "Resposta final."]
    t = k.create_task("pesquise algo")
    for _ in range(60):
        if k.db.get_task(t["id"])["status"] == "done":
            break
        await asyncio.sleep(0.05)
    t = k.db.get_task(t["id"])
    assert t["result"] == "Resposta final." and t["steps"] == 2, t
    print("✓ pause_turn continua o turno")

    if shutil.which("Xvfb"):
        xv = subprocess.Popen(["Xvfb", ":77", "-screen", "0", "1920x1080x24"], stderr=subprocess.DEVNULL)
        os.environ["DISPLAY"] = ":77"
        time.sleep(1)
        subprocess.Popen(["xeyes"], stderr=subprocess.DEVNULL) if shutil.which("xeyes") else None
        k.db.set_policy("screen_click", "allow")
        k.mock_script += [{"calls": [("screen_view", {})]}, {"calls": [("screen_click", {"x": 640, "y": 360})]},
                          "Vi a tela."]
        t = k.create_task("olhe a tela")
        for _ in range(200):
            if k.db.get_task(t["id"])["status"] in ("done", "failed"):
                break
            await asyncio.sleep(0.05)
        t = k.db.get_task(t["id"])
        assert t["status"] == "done", t["result"]
        tool_msgs = [m for m in t["messages"] if m["role"] == "tool"]
        first = tool_msgs[0]["content"]
        assert first[1]["type"] == "image" and len(first[1]["data"]) > 1000, first[0]
        assert "1280x720" in first[0]["text"] and "1920x1080" in first[0]["text"], first[0]["text"]
        pos = subprocess.run(["xdotool", "getmouselocation"], capture_output=True, text=True).stdout
        assert "x:960 y:540" in pos, pos                              # 640x360 na captura -> 960x540 real
        print("✓ controle de tela (captura reduzida + clique na escala certa)")
        xv.terminate()
    else:
        print("- Xvfb ausente: pulando teste de tela")
    await k.stop()


def test_remote_and_voice():
    import httpx
    tmp = Path(tempfile.mkdtemp())
    env = dict(os.environ, NEXO_HOME=str(tmp / ".nexo"))
    s = Settings(tmp / ".nexo")
    s.update({"llm": {"provider": "mock"}, "port": 7171, "remote": {"port": 7444}})
    proc = subprocess.Popen([sys.executable, "-m", "nexo"], cwd=str(Path(__file__).resolve().parents[1]), env=env)
    try:
        for _ in range(50):
            try:
                httpx.get("http://127.0.0.1:7171/api/health")
                break
            except httpx.HTTPError:
                time.sleep(0.2)
        L = "http://127.0.0.1:7171"
        r = httpx.put(L + "/api/remote", json={"enabled": True})
        assert r.status_code == 400                                     # precisa de senha
        r = httpx.put(L + "/api/remote", json={"enabled": True, "password": "segredo123"}).json()
        assert r["running"], r
        assert "password_hash" not in json.dumps(httpx.get(L + "/api/settings").json())
        # ataque de DNS rebinding: Host estranho na porta local exige login
        assert httpx.get(L + "/api/tasks", headers={"Host": "evil.example:7171"}).status_code == 401
        ip = next((u for u in r["urls"]), None)
        R = ip or "https://127.0.0.1:7444"
        c = httpx.Client(verify=False, base_url=R, trust_env=False)
        if ip:
            assert c.get("/api/tasks").status_code == 401                # sem login
            assert c.get("/", follow_redirects=False).status_code in (302, 307)
            t0 = time.time()
            assert c.post("/api/login", json={"password": "errada"}).status_code == 401
            assert time.time() - t0 >= 0.9                               # atraso contra força bruta
            assert c.post("/api/login", json={"password": "segredo123"}).status_code == 200
            assert c.get("/api/tasks").status_code == 200                 # com login
            assert c.put("/api/remote", json={"enabled": False}).status_code == 403  # só pela máquina
            print("✓ acesso remoto: HTTPS, senha, sessão, bloqueios")
        else:
            print("- sem IP de rede: teste remoto parcial ok")
        v = httpx.post(L + "/api/transcribe", content=b"xx", headers={"Content-Type": "audio/webm"})
        assert v.status_code in (200, 501), v.text
        print(f"✓ voz responde ({v.status_code}: {v.json().get('detail', v.json().get('text'))[:70]})")
    finally:
        proc.terminate()
        t0 = time.time()
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
        print(f"  (servidor encerrou em {time.time() - t0:.1f}s)")


if __name__ == "__main__":
    test_anthropic_conversion()
    test_openai_conversion()
    test_prune()
    asyncio.run(test_pause_and_screen())
    test_remote_and_voice()
    print("\nTodos os testes extras passaram.")
