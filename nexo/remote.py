"""Acesso pela rede local (celular): HTTPS com certificado próprio + senha.

- Na própria máquina (127.0.0.1) não há login: é o seu computador.
- De outro aparelho, toda requisição precisa de sessão válida (cookie), obtida com a senha.
"""
import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import os
import secrets
import shutil
import socket
import subprocess
import time

import uvicorn

SESSION_TTL = 30 * 24 * 3600
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def hash_password(pw):
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()
    return f"pbkdf2${salt}${dk}"


def check_password(pw, stored):
    try:
        _, salt, dk = stored.split("$")
    except (ValueError, AttributeError):
        return False
    test = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()
    return hmac.compare_digest(test, dk)


def is_local(host):
    if not host or host in LOOPBACK:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    return sorted(ips)


class Sessions:
    def __init__(self):
        self.tokens = {}
        self.fails = {}

    def new(self):
        tok = secrets.token_urlsafe(32)
        self.tokens[tok] = time.time() + SESSION_TTL
        return tok

    def valid(self, tok):
        exp = self.tokens.get(tok or "")
        return bool(exp and exp > time.time())

    def clear(self):
        self.tokens.clear()


def ensure_cert(home):
    d = home / "tls"
    d.mkdir(exist_ok=True)
    cert, key = d / "cert.pem", d / "key.pem"
    if cert.exists() and key.exists():
        return str(cert), str(key)
    if not shutil.which("openssl"):
        raise RuntimeError("openssl não encontrado; não dá para criar o certificado HTTPS.")
    san = "subjectAltName=DNS:localhost,DNS:" + socket.gethostname() + "".join(f",IP:{ip}" for ip in lan_ips())
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                    "-subj", "/CN=Nexo OS", "-addext", san, "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    os.chmod(key, 0o600)
    return str(cert), str(key)


class _EmbeddedServer(uvicorn.Server):
    """Servidor extra no mesmo processo: não mexe nos sinais do processo principal."""

    def install_signal_handlers(self):
        pass

    @contextlib.contextmanager
    def capture_signals(self):
        yield


class RemoteServer:
    def __init__(self, app, settings):
        self.app, self.settings = app, settings
        self.server = None
        self.task = None
        self.error = ""

    @property
    def running(self):
        return bool(self.task and not self.task.done())

    async def apply(self):
        """Liga/desliga conforme a configuração."""
        r = self.settings["remote"]
        want = r.get("enabled") and r.get("password_hash")
        if self.running and not want:
            await self.stop()
        elif want and not self.running:
            await self.start()

    async def start(self):
        try:
            cert, key = ensure_cert(self.settings.home)
        except Exception as e:
            self.error = str(e)
            return
        cfg = uvicorn.Config(self.app, host="0.0.0.0", port=int(self.settings["remote"]["port"]),
                             ssl_certfile=cert, ssl_keyfile=key, lifespan="off", log_level="warning",
                             timeout_graceful_shutdown=2)
        self.server = _EmbeddedServer(cfg)
        self.error = ""
        self.task = asyncio.create_task(self.server.serve())
        await asyncio.sleep(0.3)
        if self.task.done():
            self.error = "Não consegui abrir a porta de acesso remoto (já está em uso?)."

    async def stop(self):
        if self.server:
            self.server.should_exit = True
            self.server.force_exit = True
        if self.task:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.task, 5)
        self.server = self.task = None
