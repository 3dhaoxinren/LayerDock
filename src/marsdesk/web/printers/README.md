# Printer model photographs

This catalog contains 173 printer thumbnails collected from installed ChituManager resources.
The maintainer identifies their original sources as the respective manufacturers,
including ELEGOO, and requested inclusion in LayerDock. Original asset ownership
remains upstream; these photographs are not covered by the project's MIT license.
See the root THIRD_PARTY_NOTICES.md for attribution and correction/removal requests.
No printer connections or external image services are required to display these files.

`manifest.json` is the runtime catalog. Each model has:

- `key`: NFKC, casefolded, alphanumeric form of `display_name`.
- `display_name`, `brand`, `aliases`: names supported by the local machine catalog or image basename.
- `asset`: a flat PNG filename relative to this folder.
- `source_group`, `source_basename`, `source_sha256`: provenance without user profiles or private configuration.
- `source_size`, `asset_size`, `matching_basis`: original dimensions, thumbnail dimensions, and mapping evidence.
- `additional_sources` when another observed source is byte-identical to the selected original.

All images retain an alpha channel. Images are reduced to at most 320 pixels on their longest side without upscaling.
The catalog does not include unrelated UI icons, the default placeholder, or images whose manufacturer cannot be established locally.

Use `marsdesk.printer_models.lookup_model_image(machine_name)` to get a local PNG data URI, or an empty string.
`lookup_model_display_name(machine_name)` returns the canonical display name, or an empty string.
`lookup_model(machine_name)` returns an immutable `PrinterModel` record, or `None`.
Unknown names, broad family names such as `Mars`, and ambiguous aliases never select a similar model.
The exact configured name `ELEGOO MARS` still identifies the original model; `Mars 4 Ultra` identifies its explicit generation.

The lookup module is part of the existing `marsdesk` package. It requires only the Python standard library.
Private import/audit scripts and vendor executables are not part of this repository.
The manifest preserves the relevant source hashes and filenames for attribution.

Setuptools package data must include `web/printers/*.png` and `web/printers/*.json`.
The existing PyInstaller `datas` entry for `src/marsdesk/web` includes this subdirectory recursively.
