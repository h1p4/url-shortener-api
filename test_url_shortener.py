import http.client
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import url_shortener as us


class TempDbCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = os.path.join(folder.name, "test.db")
        self.now = 1_000_000
        self.store = us.LinkStore(self.db, clock=lambda: self.now)


class NormalizeUrlTests(unittest.TestCase):
    def test_valid_urls_are_kept(self):
        for url in ("http://example.com", "https://example.com:8080/a%20b?q=1&r=[2]#x"):
            self.assertEqual(us.normalize_url(url), url)

    def test_non_ascii_path_is_encoded(self):
        self.assertEqual(
            us.normalize_url("https://example.com/año?q=ñ"),
            "https://example.com/a%C3%B1o?q=%C3%B1",
        )

    def test_invalid_urls_are_rejected(self):
        invalid = (
            None, 5, "", "example.com", "ftp://example.com", "javascript:alert(1)",
            "https://", "https://example.com:bad/", "https://example.com:99999/",
            "https://example.com/\r\nX-Evil: 1", "https://user:pw@example.com",
            "https://[::1", "https://ñandu.example/",
            "https://example.com/" + "a" * us.MAX_URL_LENGTH,
        )
        for url in invalid:
            with self.subTest(url=url), self.assertRaises(us.ShortenerError):
                us.normalize_url(url)


class StoreTests(TempDbCase):
    def test_create_resolve_and_count(self):
        link = self.store.create("https://example.com")
        self.assertRegex(link["code"], r"^[A-Za-z0-9]{6}$")
        self.assertEqual(self.store.resolve(link["code"]), "https://example.com")
        self.store.resolve(link["code"])
        self.assertEqual(self.store.get(link["code"])["clicks"], 2)

    def test_data_persists(self):
        self.store.create("https://example.com", alias="docs")
        self.assertEqual(us.LinkStore(self.db).get("docs")["url"], "https://example.com")

    def test_alias_conflict_keeps_original(self):
        self.store.create("https://example.com/1", alias="docs")
        with self.assertRaises(us.Conflict):
            self.store.create("https://example.com/2", alias="docs")
        self.assertEqual(self.store.get("docs")["url"], "https://example.com/1")

    def test_invalid_aliases(self):
        for alias in ("", "ab", "a/b/c", "con espacio", "docs\n", "API", "health", 123):
            with self.subTest(alias=alias), self.assertRaises(us.ShortenerError):
                self.store.create("https://example.com", alias=alias)

    def test_random_code_collision_is_retried(self):
        self.store.create("https://example.com/1", alias="aaaaaa")
        with mock.patch.object(us.secrets, "choice", side_effect="a" * 6 + "b" * 6):
            link = self.store.create("https://example.com/2")
        self.assertEqual(link["code"], "bbbbbb")

    def test_expiration(self):
        self.store.create("https://example.com", alias="tmp", expires_in_days=1)
        self.now += 86399
        self.store.resolve("tmp")
        self.now += 1
        with self.assertRaises(us.Expired):
            self.store.resolve("tmp")
        self.assertEqual(self.store.get("tmp")["clicks"], 1)

    def test_invalid_expiration(self):
        for days in (0, -1, True, "3", float("nan"), float("inf"), 99999):
            with self.subTest(days=days), self.assertRaises(us.ShortenerError):
                self.store.create("https://example.com", expires_in_days=days)

    def test_list_and_delete(self):
        self.store.create("https://example.com/1", alias="one")
        self.store.create("https://example.com/2", alias="two")
        self.assertEqual([x["code"] for x in self.store.list()], ["two", "one"])
        self.assertEqual(len(self.store.list(limit=1)), 1)
        self.store.delete("one")
        with self.assertRaises(us.NotFound):
            self.store.get("one")
        with self.assertRaises(us.NotFound):
            self.store.delete("one")


