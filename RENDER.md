# Offline page rendering

One Linux container per file. No OCR, model calls, mail access, or credentials.
Build with rootless Podman in a **minimal context** containing `Dockerfile.render`,
`requirements-render.txt`, `render_pages.py`, `render_entry.py`, `render_transport.py`,
`office_evidence.py` at the project root and `tests/test_render_pages.py`.
`podman build -f Dockerfile.render -t localhost/mail-render:local .` runs offline tests
including LibreOffice round trips for all six Office formats. The build needs
Debian packages and public wheels. Update and rebuild for security fixes.

## Invocation and isolation contract

The entrypoint `/usr/bin/python3 -B /app/render_entry.py` runs in `/app` as
65532:65532 with HOME=/tmp. Feed ASCII `extension:page` (no dot; 0 for normal rendering or 1–80 for a single physical page at zoom 2), LF,
then the raw bytes on stdin and close it. Read a bounded JSON packet from stdout.
Use the adapter's `render_transport` limits, which may be lower than renderer
limits. No host file mounts are required. Example for a synthetic `job.bin`
already encoded using this framing:

```sh
podman run --rm -i --pull=never --network none --read-only --user 65532:65532 \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 96 \
  --memory 1g --memory-swap 1g --cpus 1.5 --ulimit nofile=512:512 \
  --timeout=115 --log-driver=none --http-proxy=false --read-only-tmpfs=false \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=384m,mode=1777 \
  localhost/mail-render:local <job.bin >packet.json
```

The caller must provide these restrictions, delegated cgroup v2 limits, bounded
I/O and a hard container deadline (kill/remove the container on expiry).
Never mount the Docker socket,
host home, other jobs, application code, secrets or shared caches. Keep default
container seccomp enabled. Linux adds a worker seccomp filter allowing Unix sockets
only and blocking io_uring setup. LibreOffice uses a fresh profile and random
local UNO pipe, no macros, active content or link updates. External OOXML
relationships (even ordinary hyperlinks), macro-enabled and embedded packages
are rejected conservatively. Do not run untrusted inputs directly on a host.

## Internal renderer contract (inside the container)

`/usr/bin/python3 -B /app/render_pages.py INPUT OUTPUT_DIR [--page N] [--zoom 1|2]`

Use a trusted absolute input path ending in `.pdf`, `.doc`, `.docx`, `.ppt`,
`.pptx`, `.xls` or `.xlsx`. Use one empty private output directory per attempt.
An existing manifest, symlink or other file in this directory is an error.
The adapter maps a nonzero page number to `--page N --zoom 2` in a new container and output directory. No `large_path`
is emitted automatically; zoomed output may span multiple tiles per original.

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
