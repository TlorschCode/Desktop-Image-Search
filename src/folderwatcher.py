"""
SigLIP Downloads watcher.

Watches a directory for image files and tells the SigLIP indexer (over a
Windows named pipe) to INDEX new/changed images and DELETE removed/renamed
ones.
"""

import argparse
import logging
import os
import queue
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum, auto
from pathlib import Path
from pipe_communication import ComError, Coms, Communication

import csv
import pywintypes
import win32file
import win32pipe
import winerror
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer


log = logging.getLogger("siglip.watcher")

IMAGE_EXTENSIONS = frozenset({
    # Common formats
    ".jpg", ".jpeg", ".jpe", ".png", ".webp", ".gif", ".bmp",
    # Formats requiring additional Pillow support
    ".avif", ".heic", ".heif", ".jxl",
})

STABLE_POLLS_REQUIRED = 3       # unchanged polls before a file counts as finished
POLL_INTERVAL_SECONDS = 1.0
PIPE_BUFFER_SIZE = 65536

# (size, mtime_ns): changes whenever the file is written to.
Fingerprint = tuple[int, int]

# CreateFile errors meaning "the server isn't ready yet, try again".
_PIPE_NOT_READY = {winerror.ERROR_FILE_NOT_FOUND, winerror.ERROR_PIPE_BUSY}
_WAIT_RETRY = {winerror.ERROR_SEM_TIMEOUT, winerror.ERROR_FILE_NOT_FOUND}
WATCHING_MESSAGE = "Watching... Press Ctrl+C to stop."

DEFAULT_WATCH_PATHS = [
    Path.home() / "Downloads",
    Path.home() / "Pictures",
    Path.home() / "OneDrive/Pictures/Screenshots 1"
]


# -------------------------------------------------------------------
# Configuration
# -------------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    watch_paths: tuple[Path, ...]
    pipe_name: str
    connect_timeout_ms: int
    file_timeout_seconds: int
    settle_seconds: int         # files unmodified this long skip the stability polling
    log_path: Path | None       # None = don't write a log file
    cache_path: Path | None


class IndexerUnavailable(Exception):
    """The indexer server is shutting down or can't be reached."""


def parse_args() -> Config:
    p = argparse.ArgumentParser(description="SigLIP Downloads watcher")
    p.add_argument("--log", action="store_true",
                   help="also write the log to --log-path")
    p.add_argument("--log-path", type=Path,
                   default=Path(tempfile.gettempdir()) / "SigLIPWatcher.log")
    p.add_argument("--watch-path", type=Path, action="append", dest="watch_paths",
                   help="folder to watch; repeat for several (replaces the defaults)")
    p.add_argument("--pipe-name", default="SigLIPIndexer")
    p.add_argument("--connect-timeout-ms", type=int, default=5000)
    p.add_argument("--file-timeout-seconds", type=int, default=120)
    p.add_argument("--settle-seconds", type=int, default=10)
    args = p.parse_args()

    paths = args.watch_paths or DEFAULT_WATCH_PATHS
    normalized_paths = tuple(
        dict.fromkeys(Path(os.path.abspath(path)) for path in paths)
    )

    return Config(
        watch_paths=normalized_paths,
        pipe_name=args.pipe_name,
        connect_timeout_ms=args.connect_timeout_ms,
        file_timeout_seconds=args.file_timeout_seconds,
        settle_seconds=args.settle_seconds,
        log_path=args.log_path if args.log else None,
        cache_path=Path(".indexed_cache.psv")
    )


def configure_logging(log_path: Path | None) -> None:
    logging.addLevelName(logging.WARNING, "WARN")

    formatter = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_path is not None:
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))

    for handler in handlers:
        handler.setFormatter(formatter)
        log.addHandler(handler)

    log.setLevel(logging.INFO)
    log.propagate = False


# -------------------------------------------------------------------
# File helpers
# -------------------------------------------------------------------

def is_image(path: Path) -> bool:
    return path.suffix.lower() in IMAGE_EXTENSIONS


