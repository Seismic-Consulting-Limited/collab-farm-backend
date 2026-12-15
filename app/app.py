
from contextlib import asynccontextmanager
import os
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from app.db import create_db_and_tables
from app.users import (
    auth_backend,
    fastapi_users,
    google_oauth_client,
    SECRET,
)
from app.schemas.user_schema import UserRead, UserUpdate

from app.routers.profile_route import router as onboarding_router
from app.routers.auth_route import router as auth_router
from app.routers.package_route import router as packages_router
from app.routers.farmer_route import router as farmer_router

from app.routers.cooperative_dashboard_route import (
    router as cooperative_dashboard_router
)
from app.routers.credit_assessment_route import (
    router as credit_assessment_router
)
from app.routers.cooperative_investment_route import (
    router as cooperative_investment_router
)
from app.routers.disbursement_route import (
    router as disbursement_router
)
from app.routers.chatbot_route import router as chatbot_router
from app.routers.wallet_route import router as wallet_router
from app.routers.investor_dashboard_route import (
    router as investor_dashboard_router
)
from app.routers.investors_investment_route import (
    router as investors_investment_router
)
from app.routers.agreement_route import router as agreement_router
from app.routers.settlement_route import router as settlement_router
from app.routers.complaint_route import router as complaint_router
from app.routers.notification_route import router as notification_router
from app.routers.support_route import router as support_router
from app.routers.admin_farmer_route import router as admin_farmer_router
from app.routers.admin_investor_route import router as admin_investor_router
from app.routers.admin_cooperative_route import router as admin_cooperative_router
from app.routers.admin_package_route import router as admin_package_router
from app.routers.admin_milestone_route import router as admin_milestone_router
from app.routers.admin_disbursement_wallet_route import (
    router as admin_disbursement_wallet_router,
)
from app.routers.admin_dashboard_route import router as admin_dashboard_router

load_dotenv()

DEBUG = os.getenv("DEBUG", "false").strip().lower() in {"1", "true", "yes"}
AUTO_CREATE_TABLES = (
    os.getenv("AUTO_CREATE_TABLES", "false").strip().lower() in {"1", "true", "yes"}
)

limiter = Limiter(
    key_func=get_remote_address
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if AUTO_CREATE_TABLES:
        await create_db_and_tables()
    yield


app = FastAPI(
    title="CollabFarm",
    debug=DEBUG,
    lifespan=lifespan,
)


@app.get("/health", tags=["Health"])
async def health_check():
    return {"status": "ok"}


app.state.limiter = limiter
app.add_exception_handler(
    RateLimitExceeded,
    _rate_limit_exceeded_handler,
)

origins = [
    "http://localhost:5173",
    "http://localhost:5174",
    "https://collabfarm-investors.vercel.app",
    "https://collabfarm-cooperative.vercel.app",
    "https://collab-farm-zeta.vercel.app",
]

extra_origins = [
    origin.strip().rstrip("/")
    for origin in os.getenv("CORS_ORIGINS", "").split(",")
    if origin.strip() and origin.strip() != "*"
]
frontend_url = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
if frontend_url and frontend_url != "*":
    extra_origins.append(frontend_url)

for origin in extra_origins:
    if origin not in origins:
        origins.append(origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(
    fastapi_users.get_users_router(
        UserRead,
        UserUpdate
    ),
    prefix="/users",
    tags=["Users"],
)
app.include_router(
    fastapi_users.get_oauth_router(
        google_oauth_client,
        auth_backend,
        SECRET,
    ),
    prefix="/auth/google",
    tags=["Google Authentication"],
)
app.include_router(
    onboarding_router,
    prefix="/onboard",
)

app.include_router(cooperative_dashboard_router)
app.include_router(credit_assessment_router)
app.include_router(packages_router)
app.include_router(farmer_router)
app.include_router(admin_farmer_router)
app.include_router(admin_investor_router)
app.include_router(admin_cooperative_router)
app.include_router(admin_package_router)
app.include_router(admin_milestone_router)
app.include_router(admin_disbursement_wallet_router)
app.include_router(admin_dashboard_router)
app.include_router(cooperative_investment_router)
app.include_router(disbursement_router)
app.include_router(settlement_router)
app.include_router(complaint_router)
app.include_router(notification_router)
app.include_router(support_router)
app.include_router(investor_dashboard_router)
app.include_router(wallet_router)
app.include_router(investors_investment_router)
app.include_router(agreement_router)
app.include_router(chatbot_router)
