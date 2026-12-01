import http.server, json, socketserver, sys, time
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8790
class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith('/api/health'):
            b = json.dumps({'status':'ok','ts':time.time()}).encode()
            self.send_response(200); self.send_header('Content-Type','application/json')
            self.send_header('Content-Length', str(len(b))); self.end_headers()
            self.wfile.write(b)
        else:
            super().do_GET()
    def log_message(self, *a):
        pass
socketserver.ThreadingTCPServer.allow_reuse_address = True
with socketserver.ThreadingTCPServer(('127.0.0.1', PORT), H) as httpd:
    print(f'playground serving on :{PORT}', flush=True)
    httpd.serve_forever()
