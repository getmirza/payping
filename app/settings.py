import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    public_base_url: str = os.getenv("PUBLIC_BASE_URL", "https://getmirza.ir").rstrip(
        "/"
    )
    access_token: str = os.getenv("PAYPING_ACCESS_TOKEN", "")
    api_base_url: str = os.getenv(
        "PAYPING_API_BASE_URL", "https://api.payping.ir"
    ).rstrip("/")
    mongo_uri: str = os.getenv("MONGO_URI", "mongodb://mongo:27017/")
    mongo_database: str = os.getenv("PAYPING_MONGO_DATABASE", "mirza_payping")
    legacy_database_path: str = os.getenv("PAYPING_DB", "/data/payping.sqlite3")
    # A payment with no callback after this many minutes is recorded as
    # expired: it cannot be verified without the callback's paymentRefId, and
    # the bank returns unverified payments to the payer.
    payment_expiry_minutes: int = int(
        os.getenv("PAYPING_PAYMENT_EXPIRY_MINUTES", "120")
    )


settings = Settings()