def can_open_for_reading(path: Path) -> bool:
    """
    False if another process has the file open for writing (or otherwise
    blocks readers). Other *readers* (antivirus, thumbnailers, viewers) are
    fine, since the indexer only needs to read the file.
    """
    try:
        handle = win32file.CreateFile(
            str(path),
            win32file.GENERIC_READ,
            win32file.FILE_SHARE_READ | win32file.FILE_SHARE_DELETE,
            None,
            win32file.OPEN_EXISTING,
            0,
            None,
        )
    except pywintypes.error:
        return False

    win32file.CloseHandle(handle)
    return True


# -------------------------------------------------------------------
# Named-pipe client
# -------------------------------------------------------------------

class IndexerClient:
    """Sends INDEX / DELETE commands to the indexer server."""

    ACCEPTED_RESPONSES = {
        "INDEX": frozenset({Coms.INDEX.response(), Coms.INDEX.response(1)}),
        "DELETE": frozenset({Coms.DELETE.response()}),
    }
    SHUTDOWN_RESPONSES = frozenset({Coms.SHUTDOWN.message(), Coms.SHUTDOWN.response()})
    SEARCH_RESPONSES = frozenset({Coms.SEARCH.response()})

    def __init__(self, pipe_name: str, connect_timeout_ms: int):
        self._pipe_path = rf"\\.\pipe\{pipe_name}"
        self._connect_timeout_ms = connect_timeout_ms

    def is_available(self) -> bool:
        """
        True if the pipe exists. WaitNamedPipe only probes: it does not
        connect, so it won't steal the server's single pipe instance.
        """
        try:
            win32pipe.WaitNamedPipe(self._pipe_path, 1)
            return True
        except pywintypes.error as e:
            # "Doesn't exist" means the server is gone; a timeout just
            # means it exists but is busy.
            return e.winerror != winerror.ERROR_FILE_NOT_FOUND

    def index(self, path: Path) -> bool:
        return self._send("INDEX", path)

    def delete(self, path: Path) -> bool:
        return self._send("DELETE", path)

    def _send(self, command: str, path: Path) -> bool:
        message = f"{command}|{path}"

        try:
            with self._connection() as pipe:
                log.info("Sending command to indexer: %s", message)
                response = self._request(pipe, message)
        except Exception as e:  # one bad file must not kill the watcher
            log.error("Failed to communicate with indexer for '%s': %s", path, e)
            return False

        if not response.strip():
            log.error("Indexer returned an empty response: %s", message)
            return False

        log.info("Indexer response: %s", response)

        if response in self.SHUTDOWN_RESPONSES:
            log.warning("Indexer is shutting down.")
            return False

        if response in self.ACCEPTED_RESPONSES[command]:
            return True

        if response.split("|")[0] in self.SEARCH_RESPONSES:
            return True

        log.warning("Indexer reported a failure: %s", response)
        return False

    @staticmethod
    def _request(pipe, message: str) -> str:
        win32file.WriteFile(pipe, (message + "\n").encode("utf-8"))

        try:
            _, data = win32file.ReadFile(pipe, PIPE_BUFFER_SIZE)
        except pywintypes.error as e:
            if e.winerror == winerror.ERROR_BROKEN_PIPE:
                return ""  # server hung up without replying (it hit an error)
            raise

        lines = data.decode("utf-8").splitlines()
        return lines[0] if lines else ""

    @contextmanager
    def _connection(self) -> Iterator:
        """Yields a connected pipe handle and always closes it (RAII-style)."""
        pipe = self._connect()
        try:
            win32pipe.SetNamedPipeHandleState(
                pipe, win32pipe.PIPE_READMODE_MESSAGE, None, None
            )
            yield pipe
        finally:
            win32file.CloseHandle(pipe)

    def _connect(self):
        """
        Opens the pipe, waiting up to the timeout for the server to create it
        or free an instance (it recreates the pipe after every client).
        """
        deadline = time.monotonic() + self._connect_timeout_ms / 1000

        while True:
            try:
                return win32file.CreateFile(
                    self._pipe_path,
                    win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                    0,
                    None,
                    win32file.OPEN_EXISTING,
                    0,
                    None,
                )
            except pywintypes.error as e:
                if e.winerror not in _PIPE_NOT_READY:
                    raise

            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                raise TimeoutError(f"Timed out connecting to {self._pipe_path}")

            try:
                win32pipe.WaitNamedPipe(self._pipe_path, remaining_ms)
            except pywintypes.error as e:
                if e.winerror not in _WAIT_RETRY:
                    raise
                time.sleep(0.05)  # pipe doesn't exist yet; don't spin


