#!/bin/sh
python -c "import http.server, os, socketserver; port = int(os.environ.get('PORT', '10000')); class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'OK')
    def log_message(self, *args):
        pass
socketserver.TCPServer(('0.0.0.0', port), H).serve_forever()" &
python Personal_Moodle.py