class ApiTests(TempDbCase):
    """Servidor real en 127.0.0.1 con puerto libre; no sale a la red."""

    def setUp(self):
        super().setUp()
        self.server = us.ShortenerServer(("127.0.0.1", 0), self.store, quiet=True)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, data=None, raw=None, headers=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            body = raw if data is None else json.dumps(data)
            all_headers = {"Content-Type": "application/json", **(headers or {})}
            conn.request(method, path, body, all_headers)
            response = conn.getresponse()
            content = response.read()
            return response, json.loads(content) if content else None
        finally:
            conn.close()

    def test_full_flow(self):
        response, link = self.request(
            "POST", "/api/links", {"url": "https://example.com/x", "alias": "docs"}
        )
        self.assertEqual(response.status, 201)
        self.assertEqual(link["short_url"], self.server.base_url + "/docs")

        response, _ = self.request("GET", "/docs?utm=1")
        self.assertEqual(response.status, 302)
        self.assertEqual(response.getheader("Location"), "https://example.com/x")

        self.assertEqual(self.request("GET", "/api/links/docs")[1]["clicks"], 1)
        self.assertEqual(len(self.request("GET", "/api/links")[1]["links"]), 1)
        self.assertEqual(self.request("DELETE", "/api/links/docs")[0].status, 204)
        self.assertEqual(self.request("GET", "/docs")[0].status, 404)

    def test_errors(self):
        post = ("POST", "/api/links")
        good = {"url": "https://example.com", "alias": "dup"}
        self.request(*post, good)
        self.assertEqual(self.request(*post, good)[0].status, 409)
        self.assertEqual(self.request(*post, {"url": "nope"})[0].status, 400)
        self.assertEqual(self.request(*post, [1])[0].status, 400)
        self.assertEqual(self.request(*post, raw="{bad")[0].status, 400)
        self.assertEqual(self.request(*post)[0].status, 400)
        form = {"Content-Type": "text/plain"}
        self.assertEqual(self.request(*post, good, headers=form)[0].status, 400)
        self.assertEqual(self.request("POST", "/dup", good)[0].status, 405)
        self.assertEqual(self.request("DELETE", "/api/links")[0].status, 405)
        self.assertEqual(self.request("GET", "/")[0].status, 404)

    def test_expired_link_returns_410(self):
        self.store.create("https://example.com", alias="tmp", expires_in_days=1)
        self.now += 86400
        self.assertEqual(self.request("GET", "/tmp")[0].status, 410)

    def test_api_key_protects_api_but_not_redirects(self):
        self.server.api_key = "clave-de-prueba"
        self.store.create("https://example.com", alias="docs")
        self.assertEqual(self.request("GET", "/api/links")[0].status, 401)
        wrong = {"X-API-Key": "otra"}
        self.assertEqual(self.request("GET", "/api/links", headers=wrong)[0].status, 401)
        right = {"X-API-Key": "clave-de-prueba"}
        self.assertEqual(self.request("GET", "/api/links", headers=right)[0].status, 200)
        self.assertEqual(self.request("GET", "/docs")[0].status, 302)
        self.assertEqual(self.request("GET", "/health")[0].status, 200)


class CliTests(TempDbCase):
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = us.main(["--db", self.db, *args])
        return code, out.getvalue(), err.getvalue()

    def test_commands(self):
        self.assertIn("No hay enlaces", self.run_cli("list")[1])
        code, out, _ = self.run_cli("add", "https://example.com", "--alias", "docs")
        self.assertEqual(code, 0)
        self.assertIn("docs", out)
        self.assertIn("https://example.com", self.run_cli("show", "docs")[1])
        self.assertIn("docs", self.run_cli("list")[1])
        self.assertEqual(self.run_cli("delete", "docs")[0], 0)
        code, _, err = self.run_cli("delete", "docs")
        self.assertEqual(code, 1)
        self.assertIn("Error:", err)

    def test_public_host_requires_api_key(self):
        with mock.patch.dict(os.environ):
            os.environ.pop(us.API_KEY_ENV, None)
            code, _, err = self.run_cli("serve", "--host", "0.0.0.0", "--port", "0")
        self.assertEqual(code, 1)
        self.assertIn(us.API_KEY_ENV, err)


if __name__ == "__main__":
    unittest.main()
