from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SOAR_", env_file=".env")

    database_url: str = Field(
        default="postgresql+psycopg://soar:soar@localhost:5432/soar"
    )
    log_level: str = Field(default="INFO")
    soar_base_url: str = Field(default="https://beta.soar.earth")
    playwright_profile_dir: str = Field(default=".soar-playwright-profile")
    data_dir: str = Field(default="data")
    headless: bool = Field(default=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
