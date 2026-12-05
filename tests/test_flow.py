"""Teste de ponta a ponta com modelo simulado. Rode: python3 tests/test_flow.py"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nexo.config import Settings  # noqa: E402
from nexo.kernel import Kernel  # noqa: E402


async def wait(k, tid, states, timeout=5):
    for _ in range(int(timeout / 0.05)):
        t = k.db.get_task(tid)
        if t["status"] in states:
            return t
        await asyncio.sleep(0.05)
    raise AssertionError(f"timeout; status={k.db.get_task(tid)['status']}")


async def main():
    tmp = Path(tempfile.mkdtemp())
    work = tmp / "home"
    work.mkdir()
    (work / "nota.txt").write_text("original")
    s = Settings(tmp / ".nexo")
    s.update({"llm": {"provider": "mock"}, "roots": [str(work)], "sandbox_shell": False})
    k = Kernel(s)
    await k.start()

    # 1) leitura segura roda sem aprovação; escrita pede aprovação
    k.mock_script += [
        {"calls": [("fs_list", {"path": str(work)})]},
        {"calls": [("fs_write", {"path": str(work / "nota.txt"), "content": "alterado"})]},
        "Arquivo atualizado.",
    ]
    t = k.create_task("Atualize a nota")
    t = await wait(k, t["id"], ["waiting_approval"])
    ap = k.db.approvals()
    assert len(ap) == 1 and ap[0]["tool"] == "fs_write", ap
    assert (work / "nota.txt").read_text() == "original"
    k.decide(ap[0]["id"], True)
    t = await wait(k, t["id"], ["done"])
    assert (work / "nota.txt").read_text() == "alterado"
    assert t["result"] == "Arquivo atualizado."
    print("✓ aprovação e execução")

    # 2) desfazer
    snap = k.db.snapshots(t["id"])[0]
    k.restore_snapshot(snap["id"])
    assert (work / "nota.txt").read_text() == "original"
    print("✓ desfazer (snapshot)")

    # 3) negar
    k.mock_script += [{"calls": [("fs_delete", {"path": str(work / "nota.txt")})]}, "Ok, não apaguei."]
    t = k.create_task("Apague a nota")
    await wait(k, t["id"], ["waiting_approval"])
    k.decide(k.db.approvals()[0]["id"], False)
    t = await wait(k, t["id"], ["done"])
    assert (work / "nota.txt").exists()
    assert "NEGADO" in t["messages"][-2]["content"]
    print("✓ negação respeitada")

    # 4) fora das pastas permitidas / pasta interna
    k.mock_script += [{"calls": [("fs_read", {"path": "/etc/passwd"}),
                                 ("fs_read", {"path": str(s.home / "config.json")})]}, "fim"]
    t = k.create_task("Leia arquivos")
    t = await wait(k, t["id"], ["done"])
    tool_msgs = [m["content"] for m in t["messages"] if m["role"] == "tool"]
    assert all(c.startswith("ERRO") for c in tool_msgs), tool_msgs
    print("✓ isolamento de pastas")

    # 5) memória + skill criada pela IA nasce rascunho; permissões só valem após aprovação
    k.mock_script += [
        {"calls": [("memory_remember", {"text": "Prefere relatórios em Markdown"}),
                   ("skill_create", {"name": "relatorio-md", "description": "Gerar relatório em Markdown",
                                     "instructions": "1. Gere o relatório\n2. Salve em ~/relatorios",
                                     "permissions": {"fs_write": "allow"}})]},
        "Skill criada.",
    ]
    t = k.create_task("Aprenda a fazer relatórios")
    await wait(k, t["id"], ["done"])
    sk = k.skills.get("relatorio-md")
    assert sk and sk["status"] == "draft" and sk["permissions"] == {"fs_write": "allow"}
    assert k.db.recall("relatórios Markdown")
    print("✓ memória e skill em rascunho")

    # rascunho não pode ser carregado nem conceder permissão
    k.mock_script += [{"calls": [("skill_load", {"name": "relatorio-md"})]}, "x"]
    t = await wait(k, k.create_task("use a skill")["id"], ["done"])
    assert "rascunho" in t["messages"][-2]["content"]
    k.skills.set_status("relatorio-md", "active")
    k.mock_script += [{"calls": [("skill_load", {"name": "relatorio-md"})]},
                      {"calls": [("fs_write", {"path": str(work / "r.md"), "content": "# R"})]}, "feito"]
    t = await wait(k, k.create_task("faça o relatório")["id"], ["done", "waiting_approval"])
    assert t["status"] == "done" and (work / "r.md").exists(), t["status"]
    print("✓ skill aprovada concede permissão sem pedir de novo")

    # 6) 'sempre permitir' vira política; política deny bloqueia
    k.mock_script += [{"calls": [("fs_move", {"src": str(work / "r.md"), "dst": str(work / "r2.md")})]}, "ok"]
    t = k.create_task("mova")
    await wait(k, t["id"], ["waiting_approval"])
    k.decide(k.db.approvals()[0]["id"], True, always=True)
    await wait(k, t["id"], ["done"])
    assert k.db.policies()["fs_move"] == "allow" and (work / "r2.md").exists()
    k.db.set_policy("fs_write", "deny")
    k.mock_script += [{"calls": [("fs_write", {"path": str(work / "x.txt"), "content": "x"})]}, "ok"]
    await wait(k, k.create_task("escreva")["id"], ["done"])
    assert not (work / "x.txt").exists()
    print("✓ políticas (sempre permitir / bloquear)")

    # 7) desfazer movimento
    mv = [x for x in k.db.snapshots() if x["existed"] == 2][0]
    k.restore_snapshot(mv["id"])
    assert (work / "r.md").exists() and not (work / "r2.md").exists()
    print("✓ desfazer movimento")

    # 8) cancelamento durante aprovação
    k.mock_script += [{"calls": [("shell_run", {"command": "echo oi"})]}]
    t = k.create_task("rode algo")
    await wait(k, t["id"], ["waiting_approval"])
    k.cancel(t["id"])
    await asyncio.sleep(0.2)
    assert k.db.get_task(t["id"])["status"] == "cancelled" and not k.db.approvals()
    print("✓ cancelamento")

    # 9) shell aprovado
    k.mock_script += [{"calls": [("shell_run", {"command": "echo ola-nexo"})]}, "rodei"]
    t = k.create_task("rode echo")
    await wait(k, t["id"], ["waiting_approval"])
    k.decide(k.db.approvals()[0]["id"], True)
    t = await wait(k, t["id"], ["done"])
    assert "ola-nexo" in t["messages"][-2]["content"]
    print("✓ shell")

    await k.stop()
    print("\nTodos os testes passaram.")


if __name__ == "__main__":
    asyncio.run(main())
