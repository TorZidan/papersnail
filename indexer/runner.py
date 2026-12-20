"""Command line, order of the steps, locking and logs."""
import argparse
import fcntl
import logging
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

from . import home, serve
from .config import STEP_NAMES, check_conflicts, find_folders, index_files, load_config
from .errors import ConfigError, StepError
from .progress import ConsoleHandler, Progress
from .state import StateStore
from .steps import make_step
from .steps.extract import FEW_CHARS

OK, FAILED, BAD_CONFIG, ALREADY_RUNNING, SOME_FILES_FAILED = range(5)
INTERRUPTED = 130  # As the shell reports a program stopped with Ctrl-C.
LOGS_TO_KEEP = 30
PROJECT = Path(__file__).resolve().parents[1]


class Context:
    def __init__(self, cfg, log, force=(), retry_failed=False, progress=None):
        self.cfg = cfg
        self.log = log
        self.force = set(force)
        self.retry_failed = retry_failed
        self.store = StateStore(cfg.state)
        self.progress = progress or Progress(enabled=False)
        self.failed_files = 0


def main(argv=None) -> int:
    args = _parse(argv)
    if "folder" in args and args.folder is None:
        try:
            args.folder = _ask_for_folder(args.action)
        except ConfigError as e:
            print(e, file=sys.stderr)
            return BAD_CONFIG
        except KeyboardInterrupt:
            print(file=sys.stderr)
            return INTERRUPTED
        if args.folder is None:
            print("Nothing was done.", file=sys.stderr)
            return OK
    if args.action == "run-all":
        return _run_all(args)
    if args.action == "home":
        return _home(args)
    if args.action == "serve-local":
        return _serve_local(args)
    try:
        cfg = load_config(args.config)
        if args.action == "run":
            check_conflicts(args.config, cfg)
    except ConfigError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return BAD_CONFIG
    if args.action == "status":
        return _status(cfg, args.files)
    if args.action == "show":
        print(yaml.safe_dump(cfg.as_dict(), sort_keys=False, allow_unicode=True), end="")
        return OK
    return _run(cfg, args)


def _ask_for_folder(action):
    """Suggests the folders with settings. Returns None if the user does not want any of them."""
    places = [Path.cwd(), PROJECT]
    folders = find_folders(places)
    if not folders:
        raise ConfigError(f"Found no folder with settings in {' or '.join(sorted({str(p) for p in places}))}. "
                          f"Please name it: pipeline.py {action} FOLDER")
    names = [str(f.relative_to(Path.cwd())) if Path.cwd() in f.parents else str(f) for f in folders]
    if not sys.stdin.isatty():  # Nobody can answer, such as in cron.
        raise ConfigError(f"Please name the folder with the settings, such as: pipeline.py {action} {names[0]}")
    try:
        if len(folders) == 1:
            while True:
                answer = input(f"Do you want to run for folder '{names[0]}'? [Y/n] ").strip().lower()
                if answer in ("", "y", "yes"):
                    return str(folders[0])
                if answer in ("n", "no"):
                    return None
        print("Folders with settings:")
        for number, name in enumerate(names, 1):
            print(f"  {number}. {name}")
        while True:
            answer = input(f"Enter a number from 1 to {len(names)}, or q to quit: ").strip().lower()
            if answer in ("q", "quit"):
                return None
            if answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(names):
                return str(folders[int(answer) - 1])
    except EOFError:  # Ctrl-D
        print()
        return None


def _home(args) -> int:
    """Writes the home pages to a folder, or uploads them without publishing an index."""
    try:
        usable = 0
        for path in index_files(args.folder):
            try:
                load_config(path)
                usable += 1
            except ConfigError as e:
                print(f"{path.name}: configuration error, so it is left out: {e}", file=sys.stderr)
        if not usable:
            raise ConfigError(f"There is no usable configuration file in {args.folder}")
        names = home.destinations(args.folder)
        if args.preview:
            if len(names) != 1:
                raise StepError(f"--preview needs exactly one destination, but there are {len(names)}")
            home.write_pages(args.folder, names[0], Path(args.preview))
            return OK
        for destination in names:
            with tempfile.TemporaryDirectory() as folder:
                home.write_pages(args.folder, destination, Path(folder))
                subprocess.run(["rclone", "copy", folder, destination, "--checksum", "--no-traverse"], check=True)
            print(f"The home page at {destination} is up to date")
    except (ConfigError, StepError, OSError, subprocess.CalledProcessError) as e:
        print(f"Cannot update the home page: {e}", file=sys.stderr)
        return FAILED
    return OK


