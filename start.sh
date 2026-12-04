#!/bin/sh
python -c "
import http.server, os, socketserver, threading

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.end_headers()
        self.wfile.write(b'OK')
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()
    def log_message(self, format, *args):
        pass

class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True

port = int(os.environ.get('PORT', '10000'))
server = ReusableTCPServer(('0.0.0.0', port), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
import time
while True:
    time.sleep(3600)
" &
exec python Personal_Moodle.py