# -------------------------------------------------------------------
# Filesystem events
# -------------------------------------------------------------------

class Action(Enum):
    PROCESS = auto()
    DELETE = auto()


class _EventForwarder(FileSystemEventHandler):
    """
    Runs on watchdog's thread and only translates events into queue entries;
    all real work happens on the main thread. queue.Queue is thread-safe
    (think std::queue guarded by a mutex + condition variable).
    """

    def __init__(self, events: queue.Queue):
        super().__init__()
        self._events = events

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return

        match event.event_type:
            case "created" | "modified":
                self._events.put((Action.PROCESS, event.src_path))
            case "deleted":
                self._events.put((Action.DELETE, event.src_path))
            case "moved":
                # The old path is no longer valid in the database.
                self._events.put((Action.DELETE, event.src_path))
                self._events.put((Action.PROCESS, event.dest_path))


# -------------------------------------------------------------------
# Watcher
# -------------------------------------------------------------------

class ImageWatcher:
    def __init__(self, cfg: Config, client: IndexerClient):
        self._cfg = cfg
        self._client = client
        self._events: queue.Queue[tuple[Action, str]] = queue.Queue()
        # Successfully indexed files and their last-known fingerprints.
        # Keys are case-normalized because Windows paths are case-insensitive.
        self._indexed: dict[str, Fingerprint] = {}

        file_path = self._cfg.cache_path
        if file_path is not None and file_path.is_file():
            has_duplicate_paths = False
            with open(file_path, mode="r", newline="", encoding="utf-8") as file:
                reader = csv.reader(file, delimiter="|")
                next(reader, None)  # skip header
                for row in reader:
                    try:
                        key = row[0]
                        fingerprint = (int(row[1]), int(row[2]))
                    except (IndexError, ValueError):
                        continue   # skip malformed lines
                    has_duplicate_paths |= key in self._indexed
                    self._indexed[key] = fingerprint
            if has_duplicate_paths:
                self._save_cache()

    def _save_cache(self) -> None:
        cache_path = self._cfg.cache_path
        if cache_path is None:
            return

        temp_path = cache_path.with_name(f"{cache_path.name}.tmp")
        with open(temp_path, "w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file, delimiter="|")
            writer.writerow(("path", "size", "mtime_ns"))
            for path, (size, mtime_ns) in self._indexed.items():
                writer.writerow((path, size, mtime_ns))
        os.replace(temp_path, cache_path)

    def run(self) -> None:
        log.info("Starting SigLIP watcher.")
        for folder in self._cfg.watch_paths:
            log.info("Watching: %s", folder)
        log.info("Named pipe: %s", self._cfg.pipe_name)

        # Start watching before scanning so changes during startup aren't missed.
        observer = Observer()
        forwarder = _EventForwarder(self._events)
        for folder in self._cfg.watch_paths:
            observer.schedule(forwarder, str(folder), recursive=False)
        observer.start()

        try:
            self._scan_existing()
            log.info(WATCHING_MESSAGE)
            self._event_loop()
        except KeyboardInterrupt:
            pass
        finally:
            log.info("Stopping watcher...")
            observer.stop()
            observer.join()
            log.info("Watcher stopped.")

    # ---- startup ------------------------------------------------------

    def _scan_existing(self) -> None:
        log.info("Scanning existing images...")

        for folder in self._cfg.watch_paths:
            entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
            for path in entries:
                if is_image(path) and path.is_file():
                    self._process_image(path)

        log.info("Initial scan complete.")

    # ---- event loop ---------------------------------------------------

    def _event_loop(self) -> None:
        while True:
            try:
                batch = [self._events.get(timeout=1)]
            except queue.Empty:
                if not self._client.is_available():
                    raise IndexerUnavailable("Indexer pipe no longer exists.")
                continue

            # Collect everything that has queued up before processing it.
            while not self._events.empty():
                batch.append(self._events.get_nowait())

            to_delete, to_process = self._dedupe(batch)

            # Process deletions first, then additions/modifications.
            for path in to_delete:
                self._process_deleted(Path(path))
            for path in to_process:
                self._process_image(Path(path))
            
            if to_delete or to_process:
                log.info(WATCHING_MESSAGE)
    

    @staticmethod
    def _dedupe(batch: list[tuple[Action, str]]) -> tuple[list[str], list[str]]:
        """Case-insensitive, order-preserving de-duplication per action."""
        deletes: dict[str, str] = {}
        processes: dict[str, str] = {}

        for action, path in batch:
            target = deletes if action is Action.DELETE else processes
            target.setdefault(os.path.normcase(path), path)

        return list(deletes.values()), list(processes.values())

    # ---- per-file work ------------------------------------------------

    def _process_image(self, path: Path) -> None:
        if not is_image(path):
            return

        log.info("Detected image: %s", path)

        fingerprint = self._wait_until_ready(path)
        if fingerprint is None:
            log.warning("File did not become available: %s", path)
            return

        key = os.path.normcase(path)

        # Skip files that have already been indexed without changes.
        if self._indexed.get(key) == fingerprint:
            log.info("Skipping unchanged image: %s", path)
            return

        if self._client.index(path):
            self._indexed[key] = fingerprint
            self._save_cache()
            log.info("Successfully submitted image: %s", path)
        else:
            log.error("Image indexing failed: %s", path)

    def _process_deleted(self, path: Path) -> None:
        if not is_image(path):
            return

        log.info("Detected deleted image: %s", path)

        # Forget the local fingerprint even if the database request fails.
        self._indexed.pop(os.path.normcase(path), None)
        self._save_cache()

        if self._client.delete(path):
            log.info("Successfully submitted deletion: %s", path)
        else:
            log.error("Image deletion failed: %s", path)


    def _wait_until_ready(self, path: Path) -> Fingerprint | None:
        """
        Blocks until the file has finished being written, then returns its
        fingerprint. Returns None if it disappears or never settles within
        the timeout.

        "Finished" means it can be opened for reading AND either hasn't been
        modified for `settle_seconds` (so old files are accepted immediately)
        or has been unchanged for several consecutive polls (so files that
        are still being downloaded/copied are left alone).
        """
        deadline = time.monotonic() + self._cfg.file_timeout_seconds
        previous: Fingerprint | None = None
        stable_polls = 0

        while time.monotonic() < deadline:
            try:
                st = path.stat()
            except FileNotFoundError:
                return None
            except OSError:
                stable_polls = 0
            else:
                current = (st.st_size, st.st_mtime_ns)
                stable_polls = stable_polls + 1 if current == previous else 0
                previous = current

                settled = time.time() - st.st_mtime >= self._cfg.settle_seconds
                if settled or stable_polls >= STABLE_POLLS_REQUIRED:
                    if can_open_for_reading(path):
                        return current
                    stable_polls = 0

            time.sleep(POLL_INTERVAL_SECONDS)

        return None


# -------------------------------------------------------------------
# Entry point
# -------------------------------------------------------------------

def run(cfg: Config) -> None:
    configure_logging(cfg.log_path)

    for folder in cfg.watch_paths:
        if not folder.is_dir():
            log.warning("Skipping missing watch folder: %s", folder)

    cfg = replace(
        cfg,
        watch_paths=tuple(folder for folder in cfg.watch_paths if folder.is_dir()),
    )
    if not cfg.watch_paths:
        raise FileNotFoundError("None of the watch folders exist.")

    if cfg.log_path is not None:
        log.info("Logging enabled. Log file: %s", cfg.log_path)

    client = IndexerClient(cfg.pipe_name, cfg.connect_timeout_ms)
    ImageWatcher(cfg, client).run()


def main() -> None:
    run(parse_args())


if __name__ == "__main__":
    main()
