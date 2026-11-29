"""Validated per-account AI limits; independent of order/delivery settings."""
from pydantic import BaseModel, Field, ConfigDict

class AIProtectionSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool = True
    buyer_per_minute: int = Field(default=6, ge=1, le=120)
    buyer_per_hour: int = Field(default=40, ge=1, le=2000)
    buyer_per_day: int = Field(default=100, ge=1, le=10000)
    account_per_minute: int = Field(default=30, ge=1, le=1000)
    account_per_day: int = Field(default=600, ge=1, le=100000)
    daily_token_budget: int = Field(default=1000000, ge=10000, le=100000000)
    max_concurrency: int = Field(default=4, ge=1, le=32)
    buyer_concurrency: int = Field(default=2, ge=1, le=8)
    duplicate_seconds: int = Field(default=90, ge=1, le=3600)
    max_message_chars: int = Field(default=1500, ge=100, le=10000)
    max_history_chars: int = Field(default=6000, ge=0, le=30000)
    max_input_chars: int = Field(default=16000, ge=2000, le=60000)
    max_output_tokens: int = Field(default=2048, ge=128, le=8192)
    request_timeout_seconds: int = Field(default=90, ge=10, le=120)


def protection_settings(value=None):
    return AIProtectionSettings.model_validate(value or {}).model_dump()
