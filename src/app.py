import threading
import time

import folderwatcher


def main() -> None:
    config = folderwatcher.parse_args()
    import server

    server_thread = threading.Thread(
        target=server.main,
        name="SigLIP server",
        daemon=True,
    )
    server_thread.start()

    client = folderwatcher.IndexerClient(config.pipe_name, config.connect_timeout_ms)
    while server_thread.is_alive():
        if client.is_available():
            folderwatcher.run(config)
            return
        time.sleep(0.1)

    raise RuntimeError("Server stopped before its indexer pipe became available.")


if __name__ == "__main__":
    main()
