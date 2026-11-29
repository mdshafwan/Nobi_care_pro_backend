import os
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "Nobi Care Pro HIS & Agentic AI"
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/nobicare_db"
    JWT_SECRET_KEY: str = "nobi-care-pro-super-secret-jwt-key-local-dev"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440

    MODEL_PATH: str = "ml_artifacts/disease_prediction_model.keras"
    ENCODER_PATH: str = "ml_artifacts/label_encoder.joblib"
    TRAINING_CSV_PATH: str = "ml_artifacts/Training.csv"
    UPLOAD_DIR: str = "./storage/uploads"

    LLM_PROVIDER: str = "groq"
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = "llama-3.3-70b-versatile"
    OPENAI_API_KEY: str = ""
    OLLAMA_BASE_URL: str = "http://localhost:11434/v1"
    OLLAMA_MODEL: str = "llama3.1:latest"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
os.makedirs(settings.UPLOAD_DIR, exist_ok=True)