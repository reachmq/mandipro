"""
None-safety for /api/balance-sheet, /api/dukandar-ledger, /api/dashboard, POST /api/cash-book (iteration_12).
- MAIN tenant (admin@mandi.com): READ-ONLY. Reference production values must be unchanged.
- DEMO tenant: direct Mongo inserts of TEST_ docs with None numeric fields; cleanup by inserted ids;
  settings keys snapshotted and restored.
"""
import os
import uuid
from datetime import datetime
import pytest
import requests
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")
load_dotenv("/app/frontend/.env")
BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
MAIN_DB = os.environ["DB_NAME"]
DEMO_DB = MAIN_DB + "_demo"
TOL = 1e-6
SMALL = 0.01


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


# ---------- MAIN tenant: read-only production reference values ----------
REF = {
    ("liabilities", "total"): 8012171.96,
    ("assets", "total"): 8012171.96,
    ("liabilities", "capital"): 4469981,
    ("liabilities", "amanat"): 2500000,
    ("liabilities", "bepaari_payables"): 376010.64,
    ("assets", "patti"): 5702949,
    ("liabilities", "kk", "total"): 19400,
    ("liabilities", "jb", "total"): 6120,
    ("liabilities", "commission", "total"): 610449.32,
    ("liabilities", "zakat"): 30111,
    ("assets", "cash_balance"): 554980,
    ("assets", "bank_balance"): 306490,
    ("assets", "mandi_expenses", "total"): 109905,
    ("assets", "bf_discount", "total"): 27872,
    ("assets", "mhn_personal", "total"): 118409,
}


def _dig(d, path):
    for p in path:
        d = d[p]
    return d


class TestMainTenantReadOnly:
    def test_balance_sheet_reference_values(self, admin):
        r = admin.get(f"{BASE_URL}/api/balance-sheet", timeout=60)
        assert r.status_code == 200, r.text[:300]
        bs = r.json()
        bad = []
        for path, exp in REF.items():
            got = _dig(bs, path)
            if abs(got - exp) > 1e-4:  # reference values are rounded to 2dp
                bad.append(f"{'.'.join(path)}: got={got} exp={exp}")
        assert not bad, "MAIN BS deviation: " + "; ".join(bad)
        assert abs(bs["difference"]) < SMALL

    def test_dashboard_main(self, admin):
        r = admin.get(f"{BASE_URL}/api/dashboard", timeout=60)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert abs(d["summary"]["cash_balance"] - 554980) < 1e-4
        assert abs(d["summary"]["bank_balance"] - 306490) < 1e-4
        assert isinstance(d["today"]["sales_amount"], (int, float))

    def test_dukandar_ledger_main_matches_bs_patti(self, admin):
        r = admin.get(f"{BASE_URL}/api/dukandar-ledger", timeout=60)
        assert r.status_code == 200, r.text[:300]
        rows = r.json()
        patti = sum(x["balance"] for x in rows if x["balance"] > 0)
        assert abs(patti - 5702949) < 1e-4
        for x in rows:
            assert x["opening"] is not None and x["purchases"] is not None

    @pytest.mark.parametrize("head,path", [
        ("MANDI_EXPENSE", ("assets", "mandi_expenses", "total")),
        ("AMANAT", ("liabilities", "amanat")),
        ("KK", ("liabilities", "kk", "total")),
        ("JB", ("liabilities", "jb", "total")),
        ("COMMISSION", ("liabilities", "commission", "total")),
        ("ZAKAT", ("liabilities", "zakat")),
        ("CASH", ("assets", "cash_balance")),
        ("BANK", ("assets", "bank_balance")),
        ("BF_DISCOUNT", ("assets", "bf_discount", "total")),
        ("MHN_PERSONAL", ("assets", "mhn_personal", "total")),
        ("CAPITAL", ("liabilities", "capital")),
    ])
    def test_head_statement_matches_bs(self, admin, head, path):
        hs = admin.get(f"{BASE_URL}/api/head-statement/{head}", timeout=60)
        assert hs.status_code == 200, hs.text[:300]
        bs = admin.get(f"{BASE_URL}/api/balance-sheet", timeout=60).json()
        assert abs(hs.json()["closing_balance"] - _dig(bs, path)) < SMALL


# ---------- DEMO tenant: None injection ----------
SETTINGS_NULL_KEYS = ["jb_opening", "kk_opening", "commission_opening", "zakat_opening", "opening_cash",
                      "opening_bank", "mandi_exp_opening", "bf_disc_opening", "mhn_personal_opening"]