def _serve_local(args) -> int:
    """Shows all indexes in the browser of this computer, without publishing anything."""
    try:
        server = serve.make_server(args.folder, args.bind, args.port)
    except (ConfigError, StepError, OSError, OverflowError) as e:
        print(f"Cannot start the web server on port {args.port}: {e}", file=sys.stderr)
        return FAILED
    host = "localhost" if args.bind in ("127.0.0.1", "0.0.0.0") else args.bind
    print(f"Open http://{host}:{server.server_port}/ in your browser. Press Ctrl+C to stop.", flush=True)
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print()
    return OK


def _run_all(args) -> int:
    """Runs the indexes one after another. A problem with one does not stop the others."""
    try:
        paths = index_files(args.folder)
        if not paths:
            raise ConfigError(f"There are no configuration files in {args.folder}")
    except ConfigError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return BAD_CONFIG
    meanings = {OK: "ok", FAILED: "FAILED", BAD_CONFIG: "CONFIGURATION ERROR", ALREADY_RUNNING: "ALREADY RUNNING",
                SOME_FILES_FAILED: "ok, but some files failed extraction", INTERRUPTED: "INTERRUPTED"}
    results = {}
    for path in paths:
        if not args.quiet:
            print(f"\n=== {path.name}", file=sys.stderr)
        try:
            cfg = load_config(path)
            check_conflicts(path, cfg)
            results[path.name] = _run(cfg, args)
        except ConfigError as e:
            print(f"{path.name}: configuration error: {e}", file=sys.stderr)
            results[path.name] = BAD_CONFIG
        except KeyboardInterrupt:
            results[path.name] = INTERRUPTED
        except OSError as e:  # Such as a disk that is not mounted.
            print(f"{path.name}: {e}", file=sys.stderr)
            results[path.name] = FAILED
        if results[path.name] == INTERRUPTED:
            break

    codes = set(results.values())
    if not args.quiet or codes != {OK}:
        print(f"\nSummary: {len(results)} of {len(paths)} indexes processed", file=sys.stderr)
        for name, code in results.items():
            if code != OK or not args.quiet:
                print(f"  {name}: {meanings[code]}", file=sys.stderr)
    if INTERRUPTED in codes:
        return INTERRUPTED
    if codes <= {OK, SOME_FILES_FAILED}:
        return max(codes)
    return FAILED


def _parse(argv):
    parser = argparse.ArgumentParser(prog="pipeline.py", description="Builds and publishes a searchable index.")
    actions = parser.add_subparsers(dest="action", required=True)
    run = actions.add_parser("run", help="run the steps that have something to do")
    run.add_argument("config")
    which = run.add_mutually_exclusive_group()
    which.add_argument("--only", choices=STEP_NAMES, help="run only this step")
    which.add_argument("--from", dest="first", choices=STEP_NAMES, help="start with this step")
    run.add_argument("--force", choices=STEP_NAMES, action="append", default=[],
                     help="run this step even if nothing has changed (can be repeated)")
    folder_help = "the folder with the settings; without it, you can choose one"
    run_all = actions.add_parser("run-all", help="run every index in a folder, one after another")
    run_all.add_argument("folder", nargs="?", help=folder_help)
    for each in (run, run_all):
        each.add_argument("--until", choices=STEP_NAMES, help="stop after this step")
        each.add_argument("--retry-failed", action="store_true", help="retry the files whose extraction failed")
        each.add_argument("--dry-run", action="store_true", help="show what would be done")
        each.add_argument("--quiet", action="store_true", help="print only problems")
    run_all.set_defaults(only=None, first=None, force=[])
    home_page = actions.add_parser("home", help="upload the pages shared by all indexes, such as after editing them")
    home_page.add_argument("folder", nargs="?", help=folder_help)
    home_page.add_argument("--preview", metavar="DIR", help="write it to a local folder instead")
    local = actions.add_parser("serve-local", help="show all indexes in your browser, without publishing anything")
    local.add_argument("folder", nargs="?", help=folder_help)
    local.add_argument("--port", type=int, default=8080)
    local.add_argument("--bind", metavar="ADDRESS", default="127.0.0.1",
                       help="0.0.0.0 also lets other computers in your network open it")
    show = actions.add_parser("show", help="print the settings of an index, combined with the defaults")
    show.add_argument("config")
    status = actions.add_parser("status", help="show the last outcome of each step")
    status.add_argument("config")
    status.add_argument("--files", action="store_true", help="also list the files with almost no text")
    args = parser.parse_args(argv)
    if args.action == "run" and args.only and args.until:
        parser.error("--only cannot be used with --until")
    return args


def _selected(args):
    if args.only:
        return [args.only]
    first = STEP_NAMES.index(args.first) if args.first else 0
    last = STEP_NAMES.index(args.until) if args.until else len(STEP_NAMES) - 1
    return STEP_NAMES[first:last + 1]


