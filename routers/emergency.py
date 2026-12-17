from fastapi import APIRouter, Depends, HTTPException, status
import asyncpg

from database import get_db
from middleware.auth import require_subject_feature
from models.emergency import EmergencyIn, EmergencyOut
from services.emergency_service import process_emergency

router = APIRouter(prefix="/api/v1", tags=["emergency"])


@router.post("/emergency", response_model=EmergencyOut)
async def emergency(
    body: EmergencyIn,
    user: dict = Depends(require_subject_feature),
    db: asyncpg.Connection = Depends(get_db),
):
    if not body.to_guardians and not body.to_contact:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="받을 사람이 없습니다")
    result = await process_emergency(
        db,
        user["user_id"],
        body.device_id,
        location=body.location,
        message=body.message,
        to_guardians=body.to_guardians,
        to_contact=body.to_contact,
    )
    return EmergencyOut(**result)
