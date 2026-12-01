"""Dedicated, local Sign in with ChatGPT public-client registration.

No Codex credentials, API keys, or private endpoints are used.
"""
from __future__ import annotations

import argparse
import json
import secrets
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request

from kitt.llm.auth import CredentialStore, _CredentialFileLock
from kitt.llm.domain import ProviderAuthError
from kitt.llm.http_security import secure_urlopen
from kitt.llm.oauth import PKCE, open_browser_url

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"


def _store():
    root = CredentialStore().auth_file.parent
    return CredentialStore(str(root / "chatgpt-plan.json"))


def _json(url, fields=None):
    body = urlencode(fields).encode() if fields is not None else None
    req = Request(url, data=body, headers={"Accept": "application/json",
                  "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with secure_urlopen(req, timeout=15, max_body_bytes=1024 * 1024) as response:
            value = json.loads(response.read())
    except Exception:
        raise ProviderAuthError("ChatGPT authorization endpoint request failed") from None
    if not isinstance(value, dict):
        raise ProviderAuthError("Invalid authorization response")
    return value


def _verify(id_token, client_id, nonce):
    try:
        import jwt
    except ImportError:
        raise ProviderAuthError("Install the KITT chatgpt-plan optional dependency") from None
    try:
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise ValueError("invalid header")
        keys = _json(ISSUER + "/.well-known/jwks.json").get("keys", [])
        matching = [key for key in keys if key.get("kid") == header["kid"] and key.get("kty") == "RSA"]
        if len(matching) != 1:
            raise ValueError("unknown signing key")
        key = jwt.PyJWK.from_dict(matching[0], algorithm="RS256")
        claims = jwt.decode(id_token, key.key, algorithms=["RS256"], issuer=ISSUER,
                            audience=client_id, options={"require": ["iss", "aud", "exp", "iat", "sub", "nonce"]},
                            leeway=5)
        if not secrets.compare_digest(claims["nonce"].encode(), nonce.encode()) or not claims["sub"]:
            raise ValueError("invalid identity")
        if isinstance(claims["aud"], list) and len(claims["aud"]) > 1 and claims.get("azp") != client_id:
            raise ValueError("invalid authorized party")
        return claims
    except Exception:
        raise ProviderAuthError("ChatGPT identity verification failed") from None


def _token_record(body, previous=None):
    previous = previous or {}
    scopes = body.get("scope")
    if scopes is None:
        scopes = previous.get("scope", "")
    access = body.get("access_token")
    refresh = body.get("refresh_token", previous.get("refresh_token"))
    expiry = body.get("expires_in")
    if (not isinstance(scopes, str) or PLAN_SCOPE not in scopes.split()
            or not isinstance(access, str) or not access
            or not isinstance(refresh, str) or not refresh
            or type(expiry) not in (int, float) or not 0 < expiry <= 31536000
            or str(body.get("token_type", "")).lower() != "bearer"):
        raise ProviderAuthError("ChatGPT plan permission or valid token response missing")
    return {**previous, "access_token": access, "refresh_token": refresh,
            "scope": scopes, "expires_at": time.time() + expiry}


class _Callback(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(3)

    def log_message(self, *_args):
        pass

    def do_GET(self):
        parts = urlsplit(self.path)
        values = parse_qs(parts.query)
        valid = (parts.path == "/auth/callback" and len(values.get("state", [])) == 1
                 and secrets.compare_digest(values["state"][0].encode(), self.server.state.encode())
                 and all(len(v) == 1 for v in values.values()))
        if valid:
            self.server.result = {k: v[0] for k, v in values.items()}
        self.send_response(200 if valid else 400)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b"Return to KITT to finish sign-in." if valid else b"Invalid sign-in callback.")


def sign_in():
    try:
        import jwt  # noqa: F401
    except ImportError:
        raise ProviderAuthError("Install KITT with the chatgpt-plan extra before signing in") from None
    store = _store()
    with store._thread_lock, _CredentialFileLock(store.lock_file):
        data = store._load_unlocked()
        if not data.get("host"):
            data["host"] = {"id": "urn:uuid:" + str(uuid.uuid4())}
            store._write_atomic_unlocked(data)
        old = data.get("account", {})
        client = old.get("client_id", "dynamic_agent_client")
        host = data["host"]["id"]
    state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))
    with HTTPServer(("127.0.0.1", 0), _Callback) as server:
        server.timeout = 1
        server.state, server.result = state, None
        redirect = f"http://127.0.0.1:{server.server_port}/auth/callback"
        params = {"client_id": client, "ext_agent_host_id": host,
                  "response_type": "code", "redirect_uri": redirect, "scope": SCOPE,
                  "resource": RESOURCE, "state": state, "nonce": nonce,
                  "code_challenge_method": "S256", "code_challenge": PKCE.generate_challenge(verifier)}
        if client == "dynamic_agent_client":
            params["agent_name_hint"] = "KITT"
        elif old.get("id_token"):
            params["id_token_hint"] = old["id_token"]
        if not open_browser_url(ISSUER + "/api/accounts/authorize?" + urlencode(params)):
            raise ProviderAuthError("Could not open system browser")
        deadline = time.monotonic() + 180
        while server.result is None and time.monotonic() < deadline:
            server.handle_request()
        result = server.result or {}
    issued = result.get("client_id", client)
    if (result.get("error") or not result.get("code") or not issued.startswith("oaiapp_")
            or (client != "dynamic_agent_client" and client != issued)):
        raise ProviderAuthError("ChatGPT sign-in was denied, expired or incomplete")
    body = _json(ISSUER + "/api/accounts/oauth/token", {
        "grant_type": "authorization_code", "client_id": issued, "code": result["code"],
        "code_verifier": verifier, "redirect_uri": redirect, "resource": RESOURCE})
    claims = _verify(body.get("id_token", ""), issued, nonce)
    if old and old.get("subject") != claims["sub"]:
        raise ProviderAuthError("Selected ChatGPT registration identity changed")
    record = _token_record(body)
    record.update(client_id=issued, subject=claims["sub"], id_token=body["id_token"])
    with store._thread_lock, _CredentialFileLock(store.lock_file):
        data = store._load_unlocked()
        if data.get("account", {}) != old:
            raise ProviderAuthError("ChatGPT registration changed concurrently; retry sign-in")
        data["account"] = record
        store._write_atomic_unlocked(data)