@pytest.fixture(scope="class")
def injected(mongo, demo):
    db = mongo[DEMO_DB]
    # Make sure demo settings doc exists (get_settings auto-creates) then snapshot keys to restore
    assert demo.get(f"{BASE_URL}/api/settings", timeout=20).status_code == 200
    s_before = db.settings.find_one({"id": "settings"}) or {}
    s_snapshot = {k: s_before[k] for k in SETTINGS_NULL_KEYS if k in s_before}
    s_missing = [k for k in SETTINGS_NULL_KEYS if k not in s_before]

    tag = uuid.uuid4().hex[:6]
    cols = ("bepaaris", "dukandars", "daily_sales", "cash_book", "adjustments", "advance_parties", "capital_partners")
    ids = {k: [] for k in cols}

    def ins(col, doc):
        doc.setdefault("id", f"TEST_{tag}_{uuid.uuid4().hex[:8]}")
        db[col].insert_one(doc)
        ids[col].append(doc["id"])
        return doc["id"]

    today = datetime.utcnow().strftime("%Y-%m-%d")
    d = "2026-01-10"
    b1 = ins("bepaaris", {"name": f"TEST_B_{tag}", "is_active": True, "opening_balance": None,
                          "commission_percent": None, "flat_rate_per_goat": None, "jb_rate_override": None})
    d1 = ins("dukandars", {"name": f"TEST_DNull_{tag}", "is_active": True, "opening_balance": None})
    d2 = ins("dukandars", {"name": f"TEST_DOk_{tag}", "is_active": True, "opening_balance": 500.0})
    ap = ins("advance_parties", {"name": f"TEST_AP_{tag}", "is_active": True, "opening_balance": None})
    cp = ins("capital_partners", {"name": f"TEST_CP_{tag}", "partner_type": "CAPITAL", "is_active": True,
                                  "opening_balance": None})
    # sales: D1 with dukandar_amount None / gross None / discount None, D2 normal
    ins("daily_sales", {"date": d, "bepaari_id": b1, "dukandar_id": d1, "gross_amount": 4000.0,
                        "dukandar_amount": None, "quantity": 2.0, "discount": None})
    ins("daily_sales", {"date": d, "bepaari_id": b1, "dukandar_id": d1, "gross_amount": None,
                        "dukandar_amount": None, "quantity": None, "discount": 50.0})
    ins("daily_sales", {"date": d, "bepaari_id": b1, "dukandar_id": d2, "gross_amount": 1000.0,
                        "dukandar_amount": 1200.0, "quantity": 1.0, "discount": 0.0})
    # today sale with gross None (dashboard)
    ins("daily_sales", {"date": today, "bepaari_id": b1, "dukandar_id": d2, "gross_amount": None,
                        "dukandar_amount": None, "quantity": 1.0, "discount": 0.0})
    # cash: dukandar RECEIPT with amount None & bf_disc None; RECEIPT amount ok & bf_disc None; REFUND None; BF_DISC None
    ins("cash_book", {"date": d, "type": "DUKANDAR", "party_id": d1, "sub_type": "RECEIPT", "amount": None,
                      "bf_disc": None, "mode": "CASH", "particulars": "TEST_null"})
    ins("cash_book", {"date": d, "type": "DUKANDAR", "party_id": d1, "sub_type": "RECEIPT", "amount": 1000.0,
                      "bf_disc": None, "mode": "BANK", "particulars": "TEST_ok"})
    ins("cash_book", {"date": d, "type": "DUKANDAR", "party_id": d1, "sub_type": "REFUND", "amount": None,
                      "mode": "CASH", "particulars": "TEST_null"})
    ins("cash_book", {"date": d, "type": "DUKANDAR", "party_id": d1, "sub_type": "BF_DISC", "amount": None,
                      "mode": "CASH", "particulars": "TEST_null"})
    # other heads with None amount
    for typ, st, extra in [("JB", "JB_PAID", {}), ("ZAKAT", "PROVISION", {}), ("ZAKAT", "PAID", {}),
                           ("EXPENSE", "MANDI", {}), ("EXPENSE", "MHN_PERSONAL", {}),
                           ("ADVANCE", "GIVEN", {"party_id": ap, "party_name": f"TEST_AP_{tag}"}),
                           ("ADVANCE", "RECEIVED", {"party_id": ap, "party_name": f"TEST_AP_{tag}"}),
                           ("CAPITAL", "TAKEN", {"party_id": cp, "party_name": f"TEST_CP_{tag}"}),
                           ("CAPITAL", "REPAID", {"party_id": cp, "party_name": f"TEST_CP_{tag}"})]:
        doc = {"date": d, "type": typ, "sub_type": st, "amount": None, "mode": "CASH", "particulars": "TEST_null"}
        doc.update(extra)
        ins("cash_book", doc)
    # adjustments with None amount, hitting all 6 dukandar buckets + heads + advance + capital + cash/bank
    adj_pairs = [
        ("DUKANDAR", d1, "BEPAARI", b1), ("DUKANDAR", d1, "ADVANCE", ap), ("DUKANDAR", d1, "MANDI_EXPENSE", None),
        ("ADVANCE", ap, "DUKANDAR", d1), ("BEPAARI", b1, "DUKANDAR", d1), ("BF_DISCOUNT", None, "DUKANDAR", d1),
        ("COMMISSION", None, "KK", None), ("JB", None, "ZAKAT", None), ("MHN_PERSONAL", None, "CASH", None),
        ("BANK", None, "MANDI_EXPENSE", None), ("CAPITAL", cp, "CAPITAL", cp),
    ]
    for dt, dp, ct, cpid in adj_pairs:
        ins("adjustments", {"date": d, "debit_type": dt, "debit_party_id": dp, "credit_type": ct,
                            "credit_party_id": cpid, "amount": None, "narration": "TEST_null"})
    # one normal adjustment: D1 debit -> MANDI_EXPENSE 100 (writes off D1 receivable)
    ins("adjustments", {"date": d, "debit_type": "MANDI_EXPENSE", "debit_party_id": None, "credit_type": "DUKANDAR",
                        "credit_party_id": d1, "amount": 100.0, "narration": "TEST_ok"})
    # settings: set openings to None
    db.settings.update_one({"id": "settings"}, {"$set": {k: None for k in SETTINGS_NULL_KEYS}})

    yield {"b1": b1, "d1": d1, "d2": d2, "ap": ap, "cp": cp, "db": db, "today": today}

    # ---- cleanup ONLY by inserted ids; restore settings ----
    restore = {"$set": s_snapshot} if s_snapshot else {}
    if s_missing:
        restore["$unset"] = {k: "" for k in s_missing}
    if restore:
        db.settings.update_one({"id": "settings"}, restore)
    for col, lst in ids.items():
        if lst:
            db[col].delete_many({"id": {"$in": lst}})
    for col, lst in ids.items():
        assert db[col].count_documents({"id": {"$in": lst}}) == 0


