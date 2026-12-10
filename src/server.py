import win32pipe
import win32file
import pywintypes
import traceback
import threading
from model import ImageIndexer, embedding2bytes
from database import Database
from pipe_communication import ComError, Coms, Communication
from search import Query, parse_query


INDEX_PIPE_NAME = r"\\.\pipe\SigLIPIndexer"
SEARCH_PIPE_NAME = r"\\.\pipe\SigLIPSearch"

def create_named_pipe(pipe_name):
    return win32pipe.CreateNamedPipe(
        pipe_name,
        win32pipe.PIPE_ACCESS_DUPLEX,     # both programs can read and write
        win32pipe.PIPE_TYPE_MESSAGE |     # write mode. vvvvvvvvvv
        win32pipe.PIPE_READMODE_MESSAGE | # read mode.  treat data as messages and not just byte stream
        win32pipe.PIPE_WAIT,              # blocking operations
        1,          # Maximum simultaneous instances
        4096,       # Output buffer
        65536,      # Input buffer
        0,          # Default timeout
        None        # Default security attributes
    )


def wait_for_connection(pipe):
    try:
        win32pipe.ConnectNamedPipe(pipe, None)
    except pywintypes.error as e:
        if e.winerror != 535:  # ERROR_PIPE_CONNECTED, someone else connected to the pipe so it's okay
            raise


def receive_message(pipe):
    _, data = win32file.ReadFile(pipe, 65536)
    return data.decode("utf-8")


def send_message(pipe, message, terminate=True):
    if terminate:
        win32file.WriteFile(pipe, (message + "\n").encode("utf-8"))
    else:
        win32file.WriteFile(pipe, message.encode("utf-8"))


def index_worker(model, model_lock: threading.Lock, running: threading.Event, database):
    while running.is_set():
        pipe = create_named_pipe(INDEX_PIPE_NAME)

        print("created index pipe")

        try:
            print("Waiting for connection with index pipe...")
            wait_for_connection(pipe)
            print("Connected to index pipe!")


            message = receive_message(pipe).strip()
            print(f"Received message: {message!r}", flush=True)

            if message == Coms.SHUTDOWN.message:
                send_message(pipe, Coms.SHUTDOWN.response())
                running.clear()

            elif message.startswith(Coms.INDEX.message()):
                image_path = message[6:]

                # check to see if image is already in database
                with model_lock:
                    image_sha256 = model.get_sha256(image_path)
                
                if image_sha256 is None:
                    send_message(pipe, ComError.ERROR__FILE_NOT_FOUND)

                else:
                    # If exact image is not in database
                    if database.get_image_by_sha256(image_sha256) is None or database.get_image_by_path(image_path) is None:
                        with model_lock:
                            image_info = model.index_image(image_path)
                        
                        if image_info is None:
                            send_message(pipe, ComError.ERROR__BAD_FILE)
                        else:
                            result = database.add_image(image_info)
                            send_message(pipe, Coms.INDEX.response())
                    else:
                        send_message(pipe, Coms.INDEX.response(1))

            elif message.startswith(Coms.DELETE.message()): # responses: DELETED | NOT_FOUND
                image_path = message[7:]
                if database.delete_image(image_path):
                    send_message(pipe, Coms.DELETE.response())
                else:
                    send_message(pipe, ComError.ERROR__FILE_NOT_FOUND)

            else:
                send_message(pipe, ComError.ERROR__UNKNOWN_COMMAND)

        
        except Exception as e:
            print(f"ERROR: {type(e).__name__}: {e}", flush=True)
            traceback.print_exc()

        finally:
            try:
                win32pipe.DisconnectNamedPipe(pipe)
            except pywintypes.error:
                pass

            win32file.CloseHandle(pipe)
            print("Closed pipe")



def search_worker(model: ImageIndexer, model_lock: threading.Lock, running: threading.Event, database: Database):
    result_count = 5

    while running.is_set():
        pipe = create_named_pipe(SEARCH_PIPE_NAME)

        print("created search pipe")

        try:
            print("Waiting for connection with search pipe...")
            wait_for_connection(pipe)
            print("Connected to search pipe!")
            

            message = receive_message(pipe).replace("\n", "")
            print(f"Received message: {message!r}", flush=True)

            if message == Coms.SHUTDOWN.message:
                send_message(pipe, Coms.SHUTDOWN.response())
                running.clear()

            elif message.startswith(Coms.SEARCH.message()):
                raw_query = message[7:]
                print(raw_query)
                if ".setresultcount" in raw_query:
                    try:
                        result_count = int(raw_query.replace(".setresultcount", "").strip())
                    except ValueError:
                        pass
                else:
                    query = parse_query(raw_query)

                    with model_lock:
                        results = database.search(query, model, result_count)
                    
                    if results is not None:
                        response = "\n".join(image.path for image, _score in results)
                        send_message(pipe, f"{Coms.SEARCH.response()}{response}")
                    else:
                        # Always answer, otherwise the client's ReadFile fails when we disconnect.
                        # Swap this literal for a constant in pipe_communication if you have one.
                        print("NO RESULTS")
                        send_message(pipe, "NO_RESULTS")

            else:
                send_message(pipe, ComError.ERROR__UNKNOWN_COMMAND)

        
        except Exception as e:
            print(f"ERROR: {type(e).__name__}: {e}", flush=True)
            traceback.print_exc()

        finally:
            try:
                win32pipe.DisconnectNamedPipe(pipe)
            except pywintypes.error:
                pass

            win32file.CloseHandle(pipe)
            print("Closed pipe")



def main():
    print("Loading models")
    model = ImageIndexer()
    print("Loaded models")
    database = Database()
    print("Loaded Indexer")
    running = True
    result_count: int = 5

    running = threading.Event()
    running.set()

    model_lock = threading.Lock()

    index_thread = threading.Thread(
        target=index_worker,
        args=(model, model_lock, running, database)
    )

    search_thread = threading.Thread(
        target=search_worker,
        args=(model, model_lock, running, database)
    )
    index_thread.start()
    search_thread.start()

    index_thread.join()
    search_thread.join()

    # while True:
    #     query = input("Search Query:  ")
    #     results = database.search_for_image_embed(embedding2bytes(indexer.get_text_embedding(query)), return_count=5)
    #     output = [(results[i][0].path, results[i][1]) for i in range(5)]
    #     print(output)
    

if __name__ == "__main__":
    print("Starting pipe server...")
    main()
print("done")