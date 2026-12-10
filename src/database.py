import sqlite3
import threading
from model import ImageInfo, ImageIndexer, embedding2bytes
import numpy as np
from pipe_communication import ComError, Coms, Communication
from search import Query


class Database:
    def __init__(self, database_path=r"C:\Program Files\PhotoFinder\database\images.db"):
        self.path = database_path
        self._local = threading.local()      # per-thread sqlite connections
        self._cache_lock = threading.Lock()  # guards _image_cache / _text_cache

        self.connection.execute("""
        CREATE TABLE IF NOT EXISTS images (
            id        INTEGER PRIMARY KEY,
            path      TEXT UNIQUE NOT NULL,
            width     INTEGER     NOT NULL,
            height    INTEGER     NOT NULL,
            file_size INTEGER     NOT NULL,
            format    TEXT        NOT NULL,
            image_embedding BLOB  NOT NULL,
            sha256    TEXT        NOT NULL,
            raw_text  TEXT        NOT NULL,
            text_embedding BLOB   NOT NULL
        )
        """)
        self.connection.execute("PRAGMA journal_mode=WAL")  # persists in the db file, once is enough
        self._image_cache = None
        self._text_cache = None

    @property
    def connection(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._local.conn = sqlite3.connect(self.path, timeout=30)
        return conn

    
    def add_image(self, image_info: ImageInfo):
        sql = """
        INSERT INTO images (path, width, height, file_size, format, image_embedding, sha256, raw_text, text_embedding) 
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) 
        ON CONFLICT (path) DO UPDATE SET
            width = excluded.width,
            height = excluded.height,
            file_size = excluded.file_size,
            format = excluded.format,
            image_embedding = excluded.image_embedding,
            sha256 = excluded.sha256,
            raw_text = excluded.raw_text,
            text_embedding = excluded.text_embedding;
        """
        row_data = image_info.as_tuple()
        cursor = self.connection.execute(sql, row_data)
        self.connection.commit()

        with self._cache_lock:
            self._image_cache = None
            self._text_cache = None

        if cursor.rowcount == 0:
            return Coms.INDEX.response(1)
        else:
            return Coms.INDEX.response()

    def get_image_by_sha256(self, sha256) -> ImageInfo | None:
        cursor = self.connection.execute(
            "SELECT path, width, height, file_size, format, image_embedding, sha256, raw_text, text_embedding FROM images WHERE sha256 = ? LIMIT 1",
            (sha256,)
        )
        
        row = cursor.fetchone()
        if row is None:
            return None
        
        return ImageInfo(*row)

    def get_image_by_path(self, path) -> ImageInfo | None:
        cursor = self.connection.execute(
            "SELECT path, width, height, file_size, format, image_embedding, sha256, raw_text, text_embedding FROM images WHERE path = ? LIMIT 1",
            (path.lower(),)
        )
        
        row = cursor.fetchone()
        if row is None:
            return None
        
        return ImageInfo(*row)

    
    def get_image_by_id(self, id) -> ImageInfo | None:

        cursor = self.connection.execute(
            "SELECT path, width, height, file_size, format, image_embedding, sha256, raw_text, text_embedding FROM images WHERE id = ? LIMIT 1",
            (id,)
        )

        row = cursor.fetchone()
        if row is None:
            return None
        
        return ImageInfo(*row)


    def get_all_image_embeddings(self, ids=None) -> list:
        return self._fetch_embeddings("image_embedding", ids)

    def get_all_text_embeddings(self, ids=None) -> list:
        return self._fetch_embeddings("text_embedding", ids)

    def _fetch_embeddings(self, column, ids=None):
        if ids is None:
            return self.connection.execute(f"SELECT id, {column} FROM images ORDER BY id").fetchall()
        rows = []
        for i in range(0, len(ids), 500):   # chunk: SQLite caps the number of ? parameters
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            rows += self.connection.execute(
                f"SELECT id, {column} FROM images WHERE id IN ({marks}) ORDER BY id", chunk
            ).fetchall()
        return rows

    def get_all_raw_text(self) -> tuple:
        cursor = self.connection.execute("SELECT id, raw_text FROM images")
        return cursor.fetchall()

    def get_blank_text_ids(self) -> np.ndarray:
        rows = self.connection.execute("SELECT id FROM images WHERE TRIM(raw_text) = ''").fetchall()
        return np.array([r[0] for r in rows], dtype=np.int64)

    def search_raw_text(self, search_term: str) -> list[int]:
        escaped = search_term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        
        cursor = self.connection.execute(
            "SELECT id FROM images WHERE raw_text LIKE ? ESCAPE '\\'",
            (pattern,)
        )
        return [row[0] for row in cursor.fetchall()]


    def _build_matrix(self, fetch_fn):
            rows = fetch_fn()
            if not rows:
                return (np.empty(0, dtype=np.int64),
                        np.empty((0, 0), dtype=np.float32))
            
            ids = np.array([r[0] for r in rows], dtype=np.int64)
            blob = b"".join(r[1] for r in rows)
            dim = len(rows[0][1]) // 4
            matrix = np.frombuffer(blob, dtype=np.float32).reshape(-1, dim)
            
            # L2-normalize once when building the cache
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            matrix = matrix / norms
            
            return (ids, matrix)
    
    
    def _get_image_matrix(self, ids=None):
        if ids is not None:
            return self._build_matrix(lambda: self.get_all_image_embeddings(ids))
        with self._cache_lock:
            if self._image_cache is None:
                self._image_cache = self._build_matrix(self.get_all_image_embeddings)
            return self._image_cache

    def _get_text_matrix(self, ids=None):
        if ids is not None:
            return self._build_matrix(lambda: self.get_all_text_embeddings(ids))
        with self._cache_lock:
            if self._text_cache is None:
                self._text_cache = self._build_matrix(self.get_all_text_embeddings)
            return self._text_cache

    # def search_for_image_embed(self, text_embedding, return_count=1):
    #     ids, matrix = self._get_image_matrix()
    #     if len(ids) == 0:
    #         return None

    #     query = np.frombuffer(text_embedding, dtype=np.float32).copy()
    #     query /= np.linalg.norm(query)

    #     scores = matrix @ query # cosine similarity, shape (N,)

    #     if return_count == 1:
    #         best = int(np.argmax(scores))
    #         image = self.get_image_by_id(int(ids[best]))
    #         return image, float(scores[best])

    #     return_count = min(return_count, len(scores))
    #     top = np.argpartition(scores, -return_count)[-return_count:]          # O(N), unordered top k
    #     top = top[np.argsort(scores[top])[::-1]]        # sort only those k
    #     return [(self.get_image_by_id(int(ids[i])), float(scores[i])) for i in top]

    def search(self, query: Query, indexer: ImageIndexer, return_count=5):
        if return_count <= 0:
            return None
        
        raw_text_results = None
        if query.text_exact is not None:
            raw_text_results = self.search_raw_text(query.text_exact)
            if len(raw_text_results) == 0:
                return None

        ids, image_matrix = self._get_image_matrix(raw_text_results)
        ids, text_matrix = self._get_text_matrix(raw_text_results)
        if len(ids) == 0:
            return None

        image_embed_scores = None
        text_embed_scores = None

        if query.image_text_embed is not None:
            image_text_embed = np.frombuffer(embedding2bytes(indexer.get_text_embedding(query.image_text_embed)), dtype=np.float32).copy()
            if not np.any(image_text_embed):
                image_text_embed = None
            else:
                image_text_embed /= np.linalg.norm(image_text_embed)
                image_embed_scores = image_matrix @ image_text_embed # cosine similarity, shape (N,)

        if query.text_text_embed is not None:
            text_text_embed = np.frombuffer(embedding2bytes(indexer.get_text_embedding(query.text_text_embed)), dtype=np.float32).copy()
            if not np.any(text_text_embed):
                text_text_embed = None
            else:
                text_text_embed /= np.linalg.norm(text_text_embed)
                text_embed_scores = text_matrix @ text_text_embed
                # Images with no OCR text all share the embedding of "", which can outscore real matches.
                # -1.0 is the cosine minimum, so they sink to the bottom (and avoid inf when averaging).
                text_embed_scores[np.isin(ids, self.get_blank_text_ids())] = -1.0

        scores = None
        if image_embed_scores is not None and text_embed_scores is not None:
            scores = (image_embed_scores + text_embed_scores) / 2
        elif image_embed_scores is not None:
            scores = image_embed_scores
        elif text_embed_scores is not None:
            scores = text_embed_scores

        if scores is None:
            if raw_text_results is None:
                return None
            return [(self.get_image_by_id(i), 1.0) for i in raw_text_results[:return_count]]


        if return_count == 1:
            best = int(np.argmax(scores))
            image = self.get_image_by_id(int(ids[best]))
            return [(image, float(scores[best]))]

        return_count = min(return_count, len(scores))
        top = np.argpartition(scores, -return_count)[-return_count:]          # O(N), unordered top k
        top = top[np.argsort(scores[top])[::-1]]        # sort only those k
        return [(self.get_image_by_id(int(ids[i])), float(scores[i])) for i in top]

    
    def delete_image(self, path):
        cursor = self.connection.execute("DELETE FROM images WHERE path = ?", (path.lower(),))
        self.connection.commit()
        with self._cache_lock:
            self._image_cache = None
            self._text_cache = None
        return cursor.rowcount > 0


    def close(self):
        # Only closes the calling thread's connection (sqlite3 enforces the thread check on close too).
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            del self._local.conn