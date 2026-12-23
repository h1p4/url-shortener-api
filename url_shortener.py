#!/usr/bin/env python3
"""Acortador de URLs: API HTTP mínima y CLI sobre SQLite, sin dependencias."""

import argparse
import hmac
import json
import os
import re
import secrets
import sqlite3
import string
import sys
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlsplit, urlunsplit

ALPHABET = string.ascii_letters + string.digits
CODE_LENGTH = 6
MAX_URL_LENGTH = 2048
MAX_BODY_BYTES = 16 * 1024
MAX_EXPIRY_DAYS = 3650
MAX_LIST_LIMIT = 500
ALIAS_RE = re.compile(r"[A-Za-z0-9_-]{3,32}")
RESERVED = {"api", "health"}
API_KEY_ENV = "SHORTENER_API_KEY"

SCHEMA = """
CREATE TABLE IF NOT EXISTS links (
    code       TEXT PRIMARY KEY,
    url        TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER,
    clicks     INTEGER NOT NULL DEFAULT 0
)
"""


class ShortenerError(Exception):
    """Error esperado, con el código HTTP que le corresponde."""

    status = 400


class NotFound(ShortenerError):
    status = 404


class Conflict(ShortenerError):
    status = 409


class Expired(ShortenerError):
    status = 410


def normalize_url(url):
    """Valida una URL http(s) y la devuelve en ASCII, apta para Location."""
    if not isinstance(url, str) or not url.strip():
        raise ShortenerError("La URL es obligatoria.")
    url = url.strip()
    if re.search(r"[\x00-\x20\x7f\\]", url):
        raise ShortenerError("La URL contiene caracteres no permitidos.")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # Lanza ValueError si el puerto no es válido.
    except ValueError:
        raise ShortenerError("La URL no es válida.") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ShortenerError("Solo se admiten URLs http:// o https:// completas.")
    if parts.username is not None or parts.password is not None:
        raise ShortenerError("La URL no puede incluir usuario ni contraseña.")
    if not parts.netloc.isascii():
        raise ShortenerError("Escribe los dominios internacionales en punycode.")
    safe = "%/:?#[]@!$&'()*+,;=-._~"
    result = urlunsplit(
        (parts.scheme, parts.netloc)
        + tuple(quote(part, safe=safe) for part in parts[2:])
    )
    if len(result) > MAX_URL_LENGTH:
        raise ShortenerError(f"La URL supera los {MAX_URL_LENGTH} caracteres.")
    return result


class LinkStore:
    """Almacén de enlaces. Abre una conexión por operación (apto para hilos)."""

    def __init__(self, path, clock=time.time):
        self.path = str(path)
        self.clock = clock
        with self._connect() as conn:
            conn.execute(SCHEMA)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:  # Commit al salir, rollback si hay excepción.
                yield conn
        finally:
            conn.close()

    def create(self, url, alias=None, expires_in_days=None):
        url = normalize_url(url)
        now = int(self.clock())
        expires_at = None
        if expires_in_days is not None:
            if (
                isinstance(expires_in_days, bool)
                or not isinstance(expires_in_days, (int, float))
                or not 0 < expires_in_days <= MAX_EXPIRY_DAYS
            ):
                raise ShortenerError(
                    f"La caducidad debe ser un número de días entre 0 y {MAX_EXPIRY_DAYS}."
                )
            expires_at = now + max(1, int(expires_in_days * 86400))

        if alias is not None:
            if not isinstance(alias, str) or not ALIAS_RE.fullmatch(alias):
                raise ShortenerError(
                    "El alias debe tener de 3 a 32 letras, números, '-' o '_'."
                )
            if alias.lower() in RESERVED:
                raise ShortenerError(f"El alias '{alias}' está reservado.")
            if not self._insert(alias, url, now, expires_at):
                raise Conflict(f"El alias '{alias}' ya está en uso.")
            return self.get(alias)

        for _ in range(10):
            code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
            if self._insert(code, url, now, expires_at):
                return self.get(code)
        raise Conflict("No se pudo generar un código libre.")

    def _insert(self, code, url, now, expires_at):
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO links (code, url, created_at, expires_at)"
                    " VALUES (?, ?, ?, ?)",
                    (code, url, now, expires_at),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def get(self, code):
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM links WHERE code = ?", (code,)).fetchone()
        if row is None:
            raise NotFound(f"No existe el enlace '{code}'.")
        return dict(row)

    def resolve(self, code):
        """Devuelve la URL de destino y suma un clic."""
        link = self.get(code)
        if link["expires_at"] is not None and link["expires_at"] <= self.clock():
            raise Expired(f"El enlace '{code}' ha caducado.")
        with self._connect() as conn:
            conn.execute("UPDATE links SET clicks = clicks + 1 WHERE code = ?", (code,))
        return link["url"]

    def list(self, limit=100):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM links ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete(self, code):
        with self._connect() as conn:
            deleted = conn.execute("DELETE FROM links WHERE code = ?", (code,)).rowcount
        if not deleted:
            raise NotFound(f"No existe el enlace '{code}'.")


class ShortenerServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, store, api_key=None, base_url=None, quiet=False):
        super().__init__(address, Handler)
        self.store = store
        self.api_key = api_key
        self.quiet = quiet
        host, port = self.server_address[:2]
        self.base_url = (base_url or f"http://{host}:{port}").rstrip("/")


