# Papersnail: design

The examples use two sets of documents from bitsavers.org, `apple` (801 files, 4 GB) and `dec` (19,099 files, 260 GB).

## 1. Overview

A Python command-line program processes one index at a time, running five steps in order:

```
 remote source
      │ acquire
      ▼
   input/ ──ocr──▶ ocr/ ──extract──▶ text/ ──index──▶ index/ + output/ ──publish──▶ R2
                    └────────────── linked as output/pdf/apple ─┘
```

Each index is described by one YAML file. Each step compares its inputs and settings with what it
recorded after its last successful run, and does nothing if they match.

Goals:

- An unmodified source causes no extraction, no indexing and no upload.
- An interrupted or failed run is fixed by running the same command again.
- A broken run never damages the published site.
- Another index needs only a new YAML file.

There are two sets of modules for the first steps: the simple ones described here, and those for on-demand processing
(section 5.7), which keep only the PDFs that have to be hosted.

Not implemented: OCR, files other than PDF, a page to browse the files, incremental indexing (section 5.4), and running several
indexes at once.

## 2. Pitfalls that shaped the design

| Pitfall | Solution |
|---|---|
| `rclone sync` skips symbolic links by default, and `output/` links to the PDFs and the index. | Publish with `--copy-links`. |
| `--include="*.pdf"` is case-sensitive in rsync, and misses `.PDF`. | Use `*.[pP][dD][fF]`. |
| Pagefind never deletes old files from its output folder. | Build into an empty folder, then swap it in. |
| With `--max-delete`, rsync deletes up to the limit and then stops, again on every run. | Count the deletions in a dry run first. |
| Pages with paths from the site root break when the site is in a folder. | Use relative paths. |

Pagefind produces identical files for identical input, so after a rebuild only the files that really changed are uploaded.

## 3. Folder layout

### Data, one folder per index

```
~/indices/bitsavers-pdf-apple
├── input/               source files, exactly as acquired
├── ocr -> input         a link while OCR is a no-op, later a real folder
├── text/                one HTML file per source file, same subfolders
├── index/               Pagefind bundle
├── output/              what is published
│   ├── index-apple.html search page
│   ├── pdf-viewer.html
│   ├── index/apple -> ../../index
│   └── pdf/apple -> ../../ocr
├── logs/                one log per run
└── .state/              what each step last did, and the lock file
```

Several indexes can be published to the same bucket. Each one owns `index-<short name>.html`, `index/<short name>/` and its
PDF folder, such as `pdf/apple/`. The home page, the PDF viewer and the optional `how.html` are shared:

```
bucket/
├── index.html         pdf-viewer.html      how.html
├── index-apple.html   index-dec.html
├── index/apple/       index/dec/
└── pdf/apple/         pdf/dec/
```

### Code, this repository

```
papersnail/
├── pipeline.py                      command-line entry point
├── indexer/
│   ├── config.py                    load and validate YAML
│   ├── state.py                     file listings, change detection, state files
│   ├── runner.py                    command line, step order, locking, logging
│   ├── home.py                      the pages shared by all indexes
│   ├── pdf_to_html.py               converts one PDF, in a separate process
│   ├── progress.py                  the progress bar
│   ├── archive_org.py               finds files at archive.org
│   └── steps/                       acquire, locate, ocr, extract, index, publish
├── site/                            templates: home.html, index.html, pdf-viewer.html
├── examples/                        settings to start with
├── configs/                         your own settings, ignored by git
└── tests/
```

It needs PyMuPDF and PyYAML. The tests use Python's own `unittest`.

## 4. Configuration

Each index has its own file in `configs/`. Settings shared by all of them are in `configs/defaults.yaml`, so an index
file holds only what is special about it:

```yaml
name: bitsavers-pdf-apple
steps:
  acquire:
    source: rsync://bitsavers.org/bitsavers/pdf/apple/
  index:
    short_name: apple
    files_path: pdf/apple
    site:
      source_label: Bitsavers.org/pdf/apple
      source_url: https://bitsavers.org/pdf/apple/
```

- The index file overrides the defaults setting by setting. Lists are replaced as a whole.
- If a step has another `type` than in the defaults, none of the default settings of that step are used.
- `{name}` in `root` stands for the name of the index.
- **Conflicts:** an index is refused if another file in the same folder has the same name, or the same or an overlapping
  `root` or published folder (`index/<short_name>` and `files_path`, at the destination). Publishing deletes
  whatever else is in those folders, so a copied file with an unchanged `files_path` would otherwise replace
  another index's files.

