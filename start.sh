#!/bin/sh
python -c "import http.server, os, socketserver, threading; p=int(os.environ.get('PORT','10000')); h=type('H',(http.server.BaseHTTPRequestHandler,),{'do_GET':lambda s:(s.send_response(200),s.end_headers(),s.wfile.write(b'OK')),'log_message':lambda *a:None}); threading.Thread(target=lambda:socketserver.TCPServer(('0.0.0.0',p),h).serve_forever(),daemon=True).start()"
exec python Personal_Moodle.py
