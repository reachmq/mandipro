"""
Iteration 13: None-safety for /api/head-statement/{MANDI_EXPENSE,ZAKAT,CASH,BANK} (_head_entries + signed_delta).
- MAIN tenant (admin@mandi.com): READ-ONLY reference values must be unchanged.
- DEMO tenant: direct Mongo inserts of TEST_ docs with None numeric fields; cleanup by inserted ids only.
"""
import os
import uuid
import pytest
import requests
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")
load_dotenv("/app/frontend/.env")
BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
MAIN_DB = os.environ["DB_NAME"]
DEMO_DB = MAIN_DB + "_demo"
EPS = 1e-4


def _login(email, pw):
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": pw}, timeout=20)
    assert r.status_code == 200, r.text
    return s


@pytest.fixture(scope="module")
def mongo():
    return MongoClient(os.environ["MONGO_URL"])


@pytest.fixture(scope="module")
def admin():
    return _login("admin@mandi.com", "mandi@2026")


@pytest.fixture(scope="module")
def demo():
    return _login("demo@mandipro.in", "demo@2026")


# ---------- MAIN tenant read-only regression ----------
MAIN_REF = {
    "MANDI_EXPENSE": dict(closing=109905, n=40, dr=109905, cr=0),
    "ZAKAT": dict(closing=30111, n=2, dr=23000, cr=0),
    "CASH": dict(closing=554980, n=440, dr=12307220, cr=11977478),
    "BANK": dict(closing=306490, n=292, dr=6219483, cr=6449240),
}
BS_PATH = {
    "MANDI_EXPENSE": ("assets", "mandi_expenses", "total"), "ZAKAT": ("liabilities", "zakat"),
    "CASH": ("assets", "cash_balance"), "BANK": ("assets", "bank_balance"),
    "BF_DISCOUNT": ("assets", "bf_discount", "total"), "MHN_PERSONAL": ("assets", "mhn_personal", "total"),
    "KK": ("liabilities", "kk", "total"), "JB": ("liabilities", "jb", "total"),
    "COMMISSION": ("liabilities", "commission", "total"), "CAPITAL": ("liabilities", "capital"),
    "AMANAT": ("liabilities", "amanat"),
}


def _dig(d, p):
    for k in p:
        d = d[k]
    return d


class TestMainReadOnly:
    @pytest.mark.parametrize("head", list(MAIN_REF))
    def test_in_scope_exact_reference(self, admin, head):
        r = admin.get(f"{BASE_URL}/api/head-statement/{head}", timeout=60)
        assert r.status_code == 200, r.text[:300]
        j, ref = r.json(), MAIN_REF[head]
        got = dict(closing=j["closing_balance"], n=len(j["entries"]), dr=j["total_debit"], cr=j["total_credit"])
        for k in ref:
            assert abs(got[k] - ref[k]) < EPS, f"{head} {k}: got={got[k]} exp={ref[k]}"

    def test_bs_tallies(self, admin):
        bs = admin.get(f"{BASE_URL}/api/balance-sheet", timeout=60).json()
        assert abs(bs["difference"]) < 0.01

    @pytest.mark.parametrize("head", list(BS_PATH))
    def test_all_heads_match_bs(self, admin, head):
        hs = admin.get(f"{BASE_URL}/api/head-statement/{head}", timeout=60)
        assert hs.status_code == 200, hs.text[:300]
        bs = admin.get(f"{BASE_URL}/api/balance-sheet", timeout=60).json()
        assert abs(hs.json()["closing_balance"] - _dig(bs, BS_PATH[head])) < 0.01


# ---------- DEMO tenant None injection ----------
IN_SCOPE = ["MANDI_EXPENSE", "ZAKAT", "CASH", "BANK"]


