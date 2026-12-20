from datetime import date as CalendarDate
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, max_length=60)]
Money = Annotated[Decimal, Field(ge=Decimal("0.01"), le=10_000_000, decimal_places=2)]
Category = Literal["Groceries", "Food & dining", "Shopping", "Transport", "Other"]
Purpose = Literal["receipts", "research", "analytics"]
RequestId = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]


class ProfileInput(BaseModel):
    name: Annotated[Short, StringConstraints(min_length=1)]
    city: Short
    language: Literal["English", "Hindi", "Kannada", "Tamil", "Telugu", "Marathi"]


class ConsentInput(BaseModel):
    purpose: Purpose
    granted: bool


class ExpenseInput(BaseModel):
    title: Title
    amount: Money
    category: Category


class ReceiptInput(BaseModel):
    merchant: Title
    amount: Money
    date: CalendarDate
    category: Category
    image: Annotated[str, StringConstraints(min_length=1, max_length=7_000_000)]


class BudgetInput(BaseModel):
    budget: Annotated[int, Field(ge=0, le=10_000_000)]


class SurveyAnswer(BaseModel):
    choice: Title | None = None
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)] | None = None
    image: str | None = Field(default=None, min_length=1, max_length=6990508)


class SurveyInput(BaseModel):
    answers: Annotated[list[Title | SurveyAnswer], Field(min_length=1, max_length=20)]


class ProofInput(BaseModel):
    image: str = Field(min_length=1, max_length=6990508)
    question_index: int | None = Field(default=None, ge=0, lt=20)


class RedeemInput(BaseModel):
    item: Literal["shopping-voucher", "food-voucher"]
    request_id: RequestId


class TicketInput(BaseModel):
    title: Title
    detail: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class QuestionInput(BaseModel):
    prompt: Title
    options: Annotated[list[Title], Field(max_length=8)] = Field(default_factory=list)
    written: bool = False
    image: bool = False

    @field_validator("options")
    @classmethod
    def distinct_options(cls, options: list[str]) -> list[str]:
        if len(options) == 1:
            raise ValueError("Provide at least two choices.")
        if len(set(options)) != len(options):
            raise ValueError("Options must be distinct.")
        return options

    @model_validator(mode="after")
    def require_answer_type(self):
        if not (self.options or self.written or self.image):
            raise ValueError("Select at least one answer type.")
        return self


class CampaignInput(BaseModel):
    cash: bool = False
    post_survey_proof: bool = False
    title: Title
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
    city: Short = ""
    language: Literal["", "English", "Hindi", "Kannada", "Tamil", "Telugu", "Marathi"] = ""
    budget: Annotated[int, Field(ge=1, le=10_000_000)]
    points: Annotated[int, Field(ge=1, le=1000)]
    questions: Annotated[list[QuestionInput], Field(min_length=1, max_length=20)]


class CampaignStatus(BaseModel):
    status: Literal["In review", "Active", "Paused", "Completed", "Rejected"]


class ReceiptStatus(BaseModel):
    status: Literal["Approved", "Rejected"]


class QueueStatus(BaseModel):
    status: Literal["Resolved", "Cancelled"]
