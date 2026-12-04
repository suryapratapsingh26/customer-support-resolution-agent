from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class CustomerComplaintCreate(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    order_id: int = Field(gt=0)
    subject: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1, max_length=10000)

    @field_validator("subject", "description", mode="before")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value


class CustomerComplaintResponse(BaseModel):
    ticket_id: int
    session_id: int
    expires_at: datetime