The combined settings, as printed by `pipeline.py show`:

```yaml
name: bitsavers-pdf-apple
root: /home/me/indices/bitsavers-pdf-apple

home:                         # the home page
  title: Search of Bitsavers PDF Documents
  source_label: Bitsavers.org
  source_url: https://bitsavers.org/pdf/
  how_page: ''                # your own page about the site, published as how.html
  robots_txt: ''              # rules for web crawlers, published as robots.txt
  site_url: ''                # the address of the site; with it, sitemap.xml is published too

steps:
  acquire:
    type: rsync
    source: rsync://bitsavers.org/bitsavers/pdf/apple/
    include: ["*.[pP][dD][fF]"]
    max_delete: 50            # stop if the source suddenly loses more files than this

  ocr:
    type: none                # makes ocr/ a link to input/

  extract:
    type: pdf_to_html
    workers: 8
    timeout_seconds: 300      # per file
    max_failed_percent: 2     # above this, stop before indexing

  index:
    type: pagefind
    binary: /usr/local/bin/pagefind
    language: en
    short_name: apple         # gives index-apple.html and index/apple/
    files_path: pdf/apple     # where the files are published
    site:
      title: Search of Bitsavers PDF Documents
      source_label: Bitsavers.org/pdf/apple
      source_url: https://bitsavers.org/pdf/apple/
      name: Apple             # optional, for the home page; without it, source_label is used
      description: Apple II, Lisa and Macintosh    # optional, also for the home page

  publish:
    type: rclone
    destination: cloudflare:my-bucket    # shared by all indexes
    transfers: 20
    max_delete: 2000
```

- `type` selects the implementation. Besides the types above there are those of section 5.7, and `command` for `acquire`, which runs
  any shell command that fills `input/` (curl, wget, rclone, ftp). More types are added when an index needs them.
- Unknown keys and missing values are errors, reported before any step runs.
- Credentials stay in rclone's own configuration, never in these files.

## 5. Steps

### 5.1 How a step knows whether it has work

After a step succeeds, it writes `.state/<step>.json`, containing:

- **Inputs:** path, size and modification time of every input file.
- **Settings:** a hash of the step's configuration and of the tools it uses (the Pagefind binary, the page
  templates, the extractor's version number).

On the next run the step takes a new listing and compares. If everything matches and its output exists, it
is skipped. Otherwise it does the work and replaces the state file at the end, atomically. A crash leaves the
old state, so the next run repeats the step.

Size and modification time are enough because rsync preserves both. Hashing 4 to 260 GB on each run is avoided.

| Step | Inputs compared | Granularity |
|---|---|---|
| acquire | none: it always asks the server, and rsync transfers only differences | per file |
| ocr | `input/` | nothing to do for `none` |
| extract | `ocr/` | per file |
| index | `text/`, `ocr/` and the page templates | whole index |
| publish | `output/`, following links | per file, by rclone |

On an unmodified source, a run is therefore one rsync listing plus a few local folder scans.

### 5.2 Acquire

```
rsync -am --delete --max-delete=50 --include='*/' --include='*.[pP][dD][fF]' --exclude='*' SOURCE input/
```

- Any rsync error stops the pipeline, so a network failure cannot pass as "files were deleted".
- `max_delete` protects against the source being emptied or moved. Deletions are counted in a dry run first, because
  rsync by itself would delete up to the limit and then stop, again on every run. To accept a genuine large
  removal, raise the limit.
- The run logs how many files were added, changed and deleted.

### 5.3 OCR and text extraction

**OCR** with `type: none` only ensures that `ocr -> input` exists. A later implementation makes `ocr/` a real
folder: scanned PDFs get an OCR-ed copy, and the rest are hard links to `input/`, which use no extra space. Later
steps read only `ocr/`, so they will not change.

**Extraction** reuses the page-to-HTML code of `pdf_to_html.py`, called per file:

- New or changed files are converted, and the text of deleted files is removed.
- Files are converted in parallel, in separate processes, so a PDF that crashes or hangs MuPDF affects only itself.
- Each result is written to a temporary file and renamed, so no half-written file gets indexed.
- Progress is saved during the step, so an interrupted first run resumes.
- A failed file is logged and recorded, and the others continue. It is retried when it changes or with
  `--retry-failed`. Too many failures (`max_failed_percent`) stop the run.