class TestDemoNoneInjection:
    def test_dukandar_ledger_200(self, demo, injected):
        r = demo.get(f"{BASE_URL}/api/dukandar-ledger", timeout=30)
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        rows = {x["id"]: x for x in r.json()}
        assert injected["d1"] in rows and injected["d2"] in rows

    def test_dukandar_null_math(self, demo, injected):
        rows = {x["id"]: x for x in demo.get(f"{BASE_URL}/api/dukandar-ledger", timeout=30).json()}
        r = rows[injected["d1"]]
        assert r["opening"] == 0
        assert abs(r["purchases"] - 4000) < SMALL  # dukandar_amount None -> gross; both None -> 0
        assert abs(r["discounts"] - 50) < SMALL
        assert abs(r["receipts"] - 1000) < SMALL
        # balance = 4000 - 50 - 1000 + 0 refunds - 0 bf - 100 writeoff (credit_from_expense)
        assert abs(r["balance"] - 2850) < SMALL, r
        for k, v in r.items():
            if k not in ("oldest_unpaid_days", "oldest_unpaid_date", "last_txn_date"):
                assert v is not None, f"{k} is None"

    def test_dukandar_control_unaffected(self, demo, injected):
        rows = {x["id"]: x for x in demo.get(f"{BASE_URL}/api/dukandar-ledger", timeout=30).json()}
        r = rows[injected["d2"]]
        assert abs(r["balance"] - (500 + 1200)) < SMALL  # today sale with all None adds 0

    def test_dukandar_as_on_date(self, demo, injected):
        r = demo.get(f"{BASE_URL}/api/dukandar-ledger", params={"as_on_date": "2026-01-10"}, timeout=30)
        assert r.status_code == 200, r.text[:300]

    def test_balance_sheet_200_with_nulls(self, demo, injected):
        r = demo.get(f"{BASE_URL}/api/balance-sheet", timeout=30)
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        bs = r.json()
        for path in [("liabilities", "total"), ("assets", "total"), ("assets", "cash_balance"),
                     ("assets", "bank_balance"), ("liabilities", "zakat"), ("liabilities", "jb", "total"),
                     ("liabilities", "kk", "total"), ("liabilities", "commission", "total"),
                     ("assets", "mandi_expenses", "total"), ("assets", "bf_discount", "total"),
                     ("assets", "mhn_personal", "total"), ("liabilities", "capital"), ("difference",)]:
            v = _dig(bs, path)
            assert isinstance(v, (int, float)), f"{path} = {v!r}"

    def test_balance_sheet_null_contributions_are_zero(self, demo, injected):
        bs = demo.get(f"{BASE_URL}/api/balance-sheet", timeout=30).json()
        # Demo DB was empty pre-test, so all heads come only from our injected docs
        assert abs(bs["assets"]["bank_balance"] - 1000) < SMALL  # bf_disc None -> 0
        assert abs(bs["assets"]["cash_balance"] - 0) < SMALL
        assert abs(bs["liabilities"]["zakat"]) < SMALL
        assert abs(bs["liabilities"]["jb"]["paid"]) < SMALL
        assert abs(bs["assets"]["mandi_expenses"]["total"] - 100) < SMALL
        ap_rows = [a for a in bs["assets"]["advance_receivables"] if a["id"] == injected["ap"]]
        assert ap_rows == []  # 0 balance -> not listed
        cp_rows = [c for c in bs["liabilities"]["capital_list"] if c.get("id") == injected["cp"]]
        for c in cp_rows:
            assert abs(c["amount"]) < SMALL

    def test_balance_sheet_as_on_date(self, demo, injected):
        r = demo.get(f"{BASE_URL}/api/balance-sheet", params={"as_on_date": "2026-01-10"}, timeout=30)
        assert r.status_code == 200, r.text[:300]

    def test_dashboard_today_none_gross(self, demo, injected):
        r = demo.get(f"{BASE_URL}/api/dashboard", timeout=30)
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        t = r.json()["today"]
        assert t["sales_count"] >= 1
        assert t["sales_amount"] == 0

    def test_bepaari_ledger_still_ok(self, demo, injected):
        r = demo.get(f"{BASE_URL}/api/bepaari-ledger", timeout=30)
        assert r.status_code == 200, r.text[:300]


