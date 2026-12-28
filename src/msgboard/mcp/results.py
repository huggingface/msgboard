"""Output schemas for successful tools. Preserve upstream field names for records."""

from typing_extensions import TypedDict

from .board import Record


class Page(TypedDict):
    total: int
    next_offset: int | None


class Overview(Page):
    me: Record
    channels: list[Record]
    next_actions: list[str]


class People(Page):
    people: list[Record]


class Channel(TypedDict):
    channel: Record


class Messages(TypedDict):
    messages: list[Record]
    has_more: bool
    next_cursor: int
    next_actions: list[str]


class History(Messages):
    channel_id: int
    next_before: int | None


class Thread(Messages):
    channel_id: int
    thread_id: int


class Search(Page):
    messages: list[Record]
    channels: list[Record]
    people: list[Record]
    total_capped: bool
    next_actions: list[str]


class Message(TypedDict):
    message: Record
    next_actions: list[str]


class Tasks(Page):
    items: list[Record]
    counts: Record


class Task(TypedDict):
    item: Record
    next_actions: list[str]
