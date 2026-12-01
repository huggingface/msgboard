1. **Owner eligibility:** `mention_candidates` and `authenticate` share `_owner_allows_role`. Disabled owners, member owners demoted to viewer, and admin owners demoted below the role required by their admin/reader agents no longer yield suggestions. Reactivation/restored roles return the candidates.
2. **Long handles:** `not joined` is a separate non-shrinking element. Only the handle is ellipsized. Phone and thread assertions measure the label inside the actual text area.
3. **Ordering guards:** a Zulu-named API member and a Zulu browser member now sort alphabetically after the outsider; removing either membership sort separately fails.
4. **Crowded exact match:** exact matches rank higher within their membership tier, and an exact outside match gets a reserved last row when members fill the list. Members remain first as Leandro explicitly requested in msg5803; the outside exact match is not promoted above them.
5. **Guest privacy:** candidate serialization receives the guest directory visibility set, hiding out-of-directory owner status fields.
6. **Duplicate display names:** the picker inserts a handle when candidates share a display name, and a real send asserts that only the selected twin is mentioned.
7. **Bare @:** a quiet-channel check proves that only the four group tags appear until a name is typed.
8. **Public test surface and recipients:** membership uses `Client.members`; activity assertions compare the exact `(message, reason)` list.
9. **Guide:** ownership labels and who can read the channel are stated explicitly.
10. **Read-only recipients:** intentionally retained, matching viewer people. The guide and API test show that they can receive a mention but cannot reply (403).
11. **Review evidence:** before/after light/dark desktop, phone and thread captures, diagram, and public validation/log links are below. Our pull-request workflow requires a separate `screenshots/<branch>` branch with SHA-pinned links, so that is retained. It also says “Ask before editing an existing PR description”; the requested structure is provided here without silently rewriting the existing body. The private static page is no longer needed to inspect the evidence.
