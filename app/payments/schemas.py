from pydantic import AnyHttpUrl, BaseModel, Field


class PaymentInput(BaseModel):
    amount: int = Field(gt=0, description="Amount in toman, as required by PayPing v3.")
    callback_url: AnyHttpUrl
    description: str = Field(default="Mirza", max_length=500)
    payer_identity: str | None = Field(default=None, max_length=200)
    payer_name: str | None = Field(default=None, max_length=200)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=255)


class PaymentVerification(BaseModel):
    amount: int = Field(gt=0)
