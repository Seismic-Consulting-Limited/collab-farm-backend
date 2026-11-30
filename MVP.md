# CollabFarm — Minimum Viable Product (MVP) Document

**Product:** CollabFarm Platform (Backend API & Core Workflows)  
**Version:** MVP v1.0  
**Target Market:** Nigerian Agricultural Finance & Cooperative Ecosystem (NGN)  
**Web App URL:** `https://collab-farm-zeta.vercel.app`

---

## 1. Executive Summary

**CollabFarm** is an agricultural investment and cooperative management platform that connects vetted agricultural cooperatives and smallholder farmers with individual and institutional (group) investors.

Rather than releasing funds blindly, CollabFarm structures agricultural financing into **admin-reviewed funding packages** backed by **verified cooperatives**, **verified farmers**, **itemized farm input budgets**, and **category-specific 4-tranche disbursement plans**. Investors fund NGN wallets via Paystack, invest in approved packages, and track tranche disbursements and repayments through to settlement.

### Core Value Proposition

| Stakeholder | Value Delivered in MVP |
| --- | --- |
| **Investors** (Individual & Group) | Discover verified cooperatives and vetted farming packages, fund/withdraw via Paystack, monitor 4-tranche fund release progress, and track expected ROI and payback dates. |
| **Cooperatives** | Digitally onboard farmers and farms, build structured funding packages with per-farmer allocations, track investor capital inflows, monitor disbursements, and report harvest settlements. |
| **Smallholder Farmers** *(via Cooperatives)* | Gain structured access to input financing with transparent allocation amounts, tenures, and milestone tracking without needing direct capital-market access. |
| **Platform Admins** | Control platform risk through dedicated verification queues for cooperatives, investors, farmers, and packages (including proposing package edits), oversee disbursements/settlements, and resolve complaints. |

---

## 2. User Roles & Access Control

CollabFarm enforces role-based access control (RBAC) combined with KYC verification gates:

| Role | Sub-types / Scope | Verification Gate | Primary Capabilities |
| --- | --- | --- | --- |
| **Public / Unauthenticated** | Prospective users | None | Register, verify email OTP, login/refresh/logout, reset password, Google OAuth, health check, and AI Assistant chat (`POST /chat`). |
| **Investor** (`INVESTOR`) | `INDIVIDUAL`, `INVESTMENT_GROUP` | `verification_status == APPROVED` required for wallet, dashboard, cooperatives directory, and investing (`require_approved_investor`) | Submit KYC profile, fund/withdraw NGN wallet, browse cooperatives & approved packages, invest in packages, track tranche progress, raise complaints/support requests. |
| **Cooperative** (`COOPERATIVE`) | Registered agricultural cooperative | `verification_status == APPROVED` required for write actions (`cooperative_write_access`); read-only dashboard access while pending | Submit cooperative KYC & bank details, register/manage farmers & farms, create/update funding packages, respond to admin edit proposals, view investments & disbursements, report settlement returns. |
| **Admin** (`ADMIN`) | Platform operators | Auto-approved on creation (`current_admin_user`) | Approve/reject cooperatives, investors, and farmers; approve/reject/propose edits on packages; update disbursement statuses; verify/confirm settlement receipts; assign & resolve complaints. |

### KYC & Verification Lifecycle

`NOT_SUBMITTED` → *(Profile + Cloudinary KYC upload)* → `PENDING` → *(Admin review)* → `APPROVED` or `REJECTED` (with review note + in-app notification).

---

## 3. Core MVP Feature Modules

### 3.1 Authentication & Account Security
- **Email/Password Auth**: Registration with Argon2/bcrypt password hashing, login supporting both JSON and OAuth2 form payloads, 1-hour JWT access tokens, 30-day refresh tokens (`/auth/refresh`), and logout (`/auth/logout`).
- **Email OTP Verification**: 6-digit cryptographic OTP valid for 15 minutes with resend support (`/auth/verify-otp`, `/auth/resend-verification`).
- **Password Recovery & Management**: Signed time-limited reset tokens (1-hour validity) via `/auth/forgot-password` and `/auth/reset-password`, plus authenticated password changes (`/onboard/profile/change-password`).
- **Google OAuth**: Integrated via `fastapi-users` + `httpx-oauth` (`/auth/google`).
- **API Protection**: SlowAPI IP-based rate limiting configured at the application level.

