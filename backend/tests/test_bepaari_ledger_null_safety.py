"""
Bepaari-ledger None-safety (bug fix for live 500: float + NoneType).
- Admin (MAIN tenant): READ-ONLY regression checks (exact match vs pre-fix algorithm, BS tally, AMANAT).
- Demo tenant: direct Mongo inserts of TEST_ docs with None numeric fields; cleanup by inserted ids.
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
TOL = 0.01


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


# ---------- pre-fix algorithm reimplemented (for exact regression on normal data) ----------
def _old_ledger(db):
    bepaaris = list(db.bepaaris.find({"is_active": True}))
    sales = list(db.daily_sales.find({}))
    cash = list(db.cash_book.find({"type": "BEPAARI"}))
    adjs = list(db.adjustments.find({}))
    settings = db.settings.find_one({"id": "settings"}) or {}
    REC = ["DUKANDAR", "ADVANCE"]
    PAY = ["BEPAARI", "CAPITAL", "LOAN", "AMANAT"]
    EXP = ["MANDI_EXPENSE", "BF_DISCOUNT", "MHN_PERSONAL", "COMMISSION", "KK", "JB", "ZAKAT", "CASH", "BANK"]
    out = {}
    for b in bepaaris:
        bs = [s for s in sales if s["bepaari_id"] == b["id"]]
        bc = [c for c in cash if c.get("party_id") == b["id"]]
        gross = sum(s["gross_amount"] for s in bs)
        qty = sum(s["quantity"] for s in bs)
        md = len(set(s["date"] for s in bs))
        if b.get("flat_rate_per_goat"):
            comm = b["flat_rate_per_goat"] * qty
        else:
            comm = gross * (b.get("commission_percent", settings.get("commission_rate", 4)) / 100)
        kk = settings.get("kk_fixed", 100) * md if md > 0 else 0
        jbr = b.get("jb_rate_override") if b.get("jb_rate_override") is not None else settings.get("jb_rate", 10)
        jb = qty * jbr
        st = lambda t: sum(c["amount"] for c in bc if c.get("sub_type") == t)
        ded = comm + kk + jb + st("MOTOR") + st("BHUSSA") + st("GAWALI") + st("CASH_ADV")
        net = b.get("opening_balance", 0) + gross - ded

        def a(side, party_side, types):
            return sum(x["amount"] for x in adjs if x.get(f"{side}_type") == "BEPAARI"
                       and x.get(f"{side}_party_id") == b["id"] and x.get(f"{party_side}_type") in types)
        bal = (net - st("PAYMENT") - a("credit", "debit", REC) + a("credit", "debit", PAY) + a("credit", "debit", EXP)
               + a("debit", "credit", REC) - a("debit", "credit", PAY) - a("debit", "credit", EXP))
        out[b["id"]] = {"balance": bal, "net_payable": net, "commission": comm, "total_deductions": ded}
    return out


# ---------- MAIN tenant: read-only regression ----------
class TestAdminRegressionReadOnly:
    def test_ledger_200_and_exact_match_old_algo(self, admin, mongo):
        r = admin.get(f"{BASE_URL}/api/bepaari-ledger", timeout=30)
        assert r.status_code == 200, r.text
        rows = r.json()
        old = _old_ledger(mongo[MAIN_DB])
        assert len(rows) == len(old)
        for row in rows:
            o = old[row["id"]]
            for k in ("balance", "net_payable", "commission", "total_deductions"):
                assert abs(row[k] - o[k]) < TOL, f"{row['name']} {k}: new={row[k]} old={o[k]}"

    def test_balance_sheet_tally_and_payables(self, admin):
        rows = admin.get(f"{BASE_URL}/api/bepaari-ledger", timeout=30).json()
        bs = admin.get(f"{BASE_URL}/api/balance-sheet", timeout=30)
        assert bs.status_code == 200
        bs = bs.json()
        pay = sum(x["balance"] for x in rows if x["balance"] > 0)
        adv = sum(-x["balance"] for x in rows if x["balance"] < 0)
        assert abs(bs["liabilities"]["bepaari_payables"] - pay) < TOL
        assert abs(bs["assets"]["bepaari_advances"] - adv) < TOL
        assert abs(bs["difference"]) < TOL, f"BS difference={bs['difference']}"

    def test_amanat_head_matches_bs(self, admin):
        hs = admin.get(f"{BASE_URL}/api/head-statement/AMANAT", timeout=30)
        assert hs.status_code == 200, hs.text
        bs = admin.get(f"{BASE_URL}/api/balance-sheet", timeout=30).json()
        assert abs(hs.json()["closing_balance"] - bs["liabilities"]["amanat"]) < TOL


# ---------- DEMO tenant: None injection ----------
@pytest.fixture(scope="class")
def injected(mongo):
    db = mongo[DEMO_DB]
    tag = uuid.uuid4().hex[:6]
    ids = {k: [] for k in ("bepaaris", "daily_sales", "cash_book", "adjustments")}

    def ins(col, doc):
        doc.setdefault("id", f"TEST_{tag}_{uuid.uuid4().hex[:8]}")
        db[col].insert_one(doc)
        ids[col].append(doc["id"])
        return doc["id"]

    # B1: opening None, commission_percent None (-> settings rate), flat None, jb_override None
    b1 = ins("bepaaris", {"name": f"TEST_NullAll_{tag}", "phone": "9000000000", "is_active": True,
                          "opening_balance": None, "commission_percent": None,
                          "flat_rate_per_goat": None, "jb_rate_override": None})
    # B2: normal control bepaari
    b2 = ins("bepaaris", {"name": f"TEST_Normal_{tag}", "phone": "9000000001", "is_active": True,
                          "opening_balance": 1000.0, "commission_percent": 4.0,
                          "flat_rate_per_goat": None})
    # B3: commission_percent missing entirely, flat_rate set, opening missing
    b3 = ins("bepaaris", {"name": f"TEST_Flat_{tag}", "phone": "9000000002", "is_active": True,
                          "flat_rate_per_goat": 50.0, "jb_rate_override": 5.0})
    d = "2026-01-10"
    # sales for B1: one None gross, one None qty, one normal
    ins("daily_sales", {"date": d, "bepaari_id": b1, "gross_amount": None, "quantity": 2.0})
    ins("daily_sales", {"date": d, "bepaari_id": b1, "gross_amount": 5000.0, "quantity": None})
    ins("daily_sales", {"date": "2026-01-11", "bepaari_id": b1, "gross_amount": 3000.0, "quantity": 3.0})
    # B2 normal sale
    ins("daily_sales", {"date": d, "bepaari_id": b2, "gross_amount": 10000.0, "quantity": 5.0})
    # B3 sale with None gross
    ins("daily_sales", {"date": d, "bepaari_id": b3, "gross_amount": None, "quantity": 4.0})
    # cash entries for B1: every subtype with None + one normal payment
    for st in ("MOTOR", "BHUSSA", "GAWALI", "CASH_ADV", "PAYMENT"):
        ins("cash_book", {"date": d, "type": "BEPAARI", "party_id": b1, "sub_type": st, "amount": None,
                          "narration": "TEST_null"})
    ins("cash_book", {"date": d, "type": "BEPAARI", "party_id": b1, "sub_type": "PAYMENT", "amount": 100.0,
                      "narration": "TEST_ok"})
    # adjustments with None amount in multiple directions + one normal
    ins("adjustments", {"date": d, "debit_type": "DUKANDAR", "debit_party_id": "x", "credit_type": "BEPAARI",
                        "credit_party_id": b1, "amount": None, "narration": "TEST_null"})
    ins("adjustments", {"date": d, "debit_type": "BEPAARI", "debit_party_id": b1, "credit_type": "MANDI_EXPENSE",
                        "amount": None, "narration": "TEST_null"})
    ins("adjustments", {"date": d, "debit_type": "BEPAARI", "debit_party_id": b1, "credit_type": "BEPAARI",
                        "credit_party_id": b2, "amount": None, "narration": "TEST_null"})
    ins("adjustments", {"date": d, "debit_type": "MANDI_EXPENSE", "credit_type": "BEPAARI",
                        "credit_party_id": b1, "amount": 200.0, "narration": "TEST_ok"})
    yield {"b1": b1, "b2": b2, "b3": b3, "db": db}
    # cleanup ONLY by inserted ids
    for col, lst in ids.items():
        if lst:
            db[col].delete_many({"id": {"$in": lst}})
    for col, lst in ids.items():
        assert db[col].count_documents({"id": {"$in": lst}}) == 0


class TestDemoNoneInjection:
    def _rows(self, demo):
        r = demo.get(f"{BASE_URL}/api/bepaari-ledger", timeout=30)
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        return {x["id"]: x for x in r.json()}

    def test_ledger_200_with_nulls(self, demo, injected):
        rows = self._rows(demo)
        for k in ("b1", "b2", "b3"):
            assert injected[k] in rows

    def test_null_all_bepaari_math(self, demo, injected):
        settings = demo.get(f"{BASE_URL}/api/settings", timeout=20).json()
        rate = settings.get("commission_rate", 4)
        kkf = settings.get("kk_fixed", 100)
        jbr = settings.get("jb_rate", 10)
        r = self._rows(demo)[injected["b1"]]
        assert r["opening"] == 0
        assert abs(r["gross_sales"] - 8000) < TOL
        assert abs(r["quantity"] - 5) < TOL
        assert abs(r["commission"] - 8000 * rate / 100) < TOL
        assert abs(r["kk"] - kkf * 2) < TOL
        assert abs(r["jb"] - 5 * jbr) < TOL
        for f in ("motor", "bhussa", "gawali", "cash_adv"):
            assert r[f] == 0
        assert abs(r["payments"] - 100) < TOL
        exp_ded = 8000 * rate / 100 + kkf * 2 + 5 * jbr
        assert abs(r["total_deductions"] - exp_ded) < TOL
        assert abs(r["balance"] - (8000 - exp_ded - 100 + 200)) < TOL
        for v in r.values():
            assert v is not None

    def test_normal_bepaari_unaffected(self, demo, injected):
        settings = demo.get(f"{BASE_URL}/api/settings", timeout=20).json()
        kkf = settings.get("kk_fixed", 100)
        jbr = settings.get("jb_rate", 10)
        r = self._rows(demo)[injected["b2"]]
        exp_ded = 400 + kkf + 5 * jbr
        assert abs(r["balance"] - (1000 + 10000 - exp_ded)) < TOL  # None B1->B2 adj adds 0

    def test_flat_rate_and_missing_fields(self, demo, injected):
        settings = demo.get(f"{BASE_URL}/api/settings", timeout=20).json()
        kkf = settings.get("kk_fixed", 100)
        r = self._rows(demo)[injected["b3"]]
        assert r["opening"] == 0
        assert r["gross_sales"] == 0
        assert abs(r["commission"] - 200) < TOL
        assert abs(r["jb"] - 20) < TOL
        assert abs(r["balance"] - (0 - 200 - kkf - 20)) < TOL

    def test_as_on_date_with_nulls(self, demo, injected):
        r = demo.get(f"{BASE_URL}/api/bepaari-ledger", params={"as_on_date": "2026-01-10"}, timeout=30)
        assert r.status_code == 200, r.text[:300]
        row = next(x for x in r.json() if x["id"] == injected["b1"])
        assert abs(row["gross_sales"] - 5000) < TOL

    def test_balance_sheet_with_nulls(self, demo, injected):
        # Observational: balance-sheet has its own accrual code paths (not in scope of fix)
        r = demo.get(f"{BASE_URL}/api/balance-sheet", timeout=30)
        assert r.status_code == 200, f"balance-sheet with None data: {r.status_code} {r.text[:200]}"
