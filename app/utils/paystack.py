import json
import os
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional
import httpx
from fastapi import HTTPException, status

PAYSTACK_BASE_URL = "https://api.paystack.co"
BANKS_FILE_PATH = Path(__file__).resolve().parent.parent / "banks.json"


@lru_cache(maxsize=1)
def load_supported_banks() -> list[dict]:
    """Load the static Nigerian bank name -> Paystack bank code mapping."""
    if not BANKS_FILE_PATH.exists():
        return []
    with BANKS_FILE_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def resolve_bank_code(bank_name_or_code: Optional[str]) -> Optional[str]:
    """Resolve a Nigerian bank name (or code) from onboarding into its Paystack bank code."""
    if not bank_name_or_code or not bank_name_or_code.strip():
        return None
    needle = bank_name_or_code.strip().lower()
    banks = load_supported_banks()

    # 1. Direct match on code or exact name
    for bank in banks:
        code = str(bank.get("code", "")).strip()
        name = str(bank.get("name", "")).strip()
        if code.lower() == needle or name.lower() == needle:
            return code

    # 2. Substring / common abbreviation match (e.g. "GTBank", "UBA", "First Bank", "Zenith")
    for bank in banks:
        code = str(bank.get("code", "")).strip()
        name = str(bank.get("name", "")).strip().lower()
        if needle in name or name in needle:
            return code

    return None


def _get_headers() -> Dict[str, str]:
    mode = os.getenv("PAYSTACK_MODE", "test").lower()

    if mode == "live":
        secret_key = os.getenv("PAYSTACK_LIVE_SECRET_KEY") or os.getenv("PAYSTACK_SECRET_KEY", "")
    else:
        secret_key = os.getenv("PAYSTACK_SECRET_KEY") or os.getenv("PAYSTACK_LIVE_SECRET_KEY", "")

    if not secret_key:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Paystack secret key is missing in environment configuration.",
        )

    return {
        "Authorization": f"Bearer {secret_key}",
        "Content-Type": "application/json",
    }


async def resolve_account_number(account_number: str, bank_code: str) -> dict:
    """
    Mock bank account resolution (bypasses Paystack /bank/resolve while using
    a personal/starter Paystack account). Uncomment the live block below once
    upgraded to a Registered Business Paystack account.
    """
    # --- Live Paystack account resolution (commented out for personal Paystack account) ---
    # async with httpx.AsyncClient(timeout=15.0) as client:
    #     response = await client.get(
    #         f"{PAYSTACK_BASE_URL}/bank/resolve",
    #         headers=_get_headers(),
    #         params={"account_number": account_number, "bank_code": bank_code},
    #     )
    #     res_data = response.json()
    #     if not response.is_success or not res_data.get("status"):
    #         detail = res_data.get("message", "Could not resolve bank account details.")
    #         raise HTTPException(
    #             status_code=status.HTTP_400_BAD_REQUEST, detail=detail
    #         )
    #     return res_data["data"]

    return {
        "account_number": account_number,
        "account_name": f"Mock Account ({account_number})",
        "bank_code": bank_code,
    }


async def create_transfer_recipient(
    name: str, account_number: str, bank_code: str
) -> str:
    """Creates a Paystack transfer recipient and returns recipient_code."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            f"{PAYSTACK_BASE_URL}/transferrecipient",
            headers=_get_headers(),
            json={
                "type": "nuban",
                "name": name,
                "account_number": account_number,
                "bank_code": bank_code,
                "currency": "NGN",
            },
        )
        res_data = response.json()
        if not response.is_success or not res_data.get("status"):
            detail = res_data.get("message", "Failed to create transfer recipient.")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=detail
            )
        return res_data["data"]["recipient_code"]


async def initiate_paystack_transfer(
    amount_kobo: int,
    recipient_code: str,
    reason: str = "Investor Wallet Withdrawal",
) -> dict:
    """Triggers an actual bank payout via Paystack balance."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            f"{PAYSTACK_BASE_URL}/transfer",
            headers=_get_headers(),
            json={
                "source": "balance",
                "amount": amount_kobo,
                "recipient": recipient_code,
                "reason": reason,
            },
        )
        res_data = response.json()
        if not response.is_success or not res_data.get("status"):
            detail = res_data.get("message", "Transfer initiation failed.")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=detail
            )
        return res_data["data"]


async def execute_paystack_payout(
    *,
    amount_naira: float,
    account_number: str,
    bank_code: str,
    account_name: Optional[str] = None,
    reason: str = "CollabFarm Cooperative Disbursement",
) -> dict:
    """
    Mock Paystack payout (bypasses resolve_account_number & live transfer APIs
    for personal/starter Paystack accounts). Uncomment the live block below once
    upgraded to a Registered Business Paystack account.
    """
    # --- Live Paystack payout pipeline (commented out for personal Paystack account) ---
    # resolved_account = await resolve_account_number(
    #     account_number=account_number,
    #     bank_code=bank_code,
    # )
    # verified_account_name = resolved_account["account_name"]
    #
    # recipient_code = await create_transfer_recipient(
    #     name=verified_account_name,
    #     account_number=account_number,
    #     bank_code=bank_code,
    # )
    #
    # amount_kobo = int(round(float(amount_naira) * 100))
    # transfer_data = await initiate_paystack_transfer(
    #     amount_kobo=amount_kobo,
    #     recipient_code=recipient_code,
    #     reason=reason,
    # )
    #
    # return {
    #     "verified_account_name": verified_account_name,
    #     "recipient_code": recipient_code,
    #     "transfer_code": transfer_data.get("transfer_code"),
    #     "reference": transfer_data.get("reference") or transfer_data.get("transfer_code"),
    #     "status": transfer_data.get("status", "pending"),
    # }

    mock_transfer_code = f"TRF_MOCK_{uuid.uuid4().hex[:10].upper()}"
    return {
        "verified_account_name": account_name or f"Account {account_number}",
        "recipient_code": f"RCP_MOCK_{account_number}_{bank_code}",
        "transfer_code": mock_transfer_code,
        "reference": mock_transfer_code,
        "status": "success",
    }