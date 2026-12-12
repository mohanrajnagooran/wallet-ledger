"""Settings, read from the environment each time so tests can change them."""
import os


def database_url() -> str:
    return os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/wallet")


def pool_max() -> int:
    return int(os.environ.get("DB_POOL_MAX", "20"))


def app_tz() -> str:
    return os.environ.get("APP_TZ", "Asia/Kolkata")


def withdrawal_fee_paise() -> int:
    """Flat fee per withdrawal, credited to the revenue account. 0 = no fee."""
    return int(os.environ.get("WITHDRAWAL_FEE_PAISE", "0"))


def nightly_at() -> str:
    """Local time (APP_TZ) for the nightly job, HH:MM."""
    return os.environ.get("NIGHTLY_AT", "02:00")


def llm_provider() -> str:
    return os.environ.get("LLM_PROVIDER", "mock")