### 3.2 Multi-Persona Onboarding & KYC Verification
- **Individual Investor Profile** (`/onboard/profile/individual-investor`): ID number, nationality, optional address, and private government ID document upload.
- **Investment Group Profile** (`/onboard/profile/investment-group`): Company name, address, contact details, year established, CAC/registration number, registration document, and proof of address.
- **Cooperative Profile** (`/onboard/profile/cooperative`): Cooperative name, year established, registration number, phone, address, LGA, state, NGN settlement bank details (`account_number`, `bank_name`, `account_name`), registration certificate, and proof of address.
- **Private Document Storage**: All KYC files and evidence attachments upload to **Cloudinary** with `type="private"` and `resource_type="auto"`.
- **Admin Verification Queues**: Paginated pending review lists and approve/reject endpoints for investors (`/admin/investors`) and cooperatives (`/admin/cooperatives`).

### 3.3 Farmer & Farm Management
- **Farmer Registry** (`/farmers`): Cooperatives register farmers with identity fields (full/first/last name, DOB, 11-digit NIN, email, phone, gender), farming category, years of experience, NGN bank details, photo & ID photo uploads, and terms consent.
- **Farm Registry** (`/farmers/{farmer_id}/farms`): Multiple farms per farmer capturing name, location, size in hectares, farming category, and status (`ACTIVE` / `INACTIVE`).
- **Admin Farmer Verification** (`/admin/farmers`): Admins inspect farmer profiles/farms, filter across cooperatives, and approve or reject farmers (`PENDING` → `APPROVED` / `REJECTED`) before they participate in funding packages.

### 3.4 Funding Packages & Two-Way Review Workflow
- **Structured Packages** (`/packages`): Cooperatives create packages with unique `PKG-*` codes, tier (`STARTER`, `GROWTH`, `COMMERCIAL`), farming category (`CROP_FARMING`, `FISHERY`, `MIXED_FARMING`, `LIVESTOCK`, `POULTRY`, `CUSTOM`), target `fund_amount`, funding close date, start/end dates, min/max investment limits, minimum funding target, expected output, expected return range, tenure (months), expected ROI, cooperative share %, itemized `whats_included` input list, and per-farmer allocations (validated to sum exactly to `fund_amount`).
- **Two-Way Review Negotiation**:
  1. New packages enter `PENDING_ADMIN`.
  2. Admins (`/admin/packages/{package_id}/review`) can `APPROVE`, `REJECT`, or `PROPOSE_EDITS` (attaching modified terms, moving status to `PENDING_COOPERATIVE`).
  3. Cooperatives (`/packages/{package_id}/review-response`) accept or reject proposed edits with a note.
- **Platform-Fixed 4-Tranche Funding Plans**: Every package automatically generates a category-tailored 4-tranche release schedule with release prerequisites:
  - **Crop Farming**: T1 Project preparation (30%) → T2 Planting (30%) → T3 Crop maintenance (25%) → T4 Harvest (15%)
  - **Fishery**: T1 Pond preparation (25%) → T2 Stocking & feed (35%) → T3 Fish growth & care (25%) → T4 Harvest & sale (15%)
  - **Mixed Farming**: T1 Farm setup (25%) → T2 Crops & livestock inputs (30%) → T3 Growing & husbandry (25%) → T4 Harvest & processing (20%)
  - **Livestock**: T1 Housing & stock prep (30%) → T2 Feed & animal health (25%) → T3 Rearing & monitoring (25%) → T4 Sale & closeout (20%)
  - **Poultry**: T1 Housing & brooding (30%) → T2 Brooding & early care (30%) → T3 Growing & flock care (25%) → T4 Processing & sale (15%)

### 3.5 Investor Wallet & Paystack Payment Rails
- **Wallet Ledger** (`/wallet`): Tracks `available_balance`, `locked_funds`, and `actively_distributed` per user, with full transaction history (`Deposit`, `Investment`, `Disbursement`, `Return`, `Withdrawal`).
- **Funding**: Initialize Paystack checkout (`/wallet/fund/initialize`) and verify payment references (`/wallet/verify/{reference}`).
- **Withdrawals**: Resolve 10-digit NUBAN bank accounts against Paystack (`/wallet/resolve-account`), create transfer recipients, and initiate NGN bank payouts (`/wallet/withdraw`).

### 3.6 Investments & Role Dashboards
- **Investor Investing & Tracking** (`/investments`): Invest from wallet into approved packages (`POST /investments/{package_id}`), view portfolio summary/filtering (`GET /investments`), inspect individual investment details, and track real-time 4-tranche disbursement progress (`GET /investments/{id}/progress`).
- **Investor Dashboard & Discovery** (`/investor/dashboard`, `/investor/cooperatives`): Portfolio KPIs and a paginated directory of verified cooperatives.
- **Cooperative Dashboard & Capital Tracking** (`/dashboard/overview`, `/cooperative/investments`): High-level operational KPIs plus investment summaries, filters, and investor breakdowns per package.