- Files with almost no text are counted and listed as candidates for OCR.

The text of `x.pdf` is in `x.pdf.html`, not `x.html`. The search page then gets the real name by removing `.html`.
  This handles `.PDF` and other file types, and `x.pdf` and `x.txt` cannot collide.

### 5.4 Index

1. Run Pagefind on `text/`, into a new empty folder `index.new/`.
2. Check the result: `pagefind-entry.json` exists and its page count is above zero.
3. Swap `index.new/` with `index/` by renaming, and delete the old one.
4. Assemble `output/`: create the two links, and generate the pages from `site/`.

Steps 1 to 3 are skipped if only the pages or their settings have changed, and not the text, the locations of the files, the
language or Pagefind itself. Otherwise the whole index is rebuilt, which is simple. That takes about 10 seconds for `apple`, and
4 minutes for `dec`. If a change of the code needs new indexes, increase `BUNDLE_VERSION` in `indexer/steps/index.py`.

### 5.5 Web pages

`site/` holds the templates. The pipeline fills in JavaScript constants, and the pages show them. All paths are relative, so the
site works in any folder.

- **index.html:** the search page, published as `index-<short name>.html`. Its date is that of the last *content change*. A "last
  checked" date would alter the page, and so cause an upload, on every run.
- **home.html:** the home page, published as `index.html`. It lists the published indexes that are in the same `configs` folder
  and go to the same destination, with the `name` and `description` of each. After changing those two, `pipeline.py home`
  is enough, as they do not need a new index.
- **pdf-viewer.html:** the PDF viewer. It links each document to the place it came from, using the `source_url` of its index.
- **how.html:** optional, and published as is. It is your own page, set with `how_page`.
- **robots.txt:** optional, and published as is. It tells web crawlers what to leave alone, set with `robots_txt`.
- **sitemap.xml:** made if `site_url` is set. It lists the home page, the search pages and how.html, with the dates of their
  last change, for search engines. To point them to it, add `Sitemap: <site_url>sitemap.xml` to robots.txt.
- **Icons:** `favicon.svg`, and `favicon.ico` and `apple-touch-icon.png` made from it, for older browsers and phones.

All but the search page are shared by the indexes, and refreshed whenever one of them is published.

### 5.6 Publish

A single `rclone sync` may upload the new index entry file before the fragments it refers to, which breaks searches
during the upload. The order is therefore:

1. **Copy** the PDFs, compared by size and modification time.
2. **Copy** the index files except `pagefind-entry.json`, compared by checksum.
3. **Copy** `pagefind-entry.json`, the search page and the shared pages. The new version is now live.
4. **Sync** to remove files that no longer exist. If more than `max_delete` would go, the step stops before uploading. Index files generated by Pagefind do not count: their names come from their contents, so a rebuilt index can replace nearly all of them.

All of them use `--copy-links`. Index files are compared by checksum because each rebuild gives every file a new
modification time, even when the contents are the same.

**Safety:** only the index's own two folders are synced, so nothing else in the bucket is ever deleted. Other files in
`output/` are ignored. After changing `short_name`, `files_path` or `destination`, the files at the old place stay there,
and have to be deleted by hand.

**Serving:** R2 does not serve `index.html` for a folder address. Share the full address, `.../index.html`, or
use your own domain and add a redirect rule for `/` in Cloudflare.

### 5.7 On-demand processing

For collections that are too large to keep. The steps `ocr`, `index` and `publish` are the same as before.

| Step | Type | What it does |
|---|---|---|
| acquire | `rsync_list` | Records the names, sizes and dates of the source files, without downloading them. `exclude` leaves out files or folders, such as `/EDN/`. |
| locate | `archive_org` | Finds the files that visitors can load from archive.org. |
| extract | `pdf_to_html_on_demand` | Downloads new and changed PDFs in batches, extracts the text, and deletes the PDFs that need not be hosted. |

So `input/` contains only the PDFs to host, and `publish` uploads exactly those.

**Finding files:** an item in the collection has the path of its PDF as title, and the size at the end of its identifier. The list of
all items is downloaded at most every `refresh_days`, and shared by all indexes. A file matches if both path and size are the same.
If only the size is the same, or if the name has unusual characters, which archive.org may have removed, then the PDF's MD5
checksum is compared with that of the item. Without a match, we host the file.

