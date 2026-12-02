
class Communication:
    def __init__(self, message: str, response: list[str]):
        self.msg = message
        self.response = response

    def message(self):
        return self.msg

    def response(self, index=0):
        return self.response[index]


class Coms:
    SHUTDOWN = Communication("SHUTDOWN", ["SHUTTING_DOWN"])
    INDEX = Communication("INDEX|", ["INDEXED", "ALREADY_INDEXED"])
    DELETE = Communication("DELETE|", ["DELETED"])
    SEARCH = Communication("SEARCH|", ["SEARCHED"])


class ComError:
    ERROR__FILE_NOT_FOUND = "ERROR__FILE_NOT_FOUND"
    ERROR__BAD_FILE = "ERROR__BAD_FILE"
    ERROR__UNKNOWN_COMMAND = "ERROR__UNKNOWN_COMMAND"
