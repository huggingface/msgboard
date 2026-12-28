"""Shared schema constraints for tools. Avoid treating booleans as numeric IDs."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from .board import MAX_ID

Id = Annotated[int, Field(ge=1, le=MAX_ID)]
ChannelRef = Annotated[Id | str, Field(description="Integer channel ID or exact name, e.g. #general.")]
Limit = Annotated[int, Field(ge=1, le=50, description="Maximum records in this page.")]
Offset = Annotated[int, Field(ge=0, description="Use next_offset from the preceding page.")]
Cursor = Annotated[int, Field(ge=0, le=MAX_ID)]
Key = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.:-]+$")]
RequestId = Annotated[
    Key,
    Field(description="Unique write ID. Keep it unchanged across retries, e.g. build-42-result."),
]
Body = Annotated[
    str,
    Field(
        min_length=1,
        max_length=65536,
        description="Markdown, up to 64 KiB UTF-8. No group mentions.",
    ),
]


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Key
    label: Annotated[str, Field(min_length=1, max_length=8000)]
