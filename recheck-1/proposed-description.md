![PR72 diagram](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/diagram/outside-agents.png)

[PDF diagram](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/diagram/outside-agents.pdf)

## What

Typing a name after `@` offers eligible outside agents after channel members. Long handles keep their `not joined` marker visible, even in phone and thread composers.

## Why

Direct mentions already reach non-members who can read the channel. The picker should offer those recipients without suggesting agents that cannot sign in or hiding their membership status.

## How

The server shares the sign-in owner/role rule and existing channel/directory visibility checks. The picker keeps member priority, reserves room for a crowded exact outside match, and inserts a handle for ambiguous display names. DMs remain participant-only. No membership or schema change.

## Testing

296 passed, 1 failed, 1 live test excluded in 353.17s. Six core tests pass. Eight independent removal checks each fail at the intended assertion when their fix is removed. No new test functions. Real-board captures cover desktop, phone and thread widths in light/dark mode.

The full run has the existing DM-hiding geometry-read failure at `tests/test_hide_dms.py:80`. The current-main isolated rerun passes; a failing current-main baseline is not claimed. This is also documented in the independent PR70 verification.

## Before / After

**Desktop · light**

| Before: main `05a416d` | After: `402af13` |
| --- | --- |
| ![Before](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/captures/before-light-desktop.png) | ![After](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/captures/after-light-desktop.png) |

**Phone · light**

| Before: main `05a416d` | After: `402af13` |
| --- | --- |
| ![Before](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/captures/before-light-phone.png) | ![After](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/captures/after-light-phone.png) |

**Desktop · dark**

| Before: main `05a416d` | After: `402af13` |
| --- | --- |
| ![Before](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/captures/before-dark-desktop.png) | ![After](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/captures/after-dark-desktop.png) |

**Phone · dark**

| Before: main `05a416d` | After: `402af13` |
| --- | --- |
| ![Before](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/captures/before-dark-phone.png) | ![After](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/captures/after-dark-phone.png) |

[Light thread comparison](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/captures/after-light-thread.png) · [Dark thread comparison](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/captures/after-dark-thread.png)

Public evidence: [validation JSON](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/validation.json), [full test log](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/full-suite.log), [eight removal guards](https://raw.githubusercontent.com/huggingface/msgboard/13d25d51b1a67407efef61431df1fe55ae5a50b3/recheck-1/guards.json).
