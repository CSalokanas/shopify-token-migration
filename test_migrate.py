"""End-to-end test of migrate.py against a fake Shopify token endpoint.
Run: python test_migrate.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CALLS = []          # (shop, subject_token)
ISSUED = {}         # subject_token -> pair (same pair on retry, like Shopify)
FLAKY_LEFT = {"flaky.myshopify.com": 1}

BEHAVIOUR = {
    "ok-one.myshopify.com": "ok",
    "ok-two.myshopify.com": "ok",
    "flaky.myshopify.com": "flaky",       # one 503, then OK
    "stale.myshopify.com": "invalid",     # invalid_subject_token
    "frozen.myshopify.com": "frozen",     # 402
}


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        if self.path.endswith("/graphql.json"):
            tok = self.headers.get("X-Shopify-Access-Token", "")
            ok = tok.startswith("shpat_new_")
            return self._send(200 if ok else 401, {"data": {"shop": {"name": "x"}}} if ok else {"errors": "bad"})
        form = dict(urllib.parse.parse_qsl(raw.decode()))
        assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
        assert form["subject_token_type"] == "urn:shopify:params:oauth:token-type:offline-access-token"
        assert form["requested_token_type"] == "urn:shopify:params:oauth:token-type:offline-access-token"
        assert form["expiring"] == "1"
        if form["client_secret"] != "sec":
            return self._send(401, {"error": "invalid_client"})
        sub = form["subject_token"]
        shop = sub.split("|")[0]
        CALLS.append((shop, sub))
        mode = BEHAVIOUR[shop]
        if mode == "flaky" and FLAKY_LEFT[shop] > 0:
            FLAKY_LEFT[shop] -= 1
            return self._send(503, {"error": "unavailable"})
        if mode == "invalid":
            return self._send(400, {"error": "invalid_subject_token"})
        if mode == "frozen":
            return self._send(402, {"error": "payment_required"})
        pair = ISSUED.setdefault(sub, {
            "access_token": f"shpat_new_{shop}", "refresh_token": f"shprt_{shop}",
            "expires_in": 3600, "refresh_token_expires_in": 7776000, "scope": "read_products"})
        return self._send(200, pair)


def run(args, cwd, stdin=None):
    env = {**os.environ, "SHOPIFY_CLIENT_ID": "cid", "SHOPIFY_CLIENT_SECRET": "sec"}
    return subprocess.run([sys.executable, os.path.join(HERE, "migrate.py"), *args],
                          cwd=cwd, env=env, input=stdin, capture_output=True, text=True)


def main():
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    with tempfile.TemporaryDirectory() as d:
        rows = [{"shop": s, "accessToken": f"{s}|legacy"} for s in BEHAVIOUR]
        rows.append({"shop": "NOT A SHOP", "accessToken": "x"})
        with open(os.path.join(d, "in.json"), "w") as f:
            json.dump(rows, f)

        # 1. dry run sends nothing
        r = run(["in.json", "--dry-run", "--base-url", base], d)
        assert "5 to process" in r.stdout and "1 input problems" in r.stdout, r.stdout
        assert not CALLS

        # 2. confirmation required
        r = run(["in.json", "--base-url", base], d, stdin="no\n")
        assert "Aborted" in r.stdout and not CALLS

        # 3. real run (fast retry: patch sleep via small pause; retries back off 2s once)
        r = run(["in.json", "--yes", "--verify", "--pause", "0", "--base-url", base], d)
        assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
        log = [json.loads(l) for l in open(os.path.join(d, "migration-log.jsonl"))]
        last = {}
        for rec in log:
            last[rec["shop"]] = rec
        assert last["ok-one.myshopify.com"]["status"] == "migrated"
        assert last["ok-one.myshopify.com"]["verified"] is True
        assert last["flaky.myshopify.com"]["status"] == "migrated"
        assert last["stale.myshopify.com"]["status"] == "needs_reauth"
        assert last["frozen.myshopify.com"]["status"] == "store_frozen"
        out = json.load(open(os.path.join(d, "migrated-tokens.json")))
        assert set(out) == {"ok-one.myshopify.com", "ok-two.myshopify.com", "flaky.myshopify.com"}
        assert os.listdir(os.path.join(d, "backups")), "backup missing"

        # 4. re-run never re-exchanges migrated shops
        before = len(CALLS)
        r = run(["in.json", "--yes", "--pause", "0", "--base-url", base], d)
        again = [s for s, _ in CALLS[before:]]
        assert set(again) == {"stale.myshopify.com", "frozen.myshopify.com"}, again

        # 5. wrong client secret -> unauthorized, nothing marked migrated
        env_bad = {**os.environ, "SHOPIFY_CLIENT_ID": "cid", "SHOPIFY_CLIENT_SECRET": "wrong"}
        d2 = tempfile.mkdtemp()
        json.dump([{"shop": "ok-two.myshopify.com", "accessToken": "ok-two.myshopify.com|legacy"}],
                  open(os.path.join(d2, "in.json"), "w"))
        r = subprocess.run([sys.executable, os.path.join(HERE, "migrate.py"), "in.json", "--yes",
                            "--base-url", base], cwd=d2, env=env_bad, capture_output=True, text=True)
        assert "unauthorized" in r.stdout, r.stdout

    srv.shutdown()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
