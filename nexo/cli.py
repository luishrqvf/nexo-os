"""CLI mínima: nexo "organize meus downloads"  |  nexo --status"""
import json
import sys
import time
import urllib.request

from .config import Settings


def _req(path, body=None):
    s = Settings()
    url = f"http://{s['host']}:{s['port']}{path}"
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(r, timeout=10).read())


def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print('uso: nexo "o que fazer"   |   nexo --status')
        return
    if args[0] == "--status":
        for t in _req("/api/tasks")[:15]:
            print(f"{t['status']:<17} {t['title']}")
        pend = _req("/api/approvals")
        if pend:
            print(f"\n{len(pend)} ação(ões) aguardando aprovação na interface.")
        return
    t = _req("/api/intent", {"text": " ".join(args)})
    print(f"Tarefa {t['id']} criada. Acompanhando (Ctrl+C para sair)...")
    shown = 0
    while True:
        d = _req(f"/api/tasks/{t['id']}")
        for e in d["events"][shown:]:
            k, x = e["kind"], e["data"]
            if k == "assistant":
                print("nexo:", x["text"])
            elif k == "tool":
                print(f"  · {x['tool']} ({'negado' if x['decision'] == 'deny' else 'ok'})")
            elif k == "approval_needed":
                print(f"  ! aguardando sua aprovação para {x['tool']} (abra a interface)")
        shown = len(d["events"])
        if d["status"] in ("done", "failed", "cancelled"):
            print(f"[{d['status']}] {d.get('result') or ''}")
            return
        time.sleep(1)


if __name__ == "__main__":
    main()