**OCR:** the matching PDF at archive.org is the same file as at the source, so either both have text or neither has. But for most PDFs
without text, the Archive has recognized it, and added a second PDF to the item, `<name>_text.pdf`, which looks the same and has the
text. With `use_ocr`, the step `extract` looks for it when a PDF has no text, takes the text from there, and lets the viewer
open that version, so that it can highlight matches. It is not used if it has another number of pages, or hardly any text either.
PDFs over `host_larger_than_mb` are treated the same way, if their searchable version is smaller than that.

**Changes:** when a hosted file appears at archive.org, it is deleted locally and at the destination. When one disappears from there, it
is downloaded again and hosted. A new list that is over 10% shorter than the previous one is taken as incomplete, and not used.

**Telling the viewer:** the location is stored in the text file as Pagefind metadata, so each search result has it, and adds it to the
link to the viewer as `archive=<item>/<file name>`. For links without it, the viewer tries our own copy first, and then looks in
`index/<short name>/locations.json`. If archive.org fails, it tries our own copy.

**While a PDF loads:** archive.org sends only whole files to other websites, so the viewer cannot show a page before the download is
complete. Until then, it shows images of the pages, which archive.org has at `/download/<item>/page/n<page - 1>_w800.jpg`. `<img>`
needs no permission from the other website. The number of pages is unknown at that time, so the viewer adds pages until an image
does not exist. The real pages then replace the images at the same reading position. With a search text in the link, they do so
only when the first match is known, so that the viewer goes straight to it. To turn the images off, set
`SHOW_PAGE_IMAGES_WHILE_DOWNLOADING` to `false` in `site/pdf-viewer.html`.

**Order:** the state is saved before any PDF is deleted. After an interruption, the next run deletes what is left over.

## 6. Command line

```
pipeline.py run CONFIG                    run all steps
pipeline.py run CONFIG --only extract     run one step
pipeline.py run CONFIG --from index       run this step and those after it
pipeline.py run CONFIG --until index      stop before publishing
pipeline.py run CONFIG --force index      ignore the saved state of this step
pipeline.py run CONFIG --retry-failed     retry files whose extraction failed
pipeline.py run CONFIG --dry-run          show what would be done
pipeline.py run-all FOLDER                run every index in the folder, one after another
pipeline.py home FOLDER                   upload the pages shared by all indexes, such as after editing them
pipeline.py serve-local FOLDER            show all indexes in your browser, without publishing anything
pipeline.py show CONFIG                   print the settings, combined with the defaults
pipeline.py status CONFIG                 last run, pending work, failed files, files without text
```

Without `FOLDER`, the commands suggest the folders with settings that they find in the current folder and beside `pipeline.py`.
They ask before they start. If nobody can answer, such as in cron, they stop with an error.

`run-all` accepts `--until`, `--retry-failed`, `--dry-run` and `--quiet`. If an index fails, the others still run, and a
summary is printed at the end.

`serve-local` is a small web server for this computer, on port 8080 unless `--port` says otherwise. It shows all indexes that
have been built, published or not, as one website. It copies nothing: the files come from `output/` of each index, and the
shared pages are made on request. `--bind 0.0.0.0` makes it available to other computers in the network.

Cron example, daily at 03:15, for all indexes:

```
15 3 * * * /path/to/python /path/to/papersnail/pipeline.py run-all /path/to/papersnail/configs --quiet
```

## 7. Failures, locking and logs

- A failed step stops the run. Later steps are not started, and the published site stays as it was.
- A lock per index prevents overlapping runs. A second run says so and exits.
- Exit codes: `0` success or nothing to do, `1` a step failed, `2` configuration error, `3` already running,
  `4` finished, but some files failed extraction in this run, `130` interrupted. `run-all` returns `1` if any index
  had a problem other than `4`.
- On a terminal, downloading, text extraction and publishing show a progress bar. Cron and log files never get it.
- Each run writes a log, and the last 30 are kept. With `--quiet`, only problems are printed, so cron sends mail
  only when something is wrong.

## 8. Testing

Tests use a small folder of generated PDFs and local folders in place of the source server and the bucket. They cover:

- A second run on unmodified files does nothing.
- Adding, changing and deleting a file each update the text, index and published folder.
- Interrupting each step and running again gives the same result as an uninterrupted run.
- A corrupt PDF, a PDF without text, and names containing `#`, `+`, `[`, spaces and `.PDF`.
