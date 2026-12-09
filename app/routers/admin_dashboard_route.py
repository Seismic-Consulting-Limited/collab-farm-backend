import uuid
from datetime import date, datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session
from app.models.user_model import User
from app.schemas.admin_dashboard_schema import (
    AdminDashboardOverviewResponse,
    AdminFundingPipelineResponse,
    AdminReportResponse,
    AdminWorkQueueResponse,
    AuditLogDetailResponse,
    AuditLogGenerateRequest,
    AuditLogGenerateResponse,
    AuditLogItem,
    AuditLogSummaryResponse,
    PaginatedAuditLogResponse,
    PaginatedPendingVerificationResponse,
    PaginatedRiskCasesResponse,
)
from app.services.admin_dashboard_service import AdminDashboardService
from app.users import current_admin_user

router = APIRouter(
    prefix="/admin",
    tags=["Admin Dashboard"],
    dependencies=[Depends(current_admin_user)],
)


@router.get(
    "/dashboard/overview",
    response_model=AdminDashboardOverviewResponse,
    status_code=status.HTTP_200_OK,
)
async def get_admin_dashboard_overview(
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Complete Platform Overview payload: KPI cards, 8 work queue cards, funding pipeline, and recent activity."""
    return await AdminDashboardService(session).get_overview(admin=admin)


@router.get(
    "/dashboard/work-queue",
    response_model=AdminWorkQueueResponse,
    status_code=status.HTTP_200_OK,
)
async def get_admin_work_queue(
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Counts and routes for all 8 administrator work queue cards."""
    return await AdminDashboardService(session).get_work_queue()


@router.get(
    "/dashboard/funding-pipeline",
    response_model=AdminFundingPipelineResponse,
    status_code=status.HTTP_200_OK,
)
async def get_admin_funding_pipeline(
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Packages by status donut breakdown and Invested / Disbursed / Reconciled bar chart metrics."""
    return await AdminDashboardService(session).get_funding_pipeline()


@router.get(
    "/dashboard/recent-activity",
    response_model=List[AuditLogItem],
    status_code=status.HTTP_200_OK,
)
async def get_admin_recent_activity(
    limit: int = Query(6, ge=1, le=50),
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Latest entries from the platform audit log for the Recent Activity card."""
    return await AdminDashboardService(session).get_recent_activity(limit=limit)


@router.get(
    "/dashboard/users-awaiting-verification",
    response_model=PaginatedPendingVerificationResponse,
    status_code=status.HTTP_200_OK,
)
async def list_users_awaiting_verification(
    entity_type: Optional[str] = Query(
        None, description="Filter by entity_type: investor, farmer, or cooperative"
    ),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=100),
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Unified verification queue opened by the 'Users awaiting verification' card."""
    return await AdminDashboardService(session).list_users_awaiting_verification(
        entity_type=entity_type,
        search=search,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/dashboard/risk-cases",
    response_model=PaginatedRiskCasesResponse,
    status_code=status.HTTP_200_OK,
)
async def list_open_risk_cases(
    case_type: Optional[str] = Query(
        None, description="Filter by case_type: overdue_settlement or escalated_complaint"
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=100),
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Open risk cases queue (overdue settlements & escalated complaints)."""
    return await AdminDashboardService(session).list_open_risk_cases(
        case_type=case_type,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/audit-logs/generate",
    response_model=AuditLogGenerateResponse,
    status_code=status.HTTP_200_OK,
)
async def generate_audit_logs(
    payload: Optional[AuditLogGenerateRequest] = None,
    admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """
    Generate / backfill audit logs from all platform activity across Users, Farmers,
    Packages, Agreements, Investments, Wallet Transactions, Milestones, Disbursements,
    Settlements, and Complaints (strictly idempotent — never duplicates existing entries).
    """
    return await AdminDashboardService(session).generate_audit_logs(
        admin=admin, payload=payload
    )


@router.get(
    "/audit-logs/summary",
    response_model=AuditLogSummaryResponse,
    status_code=status.HTTP_200_OK,
)
async def get_audit_log_summary(
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Summary counts of platform audit logs broken down by category."""
    return await AdminDashboardService(session).get_audit_log_summary()


@router.get(
    "/audit-logs",
    response_model=PaginatedAuditLogResponse,
    status_code=status.HTTP_200_OK,
)
async def list_audit_logs(
    search: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    actor_email: Optional[str] = Query(None),
    actor_id: Optional[uuid.UUID] = Query(None),
    entity_type: Optional[str] = Query(None),
    entity_id: Optional[uuid.UUID] = Query(None),
    start_date: Optional[datetime] = Query(None),
    end_date: Optional[datetime] = Query(None),
    export_format: str = Query("json", alias="format", pattern="^(json|csv)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Full searchable & paginated platform audit logs (JSON or CSV export via ?format=csv)."""
    service = AdminDashboardService(session)
    result = await service.list_audit_logs(
        search=search,
        category=category,
        action=action,
        actor_email=actor_email,
        actor_id=actor_id,
        entity_type=entity_type,
        entity_id=entity_id,
        start_date=start_date,
        end_date=end_date,
        page=page,
        page_size=page_size,
    )
    if export_format == "csv":
        return Response(
            content=service.audit_logs_to_csv(result.items),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="collabfarm-audit-logs.csv"'
            },
        )
    return result


@router.get(
    "/audit-logs/{log_id}",
    response_model=AuditLogDetailResponse,
    status_code=status.HTTP_200_OK,
)
async def get_audit_log_detail(
    log_id: uuid.UUID,
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """View complete details of an individual audit log entry including metadata and hydrated related entity snapshot."""
    return await AdminDashboardService(session).get_audit_log_detail(log_id=log_id)


@router.get(
    "/reports",
    response_model=AdminReportResponse,
    status_code=status.HTTP_200_OK,
)
async def get_admin_reports(
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    export_format: str = Query("json", alias="format", pattern="^(json|csv)$"),
    _admin: User = Depends(current_admin_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Platform operational and financial report (JSON or downloadable CSV via ?format=csv)."""
    service = AdminDashboardService(session)
    report = await service.generate_report(start_date=start_date, end_date=end_date)
    if export_format == "csv":
        csv_body = service.report_to_csv(report)
        return Response(
            content=csv_body,
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="collabfarm-admin-report.csv"'
            },
        )
    return report