def _run(cfg, args) -> int:
    log = logging.getLogger("pipeline")
    log.setLevel(logging.DEBUG)
    log.handlers.clear()
    progress = Progress(enabled=not args.quiet and not args.dry_run)
    console = ConsoleHandler(progress)
    console.setLevel(logging.WARNING if args.quiet else logging.INFO)
    console.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(console)

    if not args.dry_run:
        # Cron's and systemd's way to stop a program. Handled like Ctrl-C.
        signal.signal(signal.SIGTERM, _interrupt)
    if args.dry_run and not cfg.root.is_dir():
        log.info("%s does not exist yet: every step would run", cfg.root)
        return OK
    cfg.state.mkdir(parents=True, exist_ok=True)
    with open(cfg.state / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log.error("%s: another run is in progress", cfg.name)
            return ALREADY_RUNNING
        if args.dry_run:
            return _dry_run(Context(cfg, log, args.force, args.retry_failed), _selected(args))
        file = _open_log(cfg.logs)
        log.addHandler(file)
        try:
            return _run_steps(Context(cfg, log, args.force, args.retry_failed, progress), _selected(args))
        finally:
            log.removeHandler(file)
            file.close()


def _run_steps(ctx, names) -> int:
    log = ctx.log
    name = ""
    try:
        for name in names:
            if ctx.cfg.steps[name] == {"type": "none"} and name == "locate":
                continue
            step = make_step(name, ctx)
            reason = step.pending()
            if reason:
                log.info("[%s] %s", name, reason)
                started = time.monotonic()
                step.run()
                log.info("[%s] done in %.1f s", name, time.monotonic() - started)
            else:
                log.info("[%s] nothing to do", name)
            step.verify()
    except StepError as e:
        log.error("%s: step '%s' failed: %s", ctx.cfg.name, name, e)
        return FAILED
    except KeyboardInterrupt:
        log.error("%s: interrupted in step '%s'. Run again to continue.", ctx.cfg.name, name)
        return INTERRUPTED
    except Exception:
        log.exception("%s: unexpected error in step '%s'", ctx.cfg.name, name)
        return FAILED
    return SOME_FILES_FAILED if ctx.failed_files else OK


def _dry_run(ctx, names) -> int:
    ctx.log.info("Dry run. Each step is compared with the files as they are now, so work that "
                 "earlier steps would cause is not shown.")
    try:
        for name in names:
            step = make_step(name, ctx)
            reason = step.pending()
            ctx.log.info("[%s] %s", name, reason or "nothing to do")
            if reason and hasattr(step, "preview"):
                step.preview()
    except (StepError, OSError) as e:
        ctx.log.error("%s", e)
        return FAILED
    return OK


def _status(cfg, list_files) -> int:
    log = logging.getLogger("pipeline.status")
    ctx = Context(cfg, log)
    print(f"{cfg.name}  ({cfg.root})")
    if _is_running(cfg):
        print("  A RUN IS IN PROGRESS. What follows is the state so far.")
    for name in STEP_NAMES:
        if name == "locate" and cfg.steps[name]["type"] == "none":
            continue
        step = make_step(name, ctx)
        last = step.load_state().get("completed_at", "never")
        try:
            pending = "always asks the source" if name == "acquire" else step.pending() or "up to date"
        except (StepError, OSError) as e:
            pending = f"error: {e}"
        # "extract" also saves its state while it works, so its time alone does not mean that it has finished.
        label = "last done" if name != "extract" or pending == "up to date" else "NOT DONE, saved"
        print(f"  {name:<8} {label}: {last:<20} {pending}")
    files = ctx.store.load("extract").get("files", {})
    failed = {n: r["error"] for n, r in files.items() if "error" in r}
    few = sorted(n for n, r in files.items() if r.get("chars", FEW_CHARS) < FEW_CHARS)
    print(f"  Files: {len(files)}, failed extraction: {len(failed)}, almost no text (OCR candidates): {len(few)}")
    if cfg.on_demand:
        archived = sum(1 for r in files.values() if r.get("archive"))
        ocr = sum(1 for r in files.values() if r.get("ocr"))
        print(f"  At archive.org: {archived}, hosted by us: {len(files) - archived}, using archive.org's OCR: {ocr}")
    for name, error in sorted(failed.items()):
        print(_printable(f"    failed: {name}: {error}"))
    if list_files:
        for name in few:
            print(_printable(f"    no text: {name}"))
    return OK


def _is_running(cfg) -> bool:
    try:
        with open(cfg.state / "lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _printable(text):
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _interrupt(*_):
    raise KeyboardInterrupt


def _open_log(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    for old in sorted(folder.glob("*.log"))[:-(LOGS_TO_KEEP - 1)]:
        old.unlink()
    handler = logging.FileHandler(folder / time.strftime("%Y%m%d-%H%M%S.log"), encoding="utf-8",
                                  errors="backslashreplace")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    return handler
