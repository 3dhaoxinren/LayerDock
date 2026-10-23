# LayerDock 0.4 release plan

Scope: persistent Chinese/English desktop UI, a bounded GitHub stable-release checker, bilingual user documentation, and a public source/binary release for `3dhaoxinren/LayerDock`.

1. Preserve printer protocols, firewall behavior, saved devices and directory rules. Language changes affect presentation only. User filenames, paths, printer names and IDs remain verbatim.
2. Add a bilingual catalog and settings dialog. Check GitHub once after startup, with an opt-out and manual retry. No automatic download, execution or installation. Run network work outside printer locks. Accept only HTTPS release links belonging to this repository.
3. Use version 0.4.0 consistently in Python, packaging, Windows resources and GitHub tags. Cover semantic version ordering, malformed responses, rate limits, timeout, locale persistence and HTML escaping in tests.
4. Publish only reviewed production code, tests, docs and build metadata. Exclude local diagnostics, credentials, printer dumps and vendor programs. The user explicitly requested inclusion of the model thumbnails and identified their origin as the respective printer manufacturers. Keep their provenance and upstream ownership separate from the project's source-code license.
5. Document actual hardware validation separately from protocol adapters and upload-only legacy support. No real uploads, print commands or firmware changes during acceptance.
6. Build and inspect the public EXE; publish source and a GitHub Release, verify the released checker against that API. Retain a local backup for rollback. The executable remains MarsDesk.exe for existing firewall rules.

UI direction: retain LayerDock's light blue workspace and mascot; settings use the same controls and typography with room for longer English labels.
