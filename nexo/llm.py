"""Camada de modelos. Formato neutro de mensagens:
  {"role": "user", "content": str}
  {"role": "assistant", "content": str, "tool_calls": [{"id","name","args"}], "raw": [...blocos Anthropic...]}
  {"role": "tool", "tool_call_id": str, "name": str,
   "content": str | [{"type":"text","text":...}, {"type":"image","media_type":...,"data":base64}]}

O campo "raw" preserva os blocos originais da Anthropic (busca na web, citações), que precisam
voltar intactos na próxima chamada.
"""
import copy
import json
import uuid

import httpx

ANTHROPIC_URL = "https://api.anthropic.com"


class LLMError(Exception):
    pass


class LLMResponse:
    def __init__(self, text="", tool_calls=None, raw=None, pause=False):
        self.text = text or ""
        self.tool_calls = tool_calls or []
        self.raw = raw
        self.pause = pause      # API pausou um turno longo (busca); reenviar para continuar


async def chat(settings, system, messages, tools, mock_script=None):
    cfg = settings["llm"]
    provider = cfg.get("provider", "anthropic")
    if provider == "mock":
        return _mock(mock_script)
    if provider == "anthropic":
        return await _anthropic(cfg, system, messages, tools, settings.get("web_search", True))
    return await _openai(cfg, system, messages, tools)


def _blocks(content):
    if isinstance(content, list):
        return content
    return [{"type": "text", "text": content or ""}]


def _text_of(content):
    return "\n".join(b.get("text", "") for b in _blocks(content) if b.get("type") == "text") or "(ok)"


# ---------------- Anthropic (Claude) ----------------
def anthropic_messages(messages):
    msgs = []
    for m in messages:
        if m["role"] == "assistant":
            if m.get("raw"):
                blocks = copy.deepcopy(m["raw"])
            else:
                blocks = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": m["content"]})
                for c in m.get("tool_calls") or []:
                    blocks.append({"type": "tool_use", "id": c["id"], "name": c["name"], "input": c.get("args", {})})
            msgs.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "..."}]})
        elif m["role"] == "tool":
            inner = []
            for b in _blocks(m["content"]):
                if b.get("type") == "image":
                    inner.append({"type": "image", "source": {"type": "base64", "media_type": b["media_type"],
                                                              "data": b["data"]}})
                else:
                    inner.append({"type": "text", "text": b.get("text") or "(vazio)"})
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": inner}
            last = msgs[-1] if msgs else None
            if last and last["role"] == "user" and isinstance(last["content"], list) \
                    and last["content"] and last["content"][0].get("type") == "tool_result":
                last["content"].append(block)
            else:
                msgs.append({"role": "user", "content": [block]})
        else:
            msgs.append({"role": "user", "content": [{"type": "text", "text": m["content"]}]})
    # cache incremental: marca o último bloco da conversa
    if msgs:
        last_block = msgs[-1]["content"][-1]
        if last_block.get("type") in ("text", "tool_result", "image"):
            last_block["cache_control"] = {"type": "ephemeral"}
    return msgs


async def _anthropic(cfg, system, messages, tools, web_search):
    api_tools = [{"name": t["name"], "description": t["description"], "input_schema": t["schema"]} for t in tools]
    if api_tools:
        api_tools[-1]["cache_control"] = {"type": "ephemeral"}
    if web_search:
        api_tools.append({"type": "web_search_20250305", "name": "web_search", "max_uses": 5})
    body = {"model": cfg["model"], "max_tokens": cfg.get("max_tokens", 8192),
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": anthropic_messages(messages)}
    if api_tools:
        body["tools"] = api_tools
    base = cfg.get("base_url") or ANTHROPIC_URL
    if "anthropic" not in base:
        base = ANTHROPIC_URL
    if not cfg.get("api_key"):
        raise LLMError("Falta a chave da API da Anthropic. Configure em Configurações.")
    headers = {"x-api-key": cfg["api_key"], "anthropic-version": "2023-06-01", "content-type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=600) as c:
            r = await c.post(base.rstrip("/") + "/v1/messages", json=body, headers=headers)
    except httpx.HTTPError as e:
        raise LLMError(f"Não consegui falar com a Anthropic: {e}")
    if r.status_code >= 400:
        msg = r.text[:600]
        if r.status_code == 401:
            msg = "Chave da API inválida."
        elif r.status_code == 429:
            msg = "Limite de uso da API atingido; tente de novo em instantes."
        raise LLMError(f"Anthropic respondeu {r.status_code}: {msg}")
    data = r.json()
    content = data.get("content", [])
    text = "".join(b.get("text", "") for b in content if b["type"] == "text")
    calls = [{"id": b["id"], "name": b["name"], "args": b.get("input", {})}
             for b in content if b["type"] == "tool_use"]
    return LLMResponse(text, calls, raw=content, pause=data.get("stop_reason") == "pause_turn")


# ---------------- OpenAI-compatível (Ollama, OpenAI, OpenRouter, LM Studio...) ----------------
def openai_messages(system, messages):
    msgs = [{"role": "system", "content": system}]
    pending_imgs = []

    def flush():
        if pending_imgs:
            msgs.append({"role": "user", "content": [{"type": "text", "text": "(imagens dos resultados acima)"}] + [
                {"type": "image_url", "image_url": {"url": f"data:{b['media_type']};base64,{b['data']}"}}
                for b in pending_imgs]})
            pending_imgs.clear()

    for m in messages:
        if m["role"] == "tool":
            pending_imgs.extend(b for b in _blocks(m["content"]) if b.get("type") == "image")
            msgs.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": _text_of(m["content"])})
            continue
        flush()
        if m["role"] == "assistant":
            out = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("tool_calls"):
                out["tool_calls"] = [{"id": c["id"], "type": "function",
                                      "function": {"name": c["name"],
                                                   "arguments": json.dumps(c.get("args", {}), ensure_ascii=False)}}
                                     for c in m["tool_calls"]]
            msgs.append(out)
        else:
            msgs.append({"role": "user", "content": m["content"]})
    flush()
    return msgs


async def _openai(cfg, system, messages, tools):
    body = {"model": cfg["model"], "messages": openai_messages(system, messages),
            "max_tokens": cfg.get("max_tokens", 8192)}
    if tools:
        body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                           "parameters": t["schema"]}} for t in tools]
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=600) as c:
            r = await c.post(url, json=body, headers=headers)
    except httpx.HTTPError as e:
        raise LLMError(f"Não consegui falar com o modelo em {url}: {e}")
    if r.status_code >= 400:
        raise LLMError(f"Modelo respondeu {r.status_code}: {r.text[:500]}")
    msg = r.json()["choices"][0]["message"]
    calls = []
    for c in msg.get("tool_calls") or []:
        raw = c["function"].get("arguments") or "{}"
        try:
            args = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            args = {"_raw": raw}
        calls.append({"id": c.get("id") or uuid.uuid4().hex[:10], "name": c["function"]["name"], "args": args})
    return LLMResponse(msg.get("content") or "", calls)


# ---------------- Mock (testes) ----------------
def _mock(script):
    if not script:
        return LLMResponse("Pronto.")
    item = script.pop(0)
    if isinstance(item, str):
        return LLMResponse(item)
    calls = [{"id": uuid.uuid4().hex[:10], "name": n, "args": a} for n, a in item.get("calls", [])]
    return LLMResponse(item.get("text", ""), calls, pause=item.get("pause", False))