### 3.7 Disbursements & Two-Step Settlement Verification
- **Disbursement Management** (`/disbursements`): Tracks `FL-*` loan codes and `DSB-*` references across `PENDING`, `REVIEWING`, `DISBURSED`, `REJECTED`, `COMPLETED`, and `FAILED`, with tranche progress attribution and summary metrics.
- **Automated Settlement Creation & Dynamic Payback Dates**: When a disbursement transitions to `DISBURSED`:
  - A corresponding `Settlement` (`STL-*`, status `ONGOING`) is automatically created.
  - Expected settlement/payback dates dynamically recalculate from `disbursement_date + package.tenure_months`.
  - Relevant investors and the cooperative receive in-app notifications.
- **Receipt-Verified Settlement Flow** (`/settlements`):
  1. Cooperative reports harvest/repayment return (`PATCH /settlements/{id}/return`) with optional note.
  2. Admin verifies receipt of funds (`PATCH /settlements/{id}/confirm-receipt`) to mark the settlement `SETTLED` or `REJECTED` (with backward-compatible `/status` endpoint).

### 3.8 Trust, Governance, Communications & AI Assistant
- **Complaints & Appeals** (`/complaints`): Structured dispute management (`CMP-YYYY-XXXXXX`) across categories (`PACKAGE`, `INVESTMENT`, `PAYMENT`, `DELIVERY`, `FARMER`, `OTHER`) linked to connected packages, with multi-file evidence uploads, threaded messaging, reviewer assignment, audit actions (`ComplaintAction`), resolution outcomes, and user appeals.
- **In-App Notifications** (`/notifications`): Real-time inbox with unread count badges, entity deep-links, single-item read, and mark-all-read support.
- **Branded Transactional Emails**: Unified CollabFarm green (`#2E7D32`) responsive HTML email system via **Brevo API** covering Welcome (redirecting to `https://collab-farm-zeta.vercel.app/login`), Email OTP Verification, Password Reset, and Support Requests.
- **Support Desk** (`/support`): Authenticated topic list and contact form routed directly to CollabFarm support email with `Reply-To` set to the requester.
- **AI Assistant Chatbot** (`/chat`): Session-aware conversational assistant proxied to the dedicated CollabFarm AI microservice (`https://collab-farm-ai-jymt.onrender.com/chat`) authenticated via `X-Service-Key`, supporting both logged-in and guest users with cold-start-tolerant timeouts.

---

## 4. End-to-End Platform Lifecycle

```mermaid
flowchart LR
    A["1. Registration & Email OTP"] --> B["2. KYC Onboarding (Cloudinary)"]
    B --> C["3. Admin Verification (Investor / Cooperative)"]
    C --> D["4. Cooperative Adds Farmers & Farms"]
    D --> E["5. Admin Verifies Farmers"]
    E --> F["6. Cooperative Creates Package"]
    F --> G["7. Admin Reviews / Proposes Edits"]
    G --> H["8. Investor Funds Wallet (Paystack) & Invests"]
    H --> I["9. 4-Tranche Disbursements"]
    I --> J["10. Auto-Created Settlement"]
    J --> K["11. Cooperative Reports Return"]
    K --> L["12. Admin Confirms Receipt (SETTLED)"]
```

---

## 5. System Architecture & Tech Stack

### Core Stack
- **Backend Framework**: FastAPI (Python, async) served with Uvicorn
- **ORM & Database**: SQLAlchemy 2.0 (async) + `asyncpg` on PostgreSQL (Neon serverless Postgres)
- **Migrations**: Alembic (`app/alembic/versions/` — 28 versioned migrations)
- **Auth & Security**: `fastapi-users`, `PyJWT`, `pwdlib` (Argon2/bcrypt), `itsdangerous`, `slowapi`
- **Validation**: Pydantic v2

### External Service Integrations

| Service | Purpose | Integration Module |
| --- | --- | --- |
| **Neon PostgreSQL** | Primary relational database | `app/db.py` |
| **Paystack** | NGN wallet deposits, NUBAN account lookup, bank transfer withdrawals (`test`/`live` mode) | `app/utils/paystack.py`, `app/services/wallet_service.py` |
| **Cloudinary** | Private KYC document, farmer photo, and complaint evidence uploads | `app/utils/cloudinary.py` |
| **Brevo (SMTP API)** | Branded transactional & support emails | `app/utils/emails.py` |
| **Google OAuth 2.0** | Social login | `app/users.py` |
| **CollabFarm AI Service** | Render-hosted chatbot microservice (`X-Service-Key`) | `app/services/chatbot_service.py` |
| **Vercel Frontends** | Investor, Cooperative, and main web portals | CORS in `app/app.py`, links in `app/utils/emails.py` |

