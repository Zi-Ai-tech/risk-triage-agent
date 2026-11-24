from fastapi.testclient import TestClient
from app.main import app

c = TestClient(app, follow_redirects=False)

# 1. Unauthenticated → redirect to login
r = c.get("/dashboard/")
print(f"unauth queue       : {r.status_code} → {r.headers.get('location')}  (expect 303 → /dashboard/login)")
assert r.status_code == 303

# 2. Login page renders
r = c.get("/dashboard/login")
print(f"login page         : {r.status_code}  (expect 200)")
assert r.status_code == 200 and "Sign in" in r.text

# 3. Bad token on login → stays on login with error
r = c.post("/dashboard/login", data={"token": "bogus", "next": "/dashboard/"})
print(f"bad login          : {r.status_code}  (expect 401)")
assert r.status_code == 401

# 4. Good token → 303 redirect + cookie
r = c.post("/dashboard/login", data={"token": "dev-alice-token", "next": "/dashboard/"})
print(f"good login         : {r.status_code} → {r.headers.get('location')}  (expect 303 → /dashboard/)")
assert r.status_code == 303
assert "rt_dashboard_token" in r.cookies

# 5. With cookie, queue renders
r = c.get("/dashboard/", cookies=r.cookies)
print(f"authed queue       : {r.status_code}  (expect 200)")
assert r.status_code == 200 and "Escalation Queue" in r.text

print("DASHBOARD OK")