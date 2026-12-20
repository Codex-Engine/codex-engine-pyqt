class NewlineFilter:
    def __init__(self):
        self.buffer = ""
        self.depth = 0

    def reset(self):
        self.buffer = ""
        self.depth = 0

    def insert_char(self, c):
        self.buffer += c
        # FIXME(ari): The receive loop only checks this return value. Even after
        # a newline, completed() is never consulted and the buffer keeps growing.
        return False

    def completed(self):
        if '\n' in self.buffer:
            return True
        return False