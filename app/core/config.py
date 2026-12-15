# app/core/config.py
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    DATABASE_URL: str
    SECRET_KEY: str
    DEBUG: bool = False
    GOOGLE_API_KEY: str
    WHATSAPP_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_VERIFY_TOKEN: str = ""
    # Meta app secret. Without it the webhook rejects every message.
    WHATSAPP_APP_SECRET: str = ""
    # The farmer portal endpoints have no login: anyone who knows a phone number
    # can use them. Keep this off wherever the API can be reached by others.
    FARMER_PORTAL_ENABLED: bool = False
    # Redis — used for Celery broker AND agent conversation history
    # Default matches docker-compose; override in .env for production
    REDIS_URL: str = "redis://localhost:6379/0"

    class Config:
        env_file = ".env"
        extra = "ignore"  # optional safety

settings = Settings()