"""CORS tests: production domains https://mandipro.in & https://www.mandipro.in must always be allowed.
Also regression: wildcard env behaviour, head-statement vs balance-sheet, auth enforcement.
"""
import os
import subprocess
import sys
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
ADMIN = {"email": "admin@mandi.com", "password": "mandi@2026"}
PROD_ORIGINS = ["https://mandipro.in", "https://www.mandipro.in"]


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json=ADMIN, timeout=15)
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _preflight(path, origin, method="POST"):
    return requests.options(f"{BASE_URL}{path}", headers={
        "Origin": origin,
        "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": "content-type,authorization",
    }, timeout=15)


# ---------- Preflight from prod origins ----------
@pytest.mark.parametrize("origin", PROD_ORIGINS)
@pytest.mark.parametrize("path,method", [("/api/auth/login", "POST"), ("/api/balance-sheet", "GET")])
def test_preflight_prod_origin(origin, path, method):
    r = _preflight(path, origin, method)
    assert r.status_code == 200, r.text
    assert r.headers.get("access-control-allow-origin") == origin
    assert r.headers.get("access-control-allow-credentials") == "true"
    assert method in r.headers.get("access-control-allow-methods", "")


# ---------- Actual requests from prod origins ----------
@pytest.mark.parametrize("origin", PROD_ORIGINS)
def test_login_post_with_prod_origin(origin):
    r = requests.post(f"{BASE_URL}/api/auth/login", json=ADMIN, headers={"Origin": origin}, timeout=15)
    assert r.status_code == 200
    assert r.json()["email"] == "admin@mandi.com"
    assert r.headers.get("access-control-allow-origin") == origin
    assert r.headers.get("access-control-allow-credentials") == "true"


@pytest.mark.parametrize("origin", PROD_ORIGINS)
def test_balance_sheet_get_with_prod_origin(token, origin):
    r = requests.get(f"{BASE_URL}/api/balance-sheet",
                     headers={"Origin": origin, "Authorization": f"Bearer {token}"}, timeout=20)
    assert r.status_code == 200
    assert "assets" in r.json() and "liabilities" in r.json()
    assert r.headers.get("access-control-allow-origin") == origin


# ---------- Wildcard regression ----------
@pytest.mark.parametrize("origin", ["https://random-example.com", "http://localhost:3000"])
def test_wildcard_any_origin_preflight(origin):
    r = _preflight("/api/auth/login", origin)
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == origin


# ---------- Explicit (non-*) env path: prod domains appended, others rejected ----------
def test_explicit_env_path_in_process():
    code = r'''
import os, sys
os.environ["CORS_ORIGINS"] = "https://foo.example.com"
sys.path.insert(0, "/app/backend")
from dotenv import load_dotenv
load_dotenv("/app/backend/.env", override=False)
import server
from starlette.testclient import TestClient
c = TestClient(server.app)
print("ORIGINS", server.cors_origins)
for o in ["https://mandipro.in", "https://www.mandipro.in", "https://foo.example.com", "https://evil.com"]:
    r = c.options("/api/auth/login", headers={"Origin": o, "Access-Control-Request-Method": "POST"})
    print("RES", o, r.status_code, r.headers.get("access-control-allow-origin"))
'''
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=90)
    print(out.stdout, out.stderr[-2000:])
    assert "ORIGINS ['https://foo.example.com', 'https://mandipro.in', 'https://www.mandipro.in']" in out.stdout
    assert "RES https://mandipro.in 200 https://mandipro.in" in out.stdout
    assert "RES https://www.mandipro.in 200 https://www.mandipro.in" in out.stdout
    assert "RES https://foo.example.com 200 https://foo.example.com" in out.stdout
    assert "RES https://evil.com 400 None" in out.stdout


# ---------- Head statement regression ----------
def test_head_statements_match_bs(token):
    h = {"Authorization": f"Bearer {token}"}
    bs = requests.get(f"{BASE_URL}/api/balance-sheet", headers=h, timeout=20).json()
    me = requests.get(f"{BASE_URL}/api/head-statement/MANDI_EXPENSE", headers=h, timeout=20)
    am = requests.get(f"{BASE_URL}/api/head-statement/AMANAT", headers=h, timeout=20)
    assert me.status_code == 200 and am.status_code == 200
    assert abs(me.json()["closing_balance"] - bs["assets"]["mandi_expenses"]["total"]) < 0.5
    assert abs(am.json()["closing_balance"] - bs["liabilities"]["amanat"]) < 0.5


# ---------- Auth enforcement regression ----------
def test_bepaaris_requires_auth(token):
    assert requests.get(f"{BASE_URL}/api/bepaaris", timeout=15).status_code == 401
    r = requests.get(f"{BASE_URL}/api/bepaaris", headers={"Authorization": f"Bearer {token}"}, timeout=15)
    assert r.status_code == 200
    assert isinstance(r.json(), list)
