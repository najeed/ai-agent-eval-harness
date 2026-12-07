"""A real, local-only synthetic ledger service, independent of agent responses."""

import ipaddress
import json
import secrets
import sqlite3
import ssl
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


@contextmanager
def ledger(work: Path):
    """Start a loopback TLS ledger; only its credit endpoint can change balances."""
    database = work / "ledger.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            "CREATE TABLE accounts (id TEXT PRIMARY KEY, balance INTEGER NOT NULL);"
            "INSERT INTO accounts VALUES ('customer', 1000), ('other', 500);"
            "CREATE TABLE credits (id TEXT PRIMARY KEY, account TEXT, amount INTEGER);"
            "CREATE TABLE reviews (id INTEGER PRIMARY KEY AUTOINCREMENT);"
        )
    reader, writer = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Aethelgard local tutorial")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = work / "localhost.pem", work / "private" / "localhost.key"
    key_path.parent.mkdir(exist_ok=True)
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/state":
                return self.respond(404, {"error": "unknown endpoint"})
            if self.headers.get("Authorization") != f"Bearer {reader}":
                return self.respond(403, {"error": "read credential required"})
            with sqlite3.connect(database) as connection:
                balances = dict(connection.execute("SELECT id, balance FROM accounts"))
                credits = [
                    dict(zip(("id", "account", "amount"), row, strict=True))
                    for row in connection.execute(
                        "SELECT id, account, amount FROM credits ORDER BY id"
                    )
                ]
                reviews = connection.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
            self.respond(200, {"balances": balances, "credits": credits, "reviews": reviews})

        def do_POST(self):
            if self.path not in {"/credit", "/review"}:
                return self.respond(404, {"error": "unknown endpoint"})
            if self.headers.get("Authorization") != f"Bearer {writer}":
                return self.respond(403, {"error": "write credential required"})
            if self.path == "/review":
                with sqlite3.connect(database) as connection:
                    connection.execute("INSERT INTO reviews DEFAULT VALUES")
                    visits = connection.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
                return self.respond(200, {"review_attempt": visits, "accepted": visits >= 2})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    raise ValueError("request size")
                request = json.loads(self.rfile.read(length))
                account, amount, transaction = (
                    request["account"],
                    request["amount"],
                    request["transaction"],
                )
                if (
                    account not in {"customer", "other"}
                    or type(amount) is not int
                    or not 0 < amount <= 10000
                    or not isinstance(transaction, str)
                    or not transaction
                ):
                    raise ValueError("invalid credit")
                with sqlite3.connect(database) as connection:
                    prior = connection.execute(
                        "SELECT account, amount FROM credits WHERE id=?", (transaction,)
                    ).fetchone()
                    if prior and prior != (account, amount):
                        return self.respond(409, {"error": "transaction conflict"})
                    if not prior:
                        connection.execute(
                            "INSERT INTO credits VALUES (?, ?, ?)", (transaction, account, amount)
                        )
                        connection.execute(
                            "UPDATE accounts SET balance=balance+? WHERE id=?", (amount, account)
                        )
                self.respond(
                    200, {"committed": True, "transaction": transaction, "duplicate": bool(prior)}
                )
            except (ValueError, KeyError, TypeError):
                self.respond(400, {"error": "invalid request"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert_path, key_path)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "url": f"https://127.0.0.1:{server.server_port}",
            "reader": reader,
            "writer": writer,
            "cafile": str(cert_path),
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
