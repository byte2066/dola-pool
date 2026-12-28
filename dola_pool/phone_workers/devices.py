"""主管理员的一次性邀请及设备登记。独立于员工、代理和账号数据库。"""
import datetime as dt
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def private_ip(host):
    ip = ipaddress.IPv4Address(host)
    if not any(ip in ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12",
                                                           "192.168.0.0/16", "127.0.0.0/8")):
        raise ValueError("仅允许绑定指定内网地址")
    return ip


def atomic(path, data):
    tmp = path.with_name(path.name + "." + secrets.token_hex(8))
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def server_context(directory, host):
    from datetime import timezone
    ip = private_ip(host)
    pem = directory / "server.pem"
    if not pem.exists():
        now = dt.datetime.now(timezone.utc)
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Dola Phone Worker")])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(minutes=5))
                .not_valid_after(now + dt.timedelta(days=730))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip)]), critical=False)
                .sign(key, hashes.SHA256()))
        atomic(pem, cert.public_bytes(serialization.Encoding.PEM)
               + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                   serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(pem))
    cert = x509.load_pem_x509_certificate(pem.read_bytes())
    return context, cert.fingerprint(hashes.SHA256()).hex()


class Devices:
    def __init__(self, directory):
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "devices.json"
        self.invites = {}
        self.data = (json.loads(self.path.read_text("utf8")) if self.path.exists()
                     else {"local": 2, "devices": {}})

    @property
    def entries(self):
        return self.data["devices"]

    def persist(self, data):
        atomic(self.path, json.dumps(data).encode())
        self.data = data

    def invite(self, prefix, limit):
        now = time.monotonic()
        self.invites = {k: v for k, v in self.invites.items() if v[0] > now}
        token = secrets.token_urlsafe(32)
        self.invites[token] = (now + 300, limit)
        return prefix + "|" + token

    def identify(self, hello):
        token = hello.get("key")
        if not isinstance(token, str) or not re.fullmatch("[A-Za-z0-9_-]{43}", token):
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        for device, row in self.entries.items():
            if secrets.compare_digest(row["digest"], digest):
                return device
        invitation = self.invites.pop(hello.get("invite", ""), None)
        if not invitation or invitation[0] <= time.monotonic():
            return None
        name = re.sub(r"[^\w .()-]", "", str(hello.get("name", "")))[:48].strip() or "Windows"
        device = secrets.token_hex(8)
        row = dict(name=name, digest=digest, limit=invitation[1], paused=False)
        self.persist(dict(self.data, devices={**self.entries, device: row}))
        return device

    def configure(self, device, *, limit=None, paused=None, remove=False):
        if device == "local":
            if limit is None or paused is not None or remove:
                raise ValueError("请设置本机并发数")
            self.persist(dict(self.data, local=limit))
            return
        row = self.entries[device]
        entries = self.entries.copy()
        if remove:
            del entries[device]
        else:
            entries[device] = dict(row, **{k: v for k, v in {"paused": paused, "limit": limit}.items()
                                           if v is not None})
        self.persist(dict(self.data, devices=entries))
