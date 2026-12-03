FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium

COPY . .

CMD ["sh", "-c", "python -c \"import http.server, os, socketserver, threading; port=int(os.getenv('PORT','10000')); threading.Thread(target=lambda: socketserver.TCPServer(('0.0.0.0', port), http.server.SimpleHTTPRequestHandler).serve_forever(), daemon=True).start(); import time; time.sleep(999999)\" & python Personal_Moodle.py"]
