from datetime import time
from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import EmailStr, Field, SecretStr, StringConstraints, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(min_length=1, repr=False)


@lru_cache
def get_settings() -> Settings:
    return Settings()


class AuthSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    jwt_secret: SecretStr = Field(min_length=32, repr=False)
    access_token_expire_minutes: int = Field(default=30, ge=1, le=1440)
    jwt_issuer: str = Field(default="rps-auth-service", min_length=1)
    jwt_audience: str = Field(default="rps-api", min_length=1)

    @field_validator("jwt_secret")
    @classmethod
    def reject_blank_secret(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("JWT_SECRET must not be blank")
        return value


@lru_cache
def get_auth_settings() -> AuthSettings:
    return AuthSettings()


class SMTPTLSMode(StrEnum):
    NONE = "none"
    STARTTLS = "starttls"
    SSL = "ssl"


class SMTPSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SMTP_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    host: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    from_address: EmailStr | None = Field(default=None, validation_alias="SMTP_FROM")
    tls_mode: SMTPTLSMode = SMTPTLSMode.STARTTLS
    username: SecretStr | None = Field(default=None, repr=False)
    password: SecretStr | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def validate_smtp(self) -> Self:
        connection_fields = (self.host, self.port, self.from_address)
        if not any((*connection_fields, self.username, self.password)):
            return self
        if not all(connection_fields):
            raise ValueError("SMTP host, port and sender address must be configured together")
        if (self.username is None) != (self.password is None):
            raise ValueError("SMTP authentication requires both credentials")
        if self.username is not None and self.tls_mode == SMTPTLSMode.NONE:
            raise ValueError("SMTP authentication requires TLS")
        return self


class BookingScheduleSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BOOKING_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    timezone: str = "Europe/Moscow"
    opens_at: time = time(9)
    closes_at: time = time(18)
    slot_step_minutes: int = Field(default=30, gt=0, le=1440)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise ValueError("An IANA timezone is required") from error
        return value

    @field_validator("opens_at", "closes_at")
    @classmethod
    def validate_schedule_time(cls, value: time) -> time:
        if value.tzinfo is not None or value.second or value.microsecond:
            raise ValueError("Use a local time with minute precision")
        return value

    @model_validator(mode="after")
    def validate_working_hours(self) -> Self:
        if self.opens_at >= self.closes_at:
            raise ValueError("Opening time must be earlier than closing time")
        return self


@lru_cache
def get_booking_schedule() -> BookingScheduleSettings:
    return BookingScheduleSettings()
