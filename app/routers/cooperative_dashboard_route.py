
import csv
from datetime import date
from io import StringIO

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.user_model import User
from app.schemas.cooperative_dashboard_schema import (
    CooperativeDashboardResponse,
    CooperativeReportResponse,
    CooperativeAuditLogResponse,
)
from app.services.cooperative_dashboard_service import DashboardService
from app.users import current_active_user


router = APIRouter(
    prefix="/dashboard",
    tags=["Cooperative Dashboard"],
)


@router.get(
    "/overview",
    response_model=CooperativeDashboardResponse,
    status_code=status.HTTP_200_OK,
)
async def get_dashboard_overview(
    user: User = Depends(current_active_user),
    db: AsyncSession = Depends(get_async_session),
):
    return await DashboardService(db).get_cooperative_dashboard(user=user)


@router.get(
    "/reports",
    response_model=CooperativeReportResponse,
    status_code=status.HTTP_200_OK,
)
async def get_cooperative_report(
    start_date: date | None = Query(
        default=None,
        description="Include records created on or after this date.",
    ),
    end_date: date | None = Query(
        default=None,
        description="Include records created before the day after this date.",
    ),
    export_format: str = Query(
        default="json",
        alias="format",
        pattern="^(json|csv)$",
    ),
    user: User = Depends(current_active_user),
    db: AsyncSession = Depends(get_async_session),
):
    report = await DashboardService(db).get_cooperative_report(
        user=user,
        start_date=start_date,
        end_date=end_date,
    )

    if export_format == "csv":
        output = StringIO()
        writer = csv.writer(output)

        writer.writerow(["Metric", "Value"])

        for field, value in report.model_dump().items():
            if value is None:
                value = ""
            elif hasattr(value, "isoformat"):
                value = value.isoformat()

            writer.writerow([field, value])

        output.seek(0)

        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": (
                    'attachment; filename="cooperative_report.csv"'
                )
            },
        )

    return report


@router.get(
    "/audit-logs",
    response_model=CooperativeAuditLogResponse,
    status_code=status.HTTP_200_OK,
)
async def get_cooperative_audit_logs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=150),
    category: str | None = Query(default=None, max_length=80),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    user: User = Depends(current_active_user),
    db: AsyncSession = Depends(get_async_session),
):
    return await DashboardService(db).get_cooperative_audit_logs(
        user=user,
        page=page,
        page_size=page_size,
        search=search,
        category=category,
        start_date=start_date,
        end_date=end_date,
    )
