import socket, threading, time
class Src:
    """my own MJPEG server: one thread per connection, mode 'run' | 'close' | 'silent'"""
    def __init__(self, fps=30, length=True, port=0):
        self.fps, self.length, self.mode = fps, length, "run"
        self.sent = 0; self.frames = []; self.conns = 0; self.open = 0
        self.s = socket.socket(); self.s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.s.bind(("127.0.0.1", port)); self.s.listen(8); self.port = self.s.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.port}/s"
    def accept(self):
        while True:
            try: c, _ = self.s.accept()
            except OSError: return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()
    def serve(self, c):
        self.conns += 1; self.open += 1
        try:
            c.recv(4096)
            if self.mode == "close": return
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\n\r\n")
            t = time.monotonic(); i = 0
            while True:
                if self.mode == "close": return
                if self.mode == "silent": time.sleep(0.1); t = time.monotonic(); i = 0; continue
                j = b"\xff\xd8" + str(self.sent).encode() + b"\r\n\x00" * 50 + b"\xff\xd9"
                h = b"--frame\r\nContent-Type: image/jpeg\r\n" + (b"Content-Length: %d\r\n" % len(j) if self.length else b"")
                self.frames.append(j); self.sent += 1
                c.sendall(h + b"\r\n" + j + b"\r\n")
                i += 1; time.sleep(max(0, t + i / self.fps - time.monotonic()))
        except OSError: pass
        finally: self.open -= 1; c.close()