class Handler(BaseHTTPRequestHandler):
    server_version = "UrlShortener"
    timeout = 15

    def log_message(self, format, *args):
        if not self.server.quiet:
            super().log_message(format, *args)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_DELETE(self):
        self._handle("DELETE")

    def _handle(self, method):
        try:
            self._route(method)
        except ShortenerError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except sqlite3.Error as exc:
            self.log_error("Error de base de datos: %s", exc)
            self._send_json(500, {"error": "Error interno de base de datos."})

    def _route(self, method):
        path = self.path.split("?", 1)[0]
        store = self.server.store

        if path == "/api/links" or path.startswith("/api/links/"):
            if not self._authorized():
                self._send_json(401, {"error": "Falta la clave de API o no es válida."})
                return
            code = path[len("/api/links/"):]
            if not code and method == "GET":
                links = [self._public(link) for link in store.list()]
                self._send_json(200, {"links": links})
            elif not code and method == "POST":
                data = self._read_json()
                link = store.create(
                    data.get("url"), data.get("alias"), data.get("expires_in_days")
                )
                self._send_json(201, self._public(link))
            elif code and method == "GET":
                self._send_json(200, self._public(store.get(code)))
            elif code and method == "DELETE":
                store.delete(code)
                self._send(204)
            else:
                self._send_json(405, {"error": "Método no permitido."})
        elif method != "GET":
            self._send_json(405, {"error": "Método no permitido."})
        elif path == "/health":
            self._send_json(200, {"status": "ok"})
        else:
            # 302 y no 301: el navegador no lo cachea y se cuentan los clics.
            self._send(302, headers={"Location": store.resolve(path[1:])})

    def _authorized(self):
        expected = self.server.api_key
        if not expected:
            return True
        received = self.headers.get("X-API-Key", "")
        return hmac.compare_digest(received.encode("utf-8"), expected.encode("utf-8"))

    def _read_json(self):
        # Exigir JSON impide que un formulario de otra web cree enlaces (CSRF).
        if self.headers.get_content_type() != "application/json":
            raise ShortenerError("Usa la cabecera Content-Type: application/json.")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ShortenerError("Falta un Content-Length válido.") from None
        if not 0 < length <= MAX_BODY_BYTES:
            raise ShortenerError(f"El cuerpo debe ocupar de 1 a {MAX_BODY_BYTES} bytes.")
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            raise ShortenerError("El cuerpo no es JSON válido.") from None
        if not isinstance(data, dict):
            raise ShortenerError("El cuerpo debe ser un objeto JSON.")
        return data

    def _public(self, link):
        return dict(link, short_url=f"{self.server.base_url}/{link['code']}")

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, {"Content-Type": "application/json; charset=utf-8"})

    def _send(self, status, body=b"", headers=None):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Cache-Control", "no-store")
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def format_time(timestamp):
    if timestamp is None:
        return "nunca"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp))


def port_number(value):
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("el puerto debe estar entre 0 y 65535")
    return port


def list_limit(value):
    limit = int(value)
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise argparse.ArgumentTypeError(f"debe estar entre 1 y {MAX_LIST_LIMIT}")
    return limit


def build_parser():
    parser = argparse.ArgumentParser(
        description="Acortador de URLs con API HTTP y base de datos SQLite."
    )
    parser.add_argument(
        "--db", default="shortener.db", help="archivo SQLite (por defecto: %(default)s)"
    )
    commands = parser.add_subparsers(dest="command", metavar="comando", required=True)

    serve = commands.add_parser("serve", help="arranca el servidor HTTP")
    serve.add_argument("--host", default="127.0.0.1", help="por defecto: %(default)s")
    serve.add_argument(
        "--port", type=port_number, default=8000, help="por defecto: %(default)s"
    )
    serve.add_argument("--base-url", help="URL pública usada en los enlaces cortos")

    add = commands.add_parser("add", help="acorta una URL")
    add.add_argument("url")
    add.add_argument("--alias", help="código personalizado")
    add.add_argument("--expires", type=float, metavar="DIAS", help="días de validez")

    show = commands.add_parser("list", help="lista los enlaces más recientes")
    show.add_argument(
        "--limit", type=list_limit, default=100, help="por defecto: %(default)s"
    )

    for name, text in (("show", "muestra un enlace"), ("delete", "borra un enlace")):
        command = commands.add_parser(name, help=text)
        command.add_argument("code")
    return parser


def print_link(link):
    print(
        f"{link['code']}  {link['url']}  "
        f"(clics: {link['clicks']}, caduca: {format_time(link['expires_at'])})"
    )


def run_server(args, store):
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key and args.host not in ("127.0.0.1", "localhost", "::1"):
        raise ShortenerError(
            f"Para escuchar fuera de este equipo define la variable {API_KEY_ENV}."
        )
    with ShortenerServer((args.host, args.port), store, api_key, args.base_url) as server:
        print(f"Escuchando en {server.base_url} (Ctrl+C para salir)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nServidor detenido.")


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        store = LinkStore(args.db)
        if args.command == "serve":
            run_server(args, store)
        elif args.command == "add":
            print_link(store.create(args.url, args.alias, args.expires))
        elif args.command == "list":
            links = store.list(args.limit)
            for link in links:
                print_link(link)
            if not links:
                print("No hay enlaces.")
        elif args.command == "show":
            print_link(store.get(args.code))
        elif args.command == "delete":
            store.delete(args.code)
            print(f"Enlace '{args.code}' borrado.")
    except (ShortenerError, sqlite3.Error, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