def access_token():
    store = _store()
    with store._thread_lock, _CredentialFileLock(store.lock_file):
        data = store._load_unlocked()
        account = data.get("account", {})
        if (PLAN_SCOPE not in account.get("scope", "").split() or not account.get("client_id")
                or not account.get("subject") or not account.get("access_token")):
            raise ProviderAuthError("Run python -m kitt.llm.chatgpt_plan_auth login first")
        if time.time() >= account.get("expires_at", 0) - 60:
            body = _json(ISSUER + "/api/accounts/oauth/token", {
                "grant_type": "refresh_token", "client_id": account["client_id"],
                "refresh_token": account["refresh_token"], "resource": RESOURCE})
            account = _token_record(body, account)
            data["account"] = account
            store._write_atomic_unlocked(data)
        return account["access_token"]


def main():
    parser = argparse.ArgumentParser(description="Manage the local KITT ChatGPT plan connection")
    parser.add_argument("action", choices=["login", "logout", "status"])
    args = parser.parse_args()
    try:
        if args.action == "login":
            sign_in()
            print("ChatGPT plan connected.")
        elif args.action == "logout":
            _store().remove_credential("account")
            print("Local connection removed. Manage authorization at https://chatgpt.com/#settings")
        else:
            access_token()
            print("ChatGPT plan authorization present. Actual model entitlement requires a request.")
    except ProviderAuthError as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
