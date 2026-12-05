from typing import Literal

from pydantic import BaseModel, Field

from src.db.models import Visibility


class PasteCreateModel(BaseModel, extra="forbid"):
    title: str | None = None
    content: str = Field(min_length=1, max_length=512_000)
    language: str | None = None
    visibility: Visibility = Visibility.unlisted
    burn_after_reading: bool = False
    expires_in: Literal["1h", "1d", "1w", "never"] = "never"


class PasteUpdateModel(BaseModel, extra="forbid"):
    title: str | None = None
    content: str = Field(min_length=1, max_length=512_000)
    language: str | None = None


class RevisionVisibilityModel(BaseModel, extra="forbid"):
    is_public: bool
