import sys
import time
import pywintypes
import copy as cpy
import win32file
import win32pipe
import winerror
from pipe_communication import ComError, Coms, Communication


PIPE_NAME = r"\\.\pipe\SigLIPSearch"
CONNECT_TIMEOUT_MS = 5000
PIPE_BUFFER_SIZE = 65536

PIPE_NOT_READY = {
    winerror.ERROR_FILE_NOT_FOUND,
    winerror.ERROR_PIPE_BUSY
}

WAIT_RETRY = {
    winerror.ERROR_SEM_TIMEOUT,
    winerror.ERROR_FILE_NOT_FOUND
}


def extract_by_delimeter(query, delimeter) -> tuple[str, str | None]:
    result = None   # None (not "") so callers can tell "delimiter not used" from "empty"
    clobber = query.split(delimeter)
    if len(clobber) == 1 and delimeter in clobber:
        prop = clobber[0]
    elif len(clobber) == 2:
        if clobber[0] == delimeter:
            result = clobber[0]
            clobber.pop(0)
        else:
            result = clobber[1]
            clobber.pop(1)
    elif len(clobber) == 3:
        result = clobber[1]
        # remove space at end of first section so that result doesn't have two spaces next to each other
        clobber[0] = clobber[0].rstrip(" ")
        clobber.pop(1)  # remove the delimited part so it doesn't leak into the remaining query
    clobber = "".join(clobber).lstrip(" ")
    return clobber, (result or None)


class Query:
    """
    Stores all as str
    """
    def __init__( self, image_text_embed: str | None=None,
                  image_image_embed: str | None=None,
                  image_exact: str | None=None,
                  text_text_embed: str | None=None,
                  text_exact: str | None=None ):
        self.image_text_embed = image_text_embed
        self.image_image_embed = image_image_embed
        self.image_exact = image_exact
        self.text_text_embed = text_text_embed
        self.text_exact = text_exact
    TEXT_EXACT_D = '"'
    TEXT_EMBED_D = "*"


def parse_query(query: str) -> Query:
    result: Query = Query()

    clobber = query

    # TODO: Test and check code for this part
    clobber, result.text_exact = extract_by_delimeter(clobber, result.TEXT_EXACT_D)
    clobber, result.text_text_embed = extract_by_delimeter(clobber, result.TEXT_EMBED_D)
    result.image_text_embed = clobber or None
    return result

def connect():
    deadline = time.monotonic() + CONNECT_TIMEOUT_MS / 1000

    while True:
        try:
            pipe = win32file.CreateFile(
                PIPE_NAME,
                win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                0,
                None,
                win32file.OPEN_EXISTING,
                0,
                None
            )

            win32pipe.SetNamedPipeHandleState(
                pipe,
                win32pipe.PIPE_READMODE_MESSAGE,
                None,
                None
            )

            return pipe

        except pywintypes.error as e:
            if e.winerror not in PIPE_NOT_READY:
                raise

        remaining = int((deadline - time.monotonic()) * 1000)

        if remaining <= 0:
            raise TimeoutError(f"Timed out connecting to {PIPE_NAME}")

        try:
            win32pipe.WaitNamedPipe(PIPE_NAME, remaining)
        except pywintypes.error as e:
            if e.winerror not in WAIT_RETRY:
                raise

            time.sleep(0.05)


def search(query):
    # The server serves one message per connection and then disconnects,
    # so open a fresh connection for every query.
    pipe = connect()
    try:
        message = f"{Coms.SEARCH.message()}{query}\n"
        win32file.WriteFile(pipe, message.encode("utf-8"))

        _, response = win32file.ReadFile(pipe, PIPE_BUFFER_SIZE)

        return response.decode("utf-8").strip()
    finally:
        win32file.CloseHandle(pipe)


def main():
    print("Enter search queries (type '.exitsearch' to quit).\n")

    while True:
        query = input("Search> ").strip()

        if query.lower() in (".exitsearch",):
            break

        if not query:
            continue

        try:
            response = search(query)
            if response == "NO_RESULTS":
                print("  No results.")
            elif response.startswith(Coms.SEARCH.response()):
                paths = response[len(Coms.SEARCH.response()):].splitlines()
                if paths:
                    for path in paths:
                        print(f"  {path}")
                else:
                    print("  No results.")
            else:
                print(f"Search failed: unexpected response: {response}\n")

        except (pywintypes.error, TimeoutError) as e:
            # One failed query shouldn't end the session; the next one reconnects.
            print(f"Search failed: {e}\n")


if __name__ == "__main__":
    main()