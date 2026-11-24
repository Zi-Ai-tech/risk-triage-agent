from fastapi.testclient import TestClient
from app.main import app
from app.database import SessionLocal
from sqlalchemy import text

with SessionLocal() as db:
    row = db.execute(
        text("SELECT id FROM onboarding_applications WHERE registration_number = 'DEMO-2026-11-001' LIMIT 1")
    ).fetchone()

if not row:
    print("No DEMO-2026-11-001 case — re-run seed_demo.sql first.")
    raise SystemExit(1)

app_id = str(row[0])
c = TestClient(app, follow_redirects=False)

r = c.post("/dashboard/login", data={"token": "dev-alice-token", "next": "/dashboard/"})
assert r.status_code == 303, f"login failed: {r.status_code}"
cookies = r.cookies

# 1. Page renders with both submit buttons
r = c.get(f"/dashboard/case/{app_id}", cookies=cookies)
assert r.status_code == 200, f"case page: {r.status_code}"
assert 'value="human_approved"' in r.text, "approve submit button missing"
assert 'value="human_rejected"' in r.text, "reject submit button missing"
print(f"case page renders     : {r.status_code}  (approve+reject buttons present)")

# 2. Short notes → back to form with error
r = c.post(
    f"/dashboard/case/{app_id}/decide",
    data={"decision": "human_approved", "reason_code": "VERIFIED_MANUAL_DOCUMENT", "notes": "short"},
    cookies=cookies,
)
assert r.status_code == 303, f"short notes should 303, got {r.status_code}"
assert "error=" in r.headers["location"]
print(f"short notes           : 303 → {r.headers['location']}")

# 3. Reason mismatch → back to form with error
r = c.post(
    f"/dashboard/case/{app_id}/decide",
    data={"decision": "human_approved", "reason_code": "CONFIRMED_POLICY_VIOLATION", "notes": "This should not submit."},
    cookies=cookies,
)
assert r.status_code == 303 and "error=" in r.headers["location"]
print(f"reason mismatch       : 303 → {r.headers['location']}")

# 4. Valid submission → queue
r = c.post(
    f"/dashboard/case/{app_id}/decide",
    data={
        "decision": "human_approved",
        "reason_code": "VERIFIED_MANUAL_DOCUMENT",
        "notes": "Verified registration and cert match. Approved under manual review.",
    },
    cookies=cookies,
)
assert r.status_code == 303 and r.headers["location"] == "/dashboard/"
print(f"valid submission      : 303 → {r.headers['location']}")

# 5. DB state
with SessionLocal() as db:
    decision = db.execute(
        text("""
            SELECT reviewer_id, final_status::text AS final_status, override_reason_code
            FROM human_review_decisions
            WHERE application_id = :id
            ORDER BY decided_at DESC LIMIT 1
        """),
        {"id": app_id},
    ).mappings().first()
    status = db.execute(
        text("SELECT status::text AS status FROM onboarding_applications WHERE id = :id"),
        {"id": app_id},
    ).scalar()

print(f"DB decision row       : reviewer={decision['reviewer_id']}, final={decision['final_status']}, reason={decision['override_reason_code']}")
print(f"DB app status         : {status}")
assert decision["reviewer_id"] == "alice"
assert decision["final_status"] == "human_approved"
assert status == "human_approved"

print("\nDECISION FLOW OK")