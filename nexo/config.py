"""Configuração do Nexo. Fica em ~/.nexo/config.json e é editável pela interface."""
import copy
import json
import os
from pathlib import Path

NEXO_HOME = Path(os.environ.get("NEXO_HOME", str(Path.home() / ".nexo"))).expanduser()

DEFAULTS = {
    "llm": {
        # anthropic = Claude (padrão do Nexo OS)
        # openai = qualquer API compatível (Ollama local, OpenAI, OpenRouter, LM Studio...)
        # mock = respostas roteirizadas (testes)
        "provider": "anthropic",
        "base_url": "https://api.anthropic.com",
        "api_key": "",
        "model": "claude-opus-5-5",
        "max_tokens": 8192,
    },
    "web_search": True,      # busca na web nativa do Claude
    "workers": 3,            # quantos agentes rodam em paralelo
    "max_steps": 40,         # limite de passos por tarefa (orçamento)
    "roots": [str(Path.home())],  # pastas que os agentes podem tocar
    "sandbox_shell": True,   # usa bubblewrap no shell quando disponível
    "host": "127.0.0.1",
    "port": 7070,
    "user_name": "",
    "voice_model": "small",  # faster-whisper: tiny | base | small | medium
    "remote": {              # acesso pelo celular/rede local (HTTPS + senha)
        "enabled": False,
        "port": 7443,
        "password_hash": "",
    },
}

SECRET_MASK = "••••••"


def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Settings:
    def __init__(self, home=None):
        self.home = Path(home or NEXO_HOME).expanduser()
        self.home.mkdir(parents=True, exist_ok=True)
        for d in ("skills", "snapshots"):
            (self.home / d).mkdir(exist_ok=True)
        self.path = self.home / "config.json"
        saved = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self.data = _merge(DEFAULTS, saved)
        if not self.path.exists():
            self.save()

    def __getitem__(self, k):
        return self.data[k]

    def get(self, k, default=None):
        return self.data.get(k, default)

    def update(self, patch):
        if patch.get("llm", {}).get("api_key") == SECRET_MASK:
            patch["llm"].pop("api_key")
        self.data = _merge(self.data, patch)
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def public(self):
        d = copy.deepcopy(self.data)
        if d["llm"].get("api_key"):
            d["llm"]["api_key"] = SECRET_MASK
        d["remote"]["has_password"] = bool(d["remote"].pop("password_hash", ""))
        return d
