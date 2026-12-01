import win32pipe
import win32file
import pywintypes
import traceback
from model import ImageIndexer, embedding2bytes
from database import Database


PIPE_NAME = r"\\.\pipe\SigLIPIndexer"

def create_named_pipe():
    return win32pipe.CreateNamedPipe(
        PIPE_NAME,
        win32pipe.PIPE_ACCESS_DUPLEX,     # both programs can read and write
        win32pipe.PIPE_TYPE_MESSAGE |     # write mode. vvvvvvvvvv
        win32pipe.PIPE_READMODE_MESSAGE | # read mode.  treat data as messages and not just byte stream
        win32pipe.PIPE_WAIT,              # blocking operations
        1,          # Maximum simultaneous instances
        4096,       # Output buffer
        4096,       # Input buffer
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
    _, data = win32file.ReadFile(pipe, 4096)
    return data.decode("utf-8")


def send_message(pipe, message, terminate=True):
    if terminate:
        win32file.WriteFile(pipe, (message + "\n").encode("utf-8"))
    else:
        win32file.WriteFile(pipe, message.encode("utf-8"))


def main():
    indexer = ImageIndexer()
    database = Database()
    print("Loaded Indexer")
    running = True

    # while True:
    #     query = input("Search Query:  ")
    #     results = database.search_for_image_embed(embedding2bytes(indexer.get_text_embedding(query)), return_count=5)
    #     output = [(results[i][0].path, results[i][1]) for i in range(5)]
    #     print(output)

    while running:
        pipe = create_named_pipe()
        print("created pipe")

        try:
            print("Waiting for connection...")
            wait_for_connection(pipe)
            print("Connected!")

            message = receive_message(pipe).strip()
            print(f"Received message: {message!r}", flush=True)

            if message == "SHUTDOWN":
                send_message(pipe, "SHUTTING_DOWN")
                running = False

            elif message.startswith("INDEX|"):
                image_path = message[6:]

                # check to see if image is already in database
                image_sha256 = indexer.get_sha256(image_path)
                if image_sha256 is None:
                    send_message(pipe, "ERROR__FILE_NOT_FOUND")
                # If exact image is not in database
                if database.get_image_by_sha256(image_sha256) is None or database.get_image_by_path(image_path) is None:
                    image_info = indexer.index_image(image_path)
                    if image_info is None:
                        send_message(pipe, "ERROR__BAD_FILE")
                    else:
                        result = database.add_image(image_info)
                        send_message(pipe, "INDEXED")
                else:
                    send_message(pipe, "ALREADY_INDEXED")

            elif message.startswith("DELETE|"): # responses: DELETED | NOT_FOUND
                image_path = message[7:]
                
                if database.delete_image(image_path):
                    send_message(pipe, "DELETED")
                else:
                    send_message(pipe, "ERROR__FILE_NOT_FOUND")
                    
            else:
                send_message(pipe, "ERROR__UNKNOWN_COMMAND")

       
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

if __name__ == "__main__":
    print("Starting pipe server...")
    main()
print("done")