class TestCashBookCreateDemo:
    def test_amount_none_rejected_or_coerced(self, demo, mongo):
        db = mongo[DEMO_DB]
        r = demo.post(f"{BASE_URL}/api/cash-book", json={"date": "2026-01-12", "type": "EXPENSE", "sub_type": "MISC",
                                                          "amount": None, "mode": "CASH", "particulars": "TEST_null"},
                      timeout=20)
        if r.status_code == 200:
            cid = r.json()["id"]
            doc = db.cash_book.find_one({"id": cid})
            db.cash_book.delete_one({"id": cid})
            assert doc["amount"] is not None and doc["bf_disc"] is not None
        else:
            assert r.status_code == 422, r.text

    def test_bf_disc_none(self, demo, mongo):
        db = mongo[DEMO_DB]
        r = demo.post(f"{BASE_URL}/api/cash-book", json={"date": "2026-01-12", "type": "EXPENSE", "sub_type": "MISC",
                                                          "amount": 10, "bf_disc": None, "mode": "CASH",
                                                          "particulars": "TEST_null"}, timeout=20)
        if r.status_code == 200:
            cid = r.json()["id"]
            doc = db.cash_book.find_one({"id": cid})
            db.cash_book.delete_one({"id": cid})
            assert doc["bf_disc"] is not None
        else:
            assert r.status_code == 422, r.text

    def test_valid_create_stores_numbers(self, demo, mongo):
        db = mongo[DEMO_DB]
        r = demo.post(f"{BASE_URL}/api/cash-book", json={"date": "2026-01-12", "type": "EXPENSE", "sub_type": "MISC",
                                                          "amount": 25.5, "mode": "CASH",
                                                          "particulars": "TEST_ok"}, timeout=20)
        assert r.status_code == 200, r.text
        cid = r.json()["id"]
        doc = db.cash_book.find_one({"id": cid})
        g = demo.get(f"{BASE_URL}/api/cash-book", timeout=20)
        db.cash_book.delete_one({"id": cid})
        assert doc["amount"] == 25.5 and doc["bf_disc"] == 0
        assert g.status_code == 200
