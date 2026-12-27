# Offline page rendering

One Linux container per file. No OCR, model calls, mail access, or credentials.
Build with BuildKit in a **minimal context** containing `Dockerfile.render`,
`requirements-render.txt`, `render_pages.py` and `tests/test_render_pages.py`.
`docker build -f Dockerfile.render -t mail-render:local .` runs offline tests
including LibreOffice round trips for all six Office formats. The build needs
Debian packages and public wheels. Update and rebuild for security fixes.

## Invocation and isolation contract

`python render_pages.py INPUT OUTPUT_DIR [--page N] [--zoom 1|2]`

Use a trusted absolute input path ending in `.pdf`, `.doc`, `.docx`, `.ppt`,
`.pptx`, `.xls` or `.xlsx`. Use one empty private output directory per attempt.
An existing manifest, symlink or other file in this directory is an error.
The container entrypoint already includes `python render_pages.py`:

```sh
docker run --rm --network none --read-only --user 65534:65534 \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 80 \
  --memory 1g --memory-swap 1g --cpus 1 --ulimit nofile=256:256 \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=256m,mode=1777 \
  --mount type=bind,src=/private/job/source.xlsx,dst=/in/source.xlsx,readonly \
  --mount type=bind,src=/private/job/out,dst=/out \
  mail-render:local /in/source.xlsx /out
```

The caller must provide these restrictions, a readable input file, writable
**quota-limited** output (e.g. 96 MiB, UID 65534), and a hard container deadline
(e.g. 100 s, kill/remove the container on expiry). Never mount the Docker socket,
host home, other jobs, application code, secrets or shared caches. Keep default
container seccomp enabled. Linux adds a worker seccomp filter allowing Unix sockets
only and blocking io_uring setup. LibreOffice uses a fresh profile and random
local UNO pipe, no macros, active content or link updates. External OOXML
relationships (even ordinary hyperlinks), macro-enabled and embedded packages
are rejected conservatively. Do not run untrusted inputs directly on a host.

## Adapter contract

* Exit 0 = at least one PNG. **Check `complete` separately**. Exit 2 = unusable;
  missing/malformed manifest, missing PNG, timeout or any nonzero exit must fail
  closed. Treat all output as untrusted. Independently enforce regular files,
  unique safe basenames, byte and pixel limits, contiguous page/region coverage
  and scope. Delete the job directory after use, including failure paths.
* `manifest.json` is published last. Example:

```json
{"pages":[{"id":"p001-r01-c01","path":"p001-r01-c01.png","page":1,"zoom":1,"canvas":[1200,1600],"region":[0,0,1200,1600]}],"issues":[],"complete":true}
```

* `page` is 1-based in the rendered PDF. `canvas` is width/height at this zoom;
  `region` is `[left,top,right,bottom)` pixels from the top left. Tiles are in
  page, row, column order. Each is at most 2048×2048, with 128 px overlap.
  Default 2 px/PDF point (nominal 144 dpi), `--zoom 2` doubles it. Re-read
  `--page 2 --zoom 2` in a **new directory**; `selected_page_only` always makes
  this partial. Scope IDs by input hash, renderer version and zoom. Match reads
  by page and scaled coordinates, since zoom changes tiling. Overlap duplicates
  content; do not add quantities across overlapping regions.
* Calc uses `SinglePageSheets` to ignore print areas and export full sheets at
  original scale. When counts agree, `sheet` gives the untrusted sheet name,
  `header_id` and `left_id` reference the first tile of the column and row for
  re-reading headers alongside a detail tile. Check existence before use. They
  are positional hints, not assertions about actual headers. `slide` is a
  1-based slide number. A page count mismatch suppresses these labels.
* `complete` indicates visible render coverage only. Writer and Calc exports
  and legacy binary Office files are always partial because reflow, drawings,
  sheet ranges, revisions, embedded objects and hidden content cannot be fully
  verified. Writer requests visible changes when redlines exist; these may still
  differ from the original application's view. Hidden slides are requested.
  Animations, notes, fonts and formula caches can differ. No external resources
  are fetched. PDF forms, attachments and crop differences mark partial;
  dynamic content is never executed. PDFium cannot prove every graphic or font
  was reproduced. Only reuse independently verified complete results.

Limits: 8 MiB input, 1500 ZIP entries or OLE streams, 64 MiB declared aggregate,
16 MiB per ZIP entry, compression ratio 250:1, 48 MiB per generated file,
80 pages, 65,536 px per canvas axis, 120 tiles, 120 million raster pixels,
64 MiB PNG total, 55 CPU seconds per process, 80 s worker wall time. Resource
limits can yield partial pages with explicit issues. ZIP checks cover package
members; PDF streams, decoded images and internal legacy compression also need
the mandatory container memory and tmpfs limits. The parent removes temporary
files and kills the worker process group; container disposal handles hard kills.

Run synthetic tests with the dedicated dependencies installed:
`python -m unittest discover -s tests -p test_render_pages.py -v`. Set
`RENDER_OFFICE_TEST=1` in the Linux image to include UNO fixture generation,
actual conversion, two sheet names and the wide print-area test.
