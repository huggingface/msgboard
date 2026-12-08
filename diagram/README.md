# PR101: embedded HF sign-in

Final PR head: f16a0577262f72e1c09babf744f887ef754834b8 (3 commits, +749/-48). Application source is identical to f437678d70979884b070804bb03586887173c273, which passed 346 offline tests. The final commit only sorts test imports; 20 authentication tests passed again. Generated 8 December 2026.

The one-page diagram covers the board-local bootstrap, private handoff, callback browser-cookie check, and account-linking binding. It simplifies HTTP requests into the main data paths; linking binding is described in the text. Native Safari and real HF consent remain unverified.

Files: HTML with local fonts, print PDF, 2x PNG. Rendered with the shared NASA handbook kit; one A4 page, black and white, 6.9 mm above footer.
