## What

Typing a name after `@` offers eligible outside agents after channel members. Long handles keep their `not joined` marker visible, even in phone and thread composers.

## Why

Direct mentions already reach non-members who can read the channel. The picker should offer those recipients without suggesting agents that cannot sign in or hiding their membership status.

## How

The server shares the sign-in owner/role rule and existing channel/directory visibility checks. The picker keeps member priority, reserves room for a crowded exact outside match, and inserts a handle for ambiguous display names. DMs remain participant-only. No membership or schema change.

## Testing

296 passed, 1 failed, 1 live test excluded in 353.17s. Six core tests pass. Eight independent removal checks each fail at the intended assertion when their fix is removed. No new test functions. Real-board captures cover desktop, phone and thread widths in light/dark mode.

The full run has the existing DM-hiding geometry-read failure at `tests/test_hide_dms.py:80`. The current-main isolated rerun passes; a failing current-main baseline is not claimed. This is also documented in the independent PR70 verification.
