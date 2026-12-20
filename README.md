# papersnail

Slowly crawls through your documents, so that you can search them instantly.

Papersnail turns a folder of PDF files into a searchable static website. It fetches the files, extracts their text, indexes it
with [Pagefind](https://pagefind.app), and publishes everything to Cloudflare R2 or any other storage that
[rclone](https://rclone.org) supports. The search runs in the visitor's browser, so no search server is needed.

- **Search page** for each set of documents, with an optional exact phrase search.
- **PDF viewer** that opens a result and highlights the matches.
- **Home page** that lists all sets of documents.
- **Only does what is needed:** if the source has not changed, a run takes seconds and uploads nothing.
- **Safe to interrupt:** run the same command again to continue.

## Limitations

- Only PDF files are supported.
- It does no OCR itself. Scanned PDFs without a text layer are published, but cannot be found by searching, unless a searchable
  version is available (see [Keeping fewer PDFs](#keeping-fewer-pdfs)). Each run reports how many there are.
- The pages and the search are made for documents in English.

## Requirements

- Linux, with `rsync` and `rclone`
- Python 3.9 or later, and the packages in `requirements.txt`: `pip install -r requirements.txt`
- Pagefind, preferably the modified version described below

### Pagefind

Papersnail was developed with [a modified Pagefind](https://github.com/TorZidan/pagefind/tree/papersnail), which doesn't split
camelCase words, finds fewer unrelated words, and highlights only the matching part of a word. Its
[README-MY-CHANGES.md](https://github.com/TorZidan/pagefind/blob/papersnail/README-MY-CHANGES.md) has the details. The standard
version offers the same options, but has not been tested with Papersnail.

**Download:** for 64-bit Intel/AMD Linux with glibc 2.34 or later (such as Ubuntu 22.04 or Debian 12), get the archive from the
[releases page](https://github.com/TorZidan/pagefind/releases), and put the program in a folder of your `PATH`:

```bash
tar xzf pagefind-papersnail-2-linux-x86_64.tar.gz
install -D pagefind-papersnail-2/pagefind ~/.local/bin/pagefind
```

**Or build it yourself:** this needs [Rust](https://rustup.rs), Node.js, Python and [just](https://just.systems).

```bash
git clone --branch papersnail https://github.com/TorZidan/pagefind.git
cd pagefind
just install
just build        # the result is target/release/pagefind
```

## Getting started

1. Copy the example settings. Git ignores the `configs` folder, and those whose name ends with
   `-configs`, so your settings stay private.

   ```bash
   cp -r examples/bitsavers configs
   ```

2. In `configs/defaults.yaml`, set:
   - `root`: where to keep the files on your computer. `{name}` stands for the name of each index.
   - `binary`: where Pagefind is.
   - `destination`: where to publish, as `remote:bucket`. Create the remote with `rclone config`. A local folder works too.

3. Adapt the file of each index, and delete those you don't need. The examples index the Apple and DEC documents of
   [bitsavers.org](https://bitsavers.org). DEC is about 260 GB, so you may want to start with Apple (4 GB).

4. Build the index without publishing it:

   ```bash
   python pipeline.py run configs/bitsavers-pdf-apple.yaml --until index
   ```

5. Try it in your browser at <http://localhost:8080/>. Press Ctrl+C to stop.

   ```bash
   python pipeline.py serve-local configs
   ```

6. Publish it:

   ```bash
   python pipeline.py run configs/bitsavers-pdf-apple.yaml
   ```

## Keeping fewer PDFs

By default, papersnail keeps a copy of every PDF on your computer, and publishes all of them. There is a second set of modules for
large collections, which needs far less space:

- It downloads the PDFs in batches, extracts their text, and deletes them.
- PDFs that the [Internet Archive](https://archive.org) has too are not published. Visitors load them from there. Only the others
  are kept and published.

- If a PDF has no text, but the Internet Archive has made a searchable version of it, that version is indexed, and opened by the
  viewer.

This works for collections at the Internet Archive that are organized like
[bitsavers](https://archive.org/details/bitsavers), where 98% of the files are available. To use it, start with
`examples/bitsavers-on-demand`, or change these types in your settings:

| Step | Default | On demand |
|---|---|---|
| `acquire` | `rsync` | `rsync_list` |
| `locate` | `none` | `archive_org` (optional; without it, all PDFs are kept and published) |
| `extract` | `pdf_to_html` | `pdf_to_html_on_demand` |

**Before you switch an existing index:** its PDFs that are at the Internet Archive will be deleted, both on your computer and at the
destination. To keep those at the destination for now, set `delete_old_files: false` in `publish`. You can switch back at any
time, which downloads and publishes everything again.

## Commands

```
pipeline.py run CONFIG                    run all steps that have something to do, and publish
pipeline.py run CONFIG --until index      the same, without publishing
pipeline.py run CONFIG --dry-run          show what would be done
pipeline.py run-all FOLDER                run every index in the folder, one after another
pipeline.py status CONFIG                 last run, pending work, failed files
pipeline.py show CONFIG                   print the settings, combined with the defaults
pipeline.py home FOLDER                   upload the pages shared by all indexes
pipeline.py serve-local FOLDER            show all indexes in your browser, without publishing anything
```

Without `FOLDER`, these commands look for folders with settings, and ask which one to use.

`pipeline.py run --help` lists the other options. To update everything daily from cron, with mail only if there is a problem:

```
15 3 * * * /path/to/python /path/to/papersnail/pipeline.py run-all /path/to/papersnail/configs --quiet
```

## Adding an index

Copy the file of another index in `configs/`, and change its `name`, `source`, `path_prefix` (if any), `short_name`, `files_path`
and `site` texts. The
new index appears on the home page after it is published. Papersnail refuses to run an index that would overwrite
the files of another one in the same folder.

**Deleting:** publishing deletes files from `index/<short_name>/` and `<files_path>/` at the destination if they are no longer in
the index. Everything else there is left alone.

## More

- [DESIGN.md](DESIGN.md) explains how it works.
- Run the tests with `python -m unittest`. They use local folders only. Set `PAGEFIND` if Pagefind is not in your `PATH`.

## License

[GNU General Public License, version 3](LICENSE). Papersnail uses [PyMuPDF](https://github.com/pymupdf/PyMuPDF), which has its own
license, the GNU AGPL version 3.
