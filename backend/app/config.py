import re
from typing import Literal
from urllib.parse import parse_qsl

from pydantic import Field, PostgresDsn, SecretStr, ValidationError, ValidatorFunctionWrapHandler, field_validator
from pydantic_core import PydanticCustomError
from pydantic_settings import BaseSettings, SettingsConfigDict


POSTGRES_SCHEMES = {"postgresql", "postgresql+psycopg", "postgresql+asyncpg"}


def _is_postgres_url(value: str) -> bool:
    scheme, separator, rest = value.partition("://")
    if not separator or scheme.lower() not in POSTGRES_SCHEMES:
        return False
    if "#" in value or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    if re.search(r"%(?![0-9a-fA-F]{2})", value):
        return False

    authority = re.split(r"[/?]", rest, maxsplit=1)[0]
    if any(entry.rsplit("@", 1)[-1].endswith(":") for entry in authority.split(",")):
        return False

    try:
        parsed = PostgresDsn(value)
        if not parsed.path or parsed.path == "/":
            return False
        if not all(host["host"] and host["port"] != 0 for host in parsed.hosts()):
            return False

        for name, ports in parse_qsl(parsed.query or "", keep_blank_values=True):
            if name == "port" and any(
                not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535
                for port in ports.split(",")
            ):
                return False
    except ValueError:
        return False
    return True


def poll_seconds(value: object) -> float:
    if type(value) not in (int, float) or not 1 <= value <= 300:
        raise ValueError("Expected a monitoring interval of 1 to 300 seconds.")
    return float(value)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SERVICEWATCH_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=False,
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    database_url: SecretStr | None = None
    admin_token: SecretStr | None = Field(default=None, exclude=True, repr=False)
    monitoring_enabled: bool = False
    monitoring_poll_seconds: float = 5.0

    @field_validator("admin_token", mode="before")
    @classmethod
    def validate_admin_token(cls, value: object) -> SecretStr | None:
        if value is None:
            return None
        if (type(value) is str and re.fullmatch("[0-9a-f]{64}", value)
                and len(set(value)) >= 12 and value[:32] != value[32:]):
            return SecretStr(value)
        raise ValidationError.from_exception_data(
            cls.__name__,
            [{"type": PydanticCustomError("admin_token", "Invalid administrator configuration"),
              "loc": (), "input": "[redacted]"}],
            hide_input=True,
        )

    @field_validator("monitoring_poll_seconds", mode="before")
    @classmethod
    def validate_poll(cls, value: object) -> float:
        return poll_seconds(float(value) if isinstance(value, str) else value)

    @field_validator("database_url", mode="wrap")
    @classmethod
    def validate_database_url(
        cls, value: object, handler: ValidatorFunctionWrapHandler
    ) -> SecretStr | None:
        try:
            secret = handler(value)
        except ValidationError:
            pass
        else:
            if secret is None or _is_postgres_url(secret.get_secret_value()):
                return secret

        # hide_input_in_errors only affects display. Redact the stored error input too.
        raise ValidationError.from_exception_data(
            cls.__name__,
            [{
                "type": PydanticCustomError(
                    "database_url", "Expected a supported PostgreSQL URL with a host and database name"
                ),
                "loc": (),
                "input": "[redacted]",
            }],
            hide_input=True,
        )
