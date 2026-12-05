"""Skills: pastas com SKILL.md (frontmatter YAML + instruções).

Formato:
---
name: organizar-downloads
description: Quando usar esta skill (uma linha).
status: active | draft        # draft = criada pela IA, aguardando aprovação do usuário
created_by: user | ai | system
permissions:                  # permissões extras que valem só quando a skill está em uso
  fs_move: allow
---
Instruções em linguagem natural...

Regra de segurança: toda skill escrita pela IA nasce (ou volta a ser) rascunho.
As permissões dela só valem depois que o usuário aprova.
"""
import re
import shutil
from pathlib import Path

import yaml

BUILTIN = Path(__file__).parent / "skills_builtin"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")


def parse(text):
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if not m:
        return {}, text.strip()
    return (yaml.safe_load(m.group(1)) or {}), m.group(2).strip()


class Skills:
    def __init__(self, settings):
        self.user_dir = settings.home / "skills"
        self.user_dir.mkdir(parents=True, exist_ok=True)

    def all(self):
        out = {}
        for base, builtin in ((BUILTIN, True), (self.user_dir, False)):
            if not base.exists():
                continue
            for f in sorted(base.glob("*/SKILL.md")):
                try:
                    meta, body = parse(f.read_text(encoding="utf-8"))
                except Exception as e:  # skill quebrada não derruba o sistema
                    meta, body = {"description": f"(erro ao ler: {e})", "status": "draft"}, ""
                name = meta.get("name") or f.parent.name
                out[name] = {
                    "name": name,
                    "description": meta.get("description", ""),
                    "status": meta.get("status", "active"),
                    "created_by": meta.get("created_by", "system" if builtin else "user"),
                    "permissions": meta.get("permissions") or {},
                    "instructions": body,
                    "builtin": builtin,
                }
        return out

    def get(self, name):
        return self.all().get(name)

    def active(self):
        return [s for s in self.all().values() if s["status"] == "active"]

    def write(self, name, description, instructions, permissions=None, status="draft", created_by="ai"):
        name = (name or "").strip().lower()
        if not NAME_RE.match(name):
            raise ValueError("Nome de skill inválido: use letras minúsculas, números e hífen (ex.: fechar-caixa).")
        cur = self.get(name)
        if cur and cur["builtin"]:
            raise ValueError("Essa é uma skill do sistema; crie outra com nome diferente.")
        perms = {k: v for k, v in (permissions or {}).items() if v in ("allow", "ask", "deny")}
        meta = {"name": name, "description": (description or "").strip(), "status": status,
                "created_by": created_by, "permissions": perms}
        d = self.user_dir / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n\n"
            + (instructions or "").strip() + "\n", encoding="utf-8")
        return self.get(name)

    def set_status(self, name, status):
        s = self.get(name)
        if not s:
            raise ValueError("Skill não encontrada.")
        if s["builtin"]:
            raise ValueError("Skills do sistema não mudam de status.")
        return self.write(name, s["description"], s["instructions"], s["permissions"], status, s["created_by"])

    def delete(self, name):
        s = self.get(name)
        if not s or s["builtin"]:
            raise ValueError("Só dá para apagar skills do usuário.")
        shutil.rmtree(self.user_dir / name)
