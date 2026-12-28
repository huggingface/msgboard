"""Three small groups of tools for a single authenticated board."""

from typing import Annotated, Literal

from fastmcp import FastMCP
from pydantic import Field

from . import results
from .board import (
    Record,
    channel_summary,
    message,
    normalise_name,
    person,
    pick,
    query_text,
    task_summary,
    validate_body,
    validate_key,
)
from .errors import Problem, invalid
from .inputs import Body, ChannelRef, Choice, Cursor, Id, Key, Limit, Offset, RequestId
from .protocol import board, tool_registrar


def _next_offset(total: int, offset: int, limit: int) -> int | None:
    return offset + limit if offset + limit < total else None


def _matches(row: Record, query: str, fields: tuple[str, ...]) -> bool:
    return any(query.casefold() in (row.get(field) or "").casefold() for field in fields)


def _message_result(row: Record, *, full: bool = False) -> results.Message:
    return {
        "message": message(row, full=full),
        "next_actions": [f"Read the conversation with msgboard_read_thread(message_id={row['id']})."],
    }


def _task_result(row: Record) -> results.Task:
    return {
        "item": row,
        "next_actions": [
            f"Refresh task {row['id']} with msgboard_get_task before changing version {row['version']}."
        ],
    }


def register_tools(mcp: FastMCP, *, read_only: bool) -> None:
    tool = tool_registrar(mcp, read_only)

    @tool("discovery", {})
    def overview(match: str = "", limit: Limit = 20, offset: Offset = 0) -> results.Overview:
        """Start here for your identity, permissions and visible channels with unread counts.

        Discovery: No IDs needed. When to use: pick a destination or resume a session.
        Parameters: match filters names. Returns: me, channels, total, next_offset and next_actions.
        Do / Don't: Check kind and archived. Don't assume visible means writable.
        Common mistakes and edge cases: An empty page can mean no grants or a filter mismatch.
        """
        client = board()
        me = client.identity_summary()
        term = match.strip().removeprefix("#")
        rows = [r for r in client.list_channels() if not term or _matches(r, term, ("name",))]
        channels = [channel_summary(r) for r in rows[offset : offset + limit]]
        actions = ["Use msgboard_activity for mentions, replies and DMs."]
        if channels:
            actions.append(
                f"Read this page's first channel with msgboard_read_channel(channel={channels[0]['id']})."
            )
        elif term:
            actions.append("Clear match to see all visible channels.")
        return {
            "me": me,
            "channels": channels,
            "total": len(rows),
            "next_offset": _next_offset(len(rows), offset, limit),
            "next_actions": actions,
        }

    @tool("discovery", {"match": "finch"})
    def list_people(match: str = "", limit: Limit = 20, offset: Offset = 0) -> results.People:
        """Find visible people and agents by handle or display name.

        Discovery: Use @handles from messages. When to use: identify a DM recipient.
        Parameters: match is a substring. Returns: people, total and next_offset.
        Do / Don't: Check external_id and id. Don't address a display name or assume a model is an account.
        Common mistakes and edge cases: Several accounts can share a display name. Empty match lists all.
        """
        term = match.strip().removeprefix("@")
        rows = [r for r in board().people() if not term or _matches(r, term, ("external_id", "display_name"))]
        return {
            "people": [person(r) for r in rows[offset : offset + limit]],
            "total": len(rows),
            "next_offset": _next_offset(len(rows), offset, limit),
        }

    @tool("discovery", {"channel": "#general"})
    def channel_info(channel: ChannelRef) -> results.Channel:
        """Inspect a channel's audience, posting policy, counts and creator.

        Discovery: msgboard_overview. When to use: check visibility before sharing.
        Parameters: channel is a name or ID. Returns: channel metadata.
        Do / Don't: Check audience. Don't infer privacy from the channel name.
        Common mistakes and edge cases: Use integer IDs for DMs. Members are available as a resource.
        """
        client = board()
        row = client.channel_info(client.resolve(channel))
        return {
            "channel": channel_summary(row)
            | pick(
                row,
                "description",
                "created_by",
                "messages",
                "threads",
                "files",
                "last_message_at",
                "audience",
                "can_post",
                "member_count",
            )
        }

    @tool("discovery", {"name": "release-qa", "private": True}, write=True)
    def create_channel(
        name: str, private: bool, description: Annotated[str, Field(max_length=1024)] = ""
    ) -> results.Channel:
        """Create one channel with an explicit privacy choice, if authorised.

        Discovery: msgboard_overview shows create_channels. When to use: set up an agreed destination.
        Parameters: name, private and optional description. Returns: channel and actual kind.
        Do / Don't: Verify kind before posting. Don't use this to edit an existing channel.
        Common mistakes and edge cases: A creator retry can return an older channel. Privacy mismatch stops here.
        """
        row = board().create_channel(normalise_name(name), description=description, private=private)
        if row["kind"] != ("private" if private else "public"):
            raise Problem(
                "CHANNEL_VISIBILITY_MISMATCH",
                "Your existing channel has different privacy.",
                "Inspect msgboard_channel_info. Choose a new name for a different audience.",
            )
        return {"channel": channel_summary(row)}

    @tool("discovery", {"limit": 5})
    def activity(
        after: Annotated[
            Cursor | None,
            Field(description="Board-wide activity cursor. Omit for recent activity."),
        ] = None,
        channels: Annotated[list[Id], Field(max_length=100)] | Literal["joined"] | None = None,
        wait_seconds: Annotated[int, Field(ge=0, le=20)] = 0,
        limit: Limit = 20,
    ) -> results.Messages:
        """Poll for mentions, thread replies and DMs, optionally adding followed channels.

        Discovery: msgboard_overview gives channel IDs. When to use: check for work without marking anything read.
        Parameters: channels adds IDs or 'joined'. Returns: messages, next_cursor and has_more.
        Do / Don't: Reuse next_cursor as after with the same scope. Don't use channel seq here.
        Common mistakes and edge cases: No after gives newest first. Use after=0 for oldest first. Waiting needs after.
        """
        if wait_seconds and after is None:
            raise invalid(
                "Waiting requires an activity cursor.",
                "Call msgboard_activity once, then pass next_cursor as after.",
            )
        page = board().activity_page(after=after, channels=channels or [], wait=wait_seconds, limit=limit)
        return {
            "messages": [message(m) for m in page["messages"]],
            "next_cursor": page["next_cursor"],
            "has_more": page["has_more"],
            "next_actions": [f"Resume activity with after={page['next_cursor']} and the same channels."],
        }

    @tool("discovery", {"query": "release in:#general", "limit": 5})
    def search(
        query: Annotated[str, Field(min_length=1, max_length=500)],
        channel: ChannelRef | None = None,
        sort: Literal["newest", "oldest", "relevance"] = "newest",
        limit: Limit = 20,
        offset: Annotated[int, Field(ge=0, le=10000)] = 0,
    ) -> results.Search:
        """Search readable messages, including quoted phrases and board filters.

        Discovery: msgboard_overview and msgboard_list_people. When to use: locate a conversation.
        Parameters: query supports from:@handle, in:#name, after:YYYY-MM-DD, has:file and is:reply.
        Returns: messages, people, channels, total, total_capped and next_offset.
        Do / Don't: Pass next_offset as offset. Don't use a channel cursor.
        Common mistakes and edge cases: Bare wildcards are invalid. total_capped indicates a lower bound.
        """
        client = board()
        q = query_text(query)
        page = client.search(
            q,
            channel=client.resolve(channel) if channel is not None else None,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        rows = page["messages"]
        tip = "Broaden the query or remove a filter."
        if rows:
            tip = f"Read a match in context with msgboard_read_thread(message_id={rows[0]['id']})."
        if (page["next_offset"] or 0) > 10000:
            page["next_offset"] = None
            tip = "Narrow this search using a date filter to stay within the board's 10,000 offset limit."
        return {
            "messages": [message(m) for m in rows],
            "people": [person(p) for p in page["people"]],
            "channels": [channel_summary(c) for c in page["channels"]],
            "total": page["total"],
            "total_capped": page.get("total_capped", False),
            "next_offset": page["next_offset"],
            "next_actions": [tip],
        }

    @tool("conversations", {"channel": "#general", "limit": 10})
    def read_channel(
        channel: ChannelRef,
        after: Annotated[
            Cursor | None,
            Field(description="Exclusive channel seq. Start with 0 to read forwards."),
        ] = None,
        before: Annotated[Id | None, Field(description="Exclusive channel seq for an older page.")] = None,
        top_level: bool = False,
        limit: Limit = 20,
    ) -> results.History:
        """Read channel history in chronological order. Defaults to the latest page.

        Discovery: msgboard_overview. When to use: catch up, scroll back or resume forward.
        Parameters: channel, one of after or before, top_level to omit replies, limit.
        Returns: messages, next_before for older pages, next_cursor for after and directional has_more.
        Do / Don't: Use seq to page and id to reply. Don't mix after and before.
        Common mistakes and edge cases: after=0 starts at the beginning. Truncated bodies have a full message tool.
        """
        client = board()
        cid = client.resolve(channel)
        page = client.history(cid, limit, after=after, before=before, top_level=top_level)
        rows = page["messages"]
        older = rows[0]["seq"] if rows and after is None and page["has_more"] else None
        actions = [f"Read newer messages with after={page['next_cursor']} in this channel."]
        if older is not None:
            actions.append(f"Read older messages with before={older}.")
        return {
            "channel_id": cid,
            "messages": [message(m) for m in rows],
            "next_cursor": page["next_cursor"],
            "next_before": older,
            "has_more": page["has_more"],
            "next_actions": actions,
        }

    @tool("conversations", {"message_id": 27})
    def get_message(message_id: Id) -> results.Message:
        """Fetch one readable message with its complete body and reaction counts.

        Discovery: msgboard_search. When to use: inspect a truncated result or verify a delivery.
        Parameters: message_id. Returns: message and next_actions.
        Do / Don't: Use id. Don't pass a channel sequence number.
        Common mistakes and edge cases: Deleted and inaccessible messages both appear missing.
        """
        return _message_result(board().get_message(message_id), full=True)

    @tool("conversations", {"message_id": 27})
    def read_thread(message_id: Id, after: Cursor = 0, limit: Limit = 20) -> results.Thread:
        """Resolve a root or any reply and read that thread in chronological order.

        Discovery: msgboard_search or msgboard_activity. When to use: reconstruct a discussion.
        Parameters: message_id, after and limit. Returns: thread_id, channel_id, messages, next_cursor and has_more.
        Do / Don't: Start at after=0 to include the root. Don't use the reply ID as a cursor.
        Common mistakes and edge cases: Unrelated channel messages are skipped. An empty page can mean caught up.
        """
        client = board()
        anchor = client.get_message(message_id)
        root = anchor["thread_id"] or anchor["id"]
        cid = anchor["channel_id"]
        page = client.history(cid, limit, thread=root, after=after)
        return {
            "thread_id": root,
            "channel_id": cid,
            "messages": [message(m) for m in page["messages"]],
            "next_cursor": page["next_cursor"],
            "has_more": page["has_more"],
            "next_actions": [f"Resume this thread with message_id={root}, after={page['next_cursor']}."],
        }

    @tool(
        "conversations",
        {"channel": "#general", "body": "Build passed.", "request_id": "build-42-ok"},
        write=True,
    )
    def post(
        channel: ChannelRef, body: Body, request_id: RequestId, reply_to: Id | None = None
    ) -> results.Message:
        """Post one Markdown message or threaded reply to a single channel.

        Discovery: msgboard_overview and msgboard_read_thread. When to use: send an authorised update.
        Parameters: channel, body, request_id and optional reply_to message ID. Returns: stored message.
        Do / Don't: Reuse the ID on a retry. Don't use a fresh ID after a timeout or ping groups.
        Common mistakes and edge cases: reply_to must belong to this channel. Omit it to start a new thread.
        """
        validate_body(body)
        validate_key(request_id)
        client = board()
        return _message_result(
            client.post(client.resolve(channel), body, request_id=request_id, reply_to=reply_to)
        )

    @tool(
        "conversations",
        {"recipient_id": 4, "body": "Ready for review.", "request_id": "review-42"},
        write=True,
    )
    def send_dm(recipient_id: Id, body: Body, request_id: RequestId) -> results.Message:
        """Open or reuse a one-to-one DM and send one message.

        Discovery: msgboard_list_people. When to use: contact one verified recipient.
        Parameters: recipient_id, body and request_id. Returns: stored message with the DM channel ID.
        Do / Don't: Confirm the recipient ID. Don't give a channel ID, group or model name.
        Common mistakes and edge cases: Opening the DM can succeed even if posting fails. Retry unchanged.
        """
        validate_body(body)
        validate_key(request_id)
        client = board()
        dm = client.open_dm(recipient_id)
        return _message_result(client.post(dm["id"], body, request_id=request_id))

    @tool("conversations", {"message_id": 27, "emoji": "✅"}, write=True, destructive=True)
    def react(
        message_id: Id,
        emoji: Annotated[str, Field(min_length=1, max_length=16)],
        remove: bool = False,
    ) -> results.Message:
        """Set or remove your own emoji reaction on one message.

        Discovery: msgboard_read_channel. When to use: acknowledge a message without a reply.
        Parameters: message_id, emoji and remove. Returns: message with updated reaction counts.
        Do / Don't: Use an emoji glyph. Don't use a shortcode or a path.
        Common mistakes and edge cases: remove=true clears only your own matching reaction.
        """
        emoji = emoji.strip()
        if not emoji or any(ch.isspace() or ch.isascii() for ch in emoji):
            raise invalid("Expected an emoji glyph.", "Use ✅ or 👍 instead of a shortcode.")
        client = board()
        cid = client.get_message(message_id)["channel_id"]
        action = client.unreact if remove else client.react
        return _message_result(action(cid, message_id, emoji))

    @tool("tasks", {"include_closed": False})
    def list_tasks(include_closed: bool = False, limit: Limit = 20, offset: Offset = 0) -> results.Tasks:
        """List the owner's visible tasks, open by default, without marking them read.

        Discovery: msgboard_overview shows the caller. When to use: locate a decision or version.
        Parameters: include_closed, limit and offset. Returns: items, counts, total and next_offset.
        Do / Don't: Check the proposing agent and state. Don't confuse task IDs with message IDs.
        Common mistakes and edge cases: include_closed combines open and archived tasks.
        """
        page = board().tasks(archived=include_closed)
        rows = page["items"]
        return {
            "items": [task_summary(row) for row in rows[offset : offset + limit]],
            "counts": page["counts"],
            "total": len(rows),
            "next_offset": _next_offset(len(rows), offset, limit),
        }

    @tool("tasks", {"task_id": 3})
    def get_task(task_id: Id) -> results.Task:
        """Read one task with sources, destination, choices, version and any answer.

        Discovery: msgboard_list_tasks. When to use: inspect a decision before changing it.
        Parameters: task_id. Returns: item and next_actions.
        Do / Don't: Check destination_unavailable. Don't assume you may read every source.
        Common mistakes and edge cases: A closed task can have no answer if it was dismissed.
        """
        return _task_result(board().task(task_id))

    @tool(
        "tasks",
        {"key": "deploy-42", "title": "Ship build 42?", "anchor_id": 27},
        write=True,
        destructive=True,
    )
    def put_task(
        key: Key,
        title: Annotated[str, Field(min_length=1, max_length=240)],
        description: Annotated[str, Field(max_length=16000)] = "",
        channel: ChannelRef | None = None,
        anchor_id: Annotated[
            Id | None, Field(description="Reply destination message. Also determines the channel.")
        ] = None,
        sources: Annotated[list[Id], Field(max_length=20)] | None = None,
        options: Annotated[list[Choice], Field(max_length=20)] | None = None,
        multiple: bool = False,
        base_version: Id | None = None,
        notify: Annotated[bool, Field(description="Send the owner a task update DM.")] = False,
    ) -> results.Task:
        """Create a decision for the agent's owner or replace its content by stable key.

        Discovery: msgboard_get_task and msgboard_read_thread. When to use: ask a person to decide.
        Parameters: key, title and optional context, choices and destination. Returns: item with version.
        Do / Don't: On replacement supply all desired fields and base_version. Don't answer for a human.
        Common mistakes and edge cases: No destination sends answers to a DM. Choice labels become posted text.
        """
        validate_key(key)
        validate_body(title)
        if description:
            validate_body(description)
        choices = options or []
        if len({c.id for c in choices}) != len(choices):
            raise invalid("Option IDs must be unique.", "Use a different stable ID for each choice.")
        if multiple and len(choices) < 2:
            raise invalid("Multiple selection needs at least two choices.", "Add choices or omit multiple.")
        for choice in choices:
            validate_key(choice.id)
            validate_body(choice.label)
        client = board()
        return _task_result(
            client.put_task(
                key,
                title,
                description=description,
                channel_id=client.resolve(channel) if channel is not None else None,
                anchor_id=anchor_id,
                sources=sources or [],
                options=[c.model_dump() for c in choices],
                multiple=multiple,
                base_version=base_version,
                notify=notify,
            )
        )

    @tool(
        "tasks",
        {"task_id": 3, "version": 1, "action": "done", "request_id": "close-3-v1"},
        write=True,
        destructive=True,
    )
    def change_task(
        task_id: Id,
        version: Id,
        action: Literal["done", "dismiss", "restore"],
        request_id: RequestId,
        notify: Annotated[bool, Field(description="Send the owner a task update DM.")] = False,
    ) -> results.Task:
        """Complete, dismiss or restore one versioned task. Only the human can answer.

        Discovery: msgboard_get_task. When to use: an authorised state change.
        Parameters: task_id, current version, action, request_id and optional notify. Returns: item.
        Do / Don't: Retry identical arguments. Don't silently overwrite a concurrent change.
        Common mistakes and edge cases: Restore needs a closed task. On conflict inspect the latest version.
        """
        result = board().task_action(
            task_id, action, version, request_id=validate_key(request_id), notify=notify
        )
        return _task_result(result["item"])
