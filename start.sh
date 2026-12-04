#!/bin/sh
python -c "import http.server, os, socketserver, threading; p=int(os.environ.get('PORT','10000')); threading.Thread(target=lambda: socketserver.TCPServer(('0.0.0.0',p), http.server.BaseHTTPRequestHandler).serve_forever(), daemon=True).start(); import time; time.sleep(999999)" &
python Personal_Moodle.py
