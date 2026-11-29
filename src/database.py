import sqlite3
from model import ImageInfo

class Database:
    def __init__(self, database_path=r"C:\SCRIPTS\database\images.db"):
        self.connection = sqlite3.connect(database_path)
        self.connection.execute("""
        CREATE TABLE IF NOT EXISTS images (
            id INTEGER PRIMARY KEY,
            path TEXT UNIQUE NOT NULL,
            width INTEGER NOT NULL,
            height INTEGER NULL,
            file_size INTEGER,
            format TEXT NOT NULL,
            embedding BLOB NOT NULL,
            sha256 TEXT NOT NULL
        )
        """)

    
    def add_image(self, image_info: ImageInfo):
        sql = "INSERT OR IGNORE INTO images (path, width, height, file_size, format, embedding, sha256) VALUES (?, ?, ?, ?, ?, ?, ?)"
        row_data = image_info.as_tuple()
        cursor = self.connection.execute(sql, row_data)
        self.connection.commit()

        if cursor.rowcount == 0:
            return "ALREADY_INDEXED"
        else:
            return "INDEXED"


    def get_image_by_path(self, path) -> ImageInfo | None:
        cursor = self.connection.execute(
            "SELECT path, width, height, file_size, format, embedding, sha256 FROM images WHERE path = ? LIMIT 1",
            (path,)
        )
        
        row = cursor.fetchone()
        if row is None:
            return None
        
        return ImageInfo(*row)

    
    def get_image_by_id(self, id) -> ImageInfo | None:

        cursor = self.connection.execute(
            "SELECT path, width, height, file_size, format, embedding, sha256 FROM images WHERE id = ? LIMIT 1",
            (id,)
        )

        row = cursor.fetchone()
        if row is None:
            return None
        
        return ImageInfo(*row)


    def get_all_embeddings(self) -> tuple:
        cursor = self.connection.execute("SELECT id, embedding FROM images")
        return cursor.fetchall()

    
    def delete_image(self, path):
        cursor = self.connection.execute("DELETE FROM images WHERE path = ?", (path,))
        self.connection.commit()
        return cursor.rowcount > 0


    def close(self):
        self.connection.close()