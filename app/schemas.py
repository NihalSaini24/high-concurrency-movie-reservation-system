import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models import BookingStatus, SeatStatus


class MovieIn(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    duration_minutes: int = Field(gt=0)


class MovieOut(MovieIn):
    model_config = ConfigDict(from_attributes=True)
    id: int


class ScreenIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    rows: int = Field(gt=0, le=26, description="Rows are labelled A, B, C, ...")
    seats_per_row: int = Field(gt=0, le=100)


class ScreenOut(BaseModel):
    id: int
    name: str
    seat_count: int


class ShowIn(BaseModel):
    movie_id: int
    screen_id: int
    starts_at: datetime
    price_cents: int = Field(ge=0)


class ShowOut(ShowIn):
    model_config = ConfigDict(from_attributes=True)
    id: int


class SeatOut(BaseModel):
    seat_id: int
    row: str
    number: int
    status: SeatStatus
    available: bool


class HoldRequest(BaseModel):
    seat_ids: list[int] = Field(min_length=1)


class BookingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    show_id: int
    user_id: str
    seat_ids: list[int]
    status: BookingStatus
    total_cents: int
    expires_at: datetime
    created_at: datetime | None = None
    seat_labels: list[str] = []


class ShowListing(BaseModel):
    id: int
    movie_id: int
    movie_title: str
    duration_minutes: int
    screen_id: int
    screen_name: str
    starts_at: datetime
    price_cents: int
    seats_total: int
    seats_available: int
