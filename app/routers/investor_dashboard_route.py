
import csv
from datetime import date
from io import StringIO

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.utils.dependencies import require_approved_investor
from app.db import get_async_session
from app.models.user_model import User
from app.schemas.investor_dashboard_schema import (
    InvestorCooperativesResponse,
    InvestorDashboardResponse,
    InvestorReportResponse,
    InvestorAuditLogResponse,
)
from app.services.investor_dashboard_service import InvestorDashboardService
from app.services.investor_cooperative_service import InvestorCooperativeService
from app.users import current_active_user


router = APIRouter(
    prefix="/investor",
    tags=["Investor Dashboard"],
    dependencies=[Depends(require_approved_investor)],
)


# ---------------------------------------------------------
# EXISTING: INVESTOR DASHBOARD
# ---------------------------------------------------------

@router.get(
    "/dashboard",
    response_model=InvestorDashboardResponse,
    status_code=status.HTTP_200_OK,
)
async def get_investor_dashboard(
    user: User = Depends(current_active_user),
    db: AsyncSession = Depends(get_async_session),
):
    return await InvestorDashboardService(db).get_dashboard_data(
        investor_id=user.id
    )


# ---------------------------------------------------------
# EXISTING: LIST COOPERATIVES
# ---------------------------------------------------------

@router.get(
    "/cooperatives",
    response_model=InvestorCooperativesResponse,
    status_code=status.HTTP_200_OK,
)
async def list_investor_cooperatives(
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=100),
    db: AsyncSession = Depends(get_async_session),
):
    return await InvestorCooperativeService(db).list_cooperatives(
        page=page,
        page_size=page_size,
    )


# ---------------------------------------------------------
# NEW: INVESTOR REPORT
# ---------------------------------------------------------

@router.get(
    "/reports",
    response_model=InvestorReportResponse,
    status_code=status.HTTP_200_OK,
)
async def get_investor_report(
    start_date: date | None = Query(
        None,
        description="Start date in YYYY-MM-DD format",
    ),
    end_date: date | None = Query(
        None,
        description="End date in YYYY-MM-DD format",
    ),
    report_format: str = Query(
        "json",
        alias="format",
        pattern="^(json|csv)$",
        description="Report format: json or csv",
    ),
    user: User = Depends(current_active_user),
    db: AsyncSession = Depends(get_async_session),
):
    report = await InvestorDashboardService(db).get_investor_report(
        user=user,
        start_date=start_date,
        end_date=end_date,
    )

    if report_format == "json":
        return report

    # Convert the Pydantic report into CSV rows.
    report_data = report.model_dump(mode="json")

    output = StringIO()
    writer = csv.writer(output)

    writer.writerow(["Field", "Value"])

    for field, value in report_data.items():
        writer.writerow([field, value if value is not None else ""])

    output.seek(0)

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": (
                'attachment; filename="investor_report.csv"'
            )
        },
    )


# ---------------------------------------------------------
# NEW: INVESTOR AUDIT LOGS
# ---------------------------------------------------------

@router.get(
    "/audit-logs",
    response_model=InvestorAuditLogResponse,
    status_code=status.HTTP_200_OK,
)
async def get_investor_audit_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(
        None,
        description="Search action, description, category or entity type",
    ),
    category: str | None = Query(
        None,
        description="Filter by audit-log category",
    ),
    start_date: date | None = Query(
        None,
        description="Start date in YYYY-MM-DD format",
    ),
    end_date: date | None = Query(
        None,
        description="End date in YYYY-MM-DD format",
    ),
    user: User = Depends(current_active_user),
    db: AsyncSession = Depends(get_async_session),
):
    return await InvestorDashboardService(db).get_investor_audit_logs(
        user=user,
        page=page,
        page_size=page_size,
        search=search,
        category=category,
        start_date=start_date,
        end_date=end_date,
    )
