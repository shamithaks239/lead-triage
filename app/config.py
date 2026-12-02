from pydantic_settings import BaseSettings, SettingsConfigDict
class Settings(BaseSettings):
    # Values are read from the .env file automatically
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    database_url: str = "sqlite:///./leads.db"
    # Pipeline tuning knobs (easy to explain in DECISIONS.md)
    llm_timeout_seconds: int = 20
    llm_max_retries: int = 2
    http_timeout_seconds: int = 5
    csv_max_rows: int = 100
    csv_concurrency: int = 3          # how many leads processed at once
    max_raw_text_chars: int = 5000    # reject giant inputs
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
settings = Settings()