### Core Data Model (13 Tables)
1. **Identity & Profiles**: `users`, `oauth_account`, `individual_profiles`, `group_profiles`, `cooperative_profiles`
2. **Agriculture**: `farmers`, `farms`, `packages`, `package_farmers`
3. **Capital & Ledger**: `wallets`, `transactions`, `investments`, `disbursements`, `settlements`
4. **Operations & Trust**: `complaints`, `complaint_messages`, `complaint_actions`, `notifications`

---

## 6. API Surface Summary

| Module | Prefix | Access Level |
| --- | --- | --- |
| Health | `/health` | Public |
| Authentication | `/auth`, `/auth/google`, `/users` | Public / Authenticated |
| Onboarding & Profiles | `/onboard/profile` | Authenticated |
| Farmers & Farms | `/farmers` | Cooperative (write-gated until approved) |
| Funding Packages | `/packages` | Authenticated (Cooperative write-gated until approved) |
| Investor Dashboard | `/investor` | Approved Investor |
| Investor Wallet | `/wallet` | Approved Investor |
| Investor Investments | `/investments` | Approved Investor |
| Cooperative Dashboard | `/dashboard` | Cooperative |
| Cooperative Investments | `/cooperative/investments` | Cooperative |
| Disbursements | `/disbursements` | Authenticated (Cooperative / Admin) |
| Settlements | `/settlements` | Authenticated (Cooperative / Admin) |
| Admin Reviews | `/admin/cooperatives`, `/admin/investors`, `/admin/farmers`, `/admin/packages` | Admin only |
| Complaints | `/complaints` | Authenticated (role-scoped) |
| Notifications | `/notifications` | Authenticated |
| Support | `/support` | Authenticated |
| AI Chatbot | `/chat` | Public / Optional Auth |

---

## 7. MVP Launch Readiness & Post-MVP Roadmap

### Pre-Launch Hardening Checklist (Observed in Current Codebase)
Before moving from staging/pilot to full production traffic, prioritize these targeted fixes:

1. **Security & Environment Hardening**
   - Disable `debug=True` in `app/app.py` for production and remove the wildcard `"*"` from CORS `origins` (especially with `allow_credentials=True`).
   - Add `https://collab-farm-zeta.vercel.app` explicitly to CORS `origins` in `app/app.py`.
   - Enforce `current_admin_user` on `PATCH /disbursements/{disbursement_id}/status` in `app/routers/disbursement_route.py` (currently allows any active user).
   - Rotate secrets and set production values for `SECRET`, `PAYSTACK_MODE=live`, `FRONTEND_URL`, `BREVO_API_KEY`, `SERVICE_KEY`, and Google OAuth credentials.
2. **Data Integrity & Minor Bug Cleanup**
   - Reconcile `PackageStatus` / `FarmerPackageStatus` enum value mappings in `app/models/package_model.py` (`DISBURSED = "REPAID"`, `COMPLETED = "OVERDUE"`).
   - Fix `PackageFarmer.cooperative_name` in `app/models/package_model.py` to traverse `self.package.cooperative`.
   - Replace hardcoded growth percentages (`12.0`, `18.0`) in `DisbursementService.get_metrics` with period-over-period SQL calculations.
   - Standardize schema management around Alembic migrations rather than relying on `create_db_and_tables()` at startup in production.
3. **Automated Testing**
   - Add integration tests (pytest + httpx `AsyncClient`) covering Auth/OTP, KYC approval gates, Package review negotiation, Wallet funding/investment accounting, and Disbursement → Settlement confirmation.

### Post-MVP Roadmap (Phase 2+)
- **Paystack Webhooks**: Server-to-server webhook verification for deposits and async transfer payout confirmations (eliminating reliance on client-triggered verification).
- **Automated Settlement Distribution**: Automatically credit investor wallets with principal + ROI (and log `Return` transactions) once an admin confirms settlement receipt.
- **Milestone Evidence & Field Inspection**: Require photo/receipt/GPS uploads per tranche (T1–T4) tied directly to the funding plan prerequisites before unlocking the next tranche.
- **Overdue Monitoring & Alerts**: Scheduled background jobs to flag overdue settlements, expiring funding windows, and send email + in-app reminders.
- **Farmer Notifications**: Optional SMS/WhatsApp alerts to farmers upon verification, package inclusion, and fund disbursement.
- **Admin Analytics Dashboard**: Platform-wide GMV, active capital deployed, default/overdue rate, and cooperative performance scorecards.
