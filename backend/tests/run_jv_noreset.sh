#!/bin/bash
# Runs test_jv_directional.py WITHOUT calling /api/demo/reset; cleans up only demo docs created during the run.
set -e
cd /app/backend
sed 's#^\(\s*\)\(r = \)\?s.post(f"{BASE_URL}/api/demo/reset".*#\1r = type("R",(),{"status_code":200,"text":""})()#' tests/test_jv_directional.py > tests/_tmp_jv_noreset_test.py
python - <<'EOF' > /tmp/jv_snapshot.json
import os, json
from pymongo import MongoClient
from dotenv import load_dotenv
load_dotenv("/app/backend/.env")
db = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"] + "_demo"]
print(json.dumps({c: [str(d["_id"]) for d in db[c].find({}, {"_id": 1})] for c in db.list_collection_names()}))
EOF
python -m pytest tests/_tmp_jv_noreset_test.py -v --tb=short -p no:xdist --junitxml=/app/test_reports/pytest/pytest_jv_directional.xml 2>&1 | tail -25 || true
python - <<'EOF'
import os, json
from bson import ObjectId
from pymongo import MongoClient
from dotenv import load_dotenv
load_dotenv("/app/backend/.env")
db = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"] + "_demo"]
snap = json.load(open("/tmp/jv_snapshot.json"))
for c in ["bepaaris", "dukandars", "adjustments", "cash_book", "daily_sales"]:
    before = set(snap.get(c, []))
    new = [d["_id"] for d in db[c].find({}, {"_id": 1}) if str(d["_id"]) not in before]
    if new:
        r = db[c].delete_many({"_id": {"$in": new}})
        print(f"cleanup {c}: deleted {r.deleted_count}")
EOF
rm -f tests/_tmp_jv_noreset_test.py