@pytest.fixture(scope="class")
def injected(mongo, demo):
    db = mongo[DEMO_DB]
    # baseline (before injection)
    base = {}
    for h in IN_SCOPE:
        r = demo.get(f"{BASE_URL}/api/head-statement/{h}", timeout=30)
        assert r.status_code == 200, f"baseline {h}: {r.text[:200]}"
        base[h] = r.json()
    tag = uuid.uuid4().hex[:6]
    ids = {"cash_book": [], "adjustments": []}

    def ins(col, doc):
        doc["id"] = f"TEST_{tag}_{uuid.uuid4().hex[:8]}"
        db[col].insert_one(doc)
        ids[col].append(doc["id"])

    old, new = "2025-06-01", "2026-02-15"
    for d in (old, new):
        # mandi expense subtypes with None amount (CASH & BANK modes)
        for st, mode in [("MANDI", "CASH"), ("TRAVEL", "BANK"), ("FOOD", "UPI"), ("SALARY", "CASH"),
                         ("MISC", "TRANSFER"), ("OTHER", "CASH")]:
            ins("cash_book", {"date": d, "type": "EXPENSE", "sub_type": st, "amount": None, "mode": mode,
                              "particulars": "TEST_null"})
        # zakat
        ins("cash_book", {"date": d, "type": "ZAKAT", "sub_type": "PROVISION", "amount": None, "mode": "CASH",
                          "particulars": "TEST_null"})
        ins("cash_book", {"date": d, "type": "ZAKAT", "sub_type": "PAID", "amount": None, "mode": "BANK",
                          "particulars": "TEST_null"})
        # receipts: amount ok / bf_disc None; amount None / bf_disc ok; both None
        ins("cash_book", {"date": d, "type": "DUKANDAR", "sub_type": "RECEIPT", "amount": 1000.0, "bf_disc": None,
                          "mode": "CASH", "particulars": "TEST_ok"})
        ins("cash_book", {"date": d, "type": "DUKANDAR", "sub_type": "RECEIPT", "amount": 500.0, "bf_disc": None,
                          "mode": "UPI", "particulars": "TEST_ok"})
        ins("cash_book", {"date": d, "type": "DUKANDAR", "sub_type": "RECEIPT", "amount": None, "bf_disc": None,
                          "mode": "BANK", "particulars": "TEST_null"})
        ins("cash_book", {"date": d, "type": "DUKANDAR", "sub_type": "RECEIPT", "amount": None, "bf_disc": None,
                          "mode": "CASH", "particulars": "TEST_null"})
        # adjustments with None touching the 4 heads on both sides
        for dt, ct in [("MANDI_EXPENSE", "CASH"), ("BANK", "MANDI_EXPENSE"), ("ZAKAT", "BANK"),
                       ("CASH", "ZAKAT"), ("DUKANDAR", "MANDI_EXPENSE")]:
            ins("adjustments", {"date": d, "debit_type": dt, "credit_type": ct, "amount": None,
                                "narration": "TEST_null"})
    yield {"db": db, "base": base, "ids": ids, "old": old, "new": new}
    for col, lst in ids.items():
        db[col].delete_many({"id": {"$in": lst}})
        assert db[col].count_documents({"id": {"$in": lst}}) == 0


class TestDemoNoneHeads:
    @pytest.mark.parametrize("head", IN_SCOPE)
    def test_full_200_and_none_is_zero(self, demo, injected, head):
        r = demo.get(f"{BASE_URL}/api/head-statement/{head}", timeout=30)
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        j, b = r.json(), injected["base"][head]
        for e in j["entries"]:
            assert e["debit"] is not None and e["credit"] is not None and e["running_balance"] is not None
        # Expected deltas: only CASH/BANK receipts with valid amount contribute
        exp_delta = {"MANDI_EXPENSE": 0, "ZAKAT": 0, "CASH": 2 * 1000.0, "BANK": 2 * 500.0}[head]
        assert abs(j["closing_balance"] - b["closing_balance"] - exp_delta) < EPS, (j["closing_balance"], b["closing_balance"])
        assert abs(j["total_debit"] - b["total_debit"] - exp_delta) < EPS
        assert abs(j["total_credit"] - b["total_credit"]) < EPS
        for s in j.get("subtype_summary", []):
            assert s["debit"] is not None and s["credit"] is not None

    @pytest.mark.parametrize("head", IN_SCOPE)
    def test_entry_counts(self, demo, injected, head):
        j = demo.get(f"{BASE_URL}/api/head-statement/{head}", timeout=30).json()
        n_new = len(j["entries"]) - len(injected["base"][head]["entries"])
        # per date: MANDI_EXP 6 cash + 3 adj; ZAKAT 2 cash + 2 adj;
        # CASH: MANDI,SALARY,OTHER,PROVISION + 2 receipts =6 cash + 2 adj; BANK: TRAVEL,FOOD,MISC,PAID + 2 receipts =6 + 2 adj
        exp = {"MANDI_EXPENSE": 9, "ZAKAT": 4, "CASH": 8, "BANK": 8}[head] * 2
        assert n_new == exp, f"{head} new entries {n_new} != {exp}"

    @pytest.mark.parametrize("head", IN_SCOPE)
    def test_range_filter_rollforward(self, demo, injected, head):
        r = demo.get(f"{BASE_URL}/api/head-statement/{head}",
                     params={"from_date": "2026-01-01", "to_date": "2026-12-31"}, timeout=30)
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        j = r.json()
        full = demo.get(f"{BASE_URL}/api/head-statement/{head}", timeout=30).json()
        assert j["opening_balance"] is not None
        # opening + in-range delta must equal full-range closing when to_date covers all data
        assert abs(j["closing_balance"] - full["closing_balance"]) < EPS or \
            max((e["date"] for e in full["entries"]), default="") > "2026-12-31"
        for e in j["entries"]:
            assert "2026-01-01" <= e["date"] <= "2026-12-31"

    @pytest.mark.parametrize("head", IN_SCOPE)
    def test_from_only_and_to_only(self, demo, injected, head):
        for params in ({"from_date": "2026-02-15"}, {"to_date": "2025-06-01"}, {"from_date": "2027-01-01"}):
            r = demo.get(f"{BASE_URL}/api/head-statement/{head}", params=params, timeout=30)
            assert r.status_code == 200, f"{params} {r.status_code} {r.text[:200]}"

    def test_balance_sheet_still_200(self, demo, injected):
        r = demo.get(f"{BASE_URL}/api/balance-sheet", timeout=30)
        assert r.status_code == 200, r.text[:300]
        bs = r.json()
        for h in IN_SCOPE:
            hs = demo.get(f"{BASE_URL}/api/head-statement/{h}", timeout=30).json()
            assert abs(hs["closing_balance"] - _dig(bs, BS_PATH[h])) < 0.01, h
