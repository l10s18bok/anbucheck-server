from fastapi import APIRouter, Depends
import asyncpg

from database import get_db
from middleware.auth import require_subject_feature
from models.location_share import LocationShareIn, LocationShareOut
from services.location_share_service import process_location_share

router = APIRouter(prefix="/api/v1", tags=["location-share"])


@router.post("/location-share", response_model=LocationShareOut)
async def location_share(
    body: LocationShareIn,
    user: dict = Depends(require_subject_feature),
    db: asyncpg.Connection = Depends(get_db),
):
    result = await process_location_share(
        db, user["user_id"], body.device_id, body.location,
    )
    return LocationShareOut(**result)
