from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from app.dashboard import NotLoggedIn
from app.dashboard import router as dashboard_router
from app.routers.review_router import router as review_router

app = FastAPI(title="Onboarding & Risk Triage Control Plane")
app.include_router(review_router)
app.include_router(dashboard_router)


@app.exception_handler(NotLoggedIn)
async def not_logged_in_handler(request: Request, exc: NotLoggedIn) -> RedirectResponse:
    return RedirectResponse(url=f"/dashboard/login?next={exc.next_path}", status_code=303)