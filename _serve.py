import http.server, socketserver, threading, os
from pathlib import Path
root = Path(r"D:\GAG Project\imajic pro\public\static\models")
os.chdir(root)
class H(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
httpd = socketserver.TCPServer(("127.0.0.1", 8765), H)
t = threading.Thread(target=httpd.serve_forever, daemon=True)
t.start()
print("serving", root)
# quick self test
import urllib.request
req = urllib.request.Request("http://127.0.0.1:8765/real_esrgan_x4plus_fp16.onnx", method="HEAD")
r = urllib.request.urlopen(req, timeout=5)
print(r.status, r.headers.get("Content-Length"))
# keep alive briefly for browser to fetch? no, process exits; so not suitable
httpd.shutdown()
