"""Stands between Muse Code and OpenRouter in the runs, recall questions and forecasts.

    python3 -I -B muse_route.py PORT SETTINGS.json < KEY                serve on PORT until stopped
    python3 -I -B muse_route.py 0 SETTINGS.json COMMAND... < KEY        run COMMAND with a relay of its own on a free
                                                                        port ({base_url} in COMMAND is its address)

Muse Code 1.4.28 speaks OpenAI's Responses API, which OpenRouter serves too. What it has no setting for is done here,
from SETTINGS (muse_log.route_settings), and everything else passes through as it came, piece by piece:
1. Muse asks Meta for its model list at the start and stops without one. The list in SETTINGS is the answer.
2. Muse's model id becomes OpenRouter's, and each request says who may serve it: Meta's own servers only.
3. OpenRouter returns a tool server's tool with the server's name apart (namespace mcp__x, name y); Muse only runs it
   as mcp__x__y (1.4.28 says "unknown tool" to the other form).
4. Muse's web search asks Meta's search service, which an OpenRouter key cannot use. The agent's own words go to
   OpenRouter's search instead, and its results come back in the form Muse reads, less our own published pages: they
   list what other agents did on the same task.
The key comes on stdin and stays here: Muse, and so the commands its agent runs, never hold it.

Nothing here ends a slow request: only Muse's own limits and OpenRouter's do. Standard library only, Python 3.9+.
"""
import http.client
import http.server
import json
import os
import re
import ssl
import subprocess
import sys
import threading
from urllib.parse import urlsplit

PASS = {"content-type", "accept"}
BACK = ("Content-Type", "Retry-After", "X-Generation-Id")
CA_FILES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")
OURS = re.compile(r"agenttime(?!out)", re.I)      # as in dsh_route.mjs


def trusted():
    """The image's certificate authorities, wherever it keeps them: a Python we brought along looks elsewhere."""
    context = ssl.create_default_context()
    for path in CA_FILES:
        if os.path.isfile(path):
            context.load_verify_locations(path)
    return context


def outgoing(body, settings):
    """The request as OpenRouter gets it, or None for a model SETTINGS does not name."""
    try:
        request = json.loads(body)
        request["model"] = settings["models"][request["model"]]
    except (ValueError, KeyError, TypeError):
        return None
    request["provider"] = settings["provider"]
    if not request.get("tools"):
        request.pop("tools", None)
    return request


def servers(request):
    """The names of the tool servers among a request's tools."""
    return {tool["name"] for tool in request.get("tools") or []
            if tool.get("type") == "namespace" and str(tool.get("name")).startswith("mcp__")}


def full_names(event, namespaces, named):
    """One event of the answer with its tool server calls under their full names. named: {item id: full name}, kept
    between the events of one answer."""
    def walk(value):
        if isinstance(value, dict):
            space, name = value.get("namespace"), value.get("name")
            if value.get("type") == "function_call" and space in namespaces and isinstance(name, str):
                value["name"] = name if name.startswith(space + "__") else f"{space}__{name}"
                named[value.get("id")] = value["name"]
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
    walk(event)
    if event.get("type") == "response.function_call_arguments.done" and event.get("item_id") in named:
        event["name"] = named[event["item_id"]]
    return event


def search_request(query, settings):
    """One web search: OpenRouter looks up the message as it stands and lists the pages on the reply, which is cut short
    because nobody reads it."""
    return {"model": next(iter(settings["models"].values())), "provider": settings["provider"], "max_tokens": 16,
            "reasoning": {"effort": "minimal"}, "messages": [{"role": "user", "content": query}],
            "plugins": [{"id": "web", "engine": "exa", "max_results": 10}]}


def search_results(answer):
    """The pages of a search reply as Muse reads them, without our own. Muse refuses a page without a whole number for
    when it last changed; OpenRouter does not say, so it is 0."""
    found = {}
    for note in ((answer.get("choices") or [{}])[0].get("message") or {}).get("annotations") or []:
        page = note.get("url_citation") or {}
        if page.get("url") and page["url"] not in found:
            found[page["url"]] = {"url": page["url"], "title": page.get("title") or "",
                                  "snippet": page.get("content") or "", "page_last_modified": 0}
    return [page for page in found.values() if not OURS.search(json.dumps(page))]


class Route(http.server.BaseHTTPRequestHandler):
    settings, key, tls = {}, "", None

    def reply(self, status, data):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def ask(self, path, request):
        """(connection, answer) of one POST to OpenRouter."""
        upstream = urlsplit(self.settings["upstream"])
        connection = (http.client.HTTPSConnection(upstream.netloc, context=self.tls) if upstream.scheme == "https" else
                      http.client.HTTPConnection(upstream.netloc))
        headers = {name.title(): value for name, value in self.headers.items() if name.lower() in PASS}
        connection.request("POST", upstream.path + path, json.dumps(request, ensure_ascii=False).encode(),
                           {**headers, "Authorization": "Bearer " + self.key})
        return connection, connection.getresponse()

    def pass_on(self, answer, request):
        """OpenRouter's answer to Muse, line by line as it arrives."""
        self.send_response(answer.status)
        for name in BACK:
            if answer.headers.get(name):
                self.send_header(name, answer.headers[name])
        self.end_headers()
        namespaces, named = servers(request), {}
        while True:
            line = answer.readline()
            if not line:
                return
            if namespaces and line.startswith(b"data: {") and b"function_call" in line:
                line = b"data: " + json.dumps(full_names(json.loads(line[6:]), namespaces, named)).encode() + b"\n"
            self.wfile.write(line)
            self.wfile.flush()

    def handle_one(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.split("?")[0]
        if path.endswith("/muse-code/models"):
            return self.reply(200, self.settings["catalog"])
        searching = path.endswith("/muse-code/search")
        request = (search_request(json.loads(body)["query"], self.settings) if searching else
                   outgoing(body, self.settings) if path.endswith("/responses") else None)
        if request is None:                      # Meta's other services, or a model this run may not use
            return self.reply(404, {"error": {"code": 404, "message": "not served here"}})
        try:
            connection, answer = self.ask("/chat/completions" if searching else "/responses", request)
        except (OSError, http.client.HTTPException):
            return self.reply(502, {"error": {"code": 502, "message": "OpenRouter could not be reached"}})
        try:
            if searching and answer.status == 200:
                return self.reply(200, {"results": search_results(json.loads(answer.read()))})
            self.pass_on(answer, request)
        finally:
            connection.close()

    do_GET = do_POST = handle_one

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    request_queue_size = 128                     # subagents ask at the same time

    def handle_error(self, request, client_address):
        pass                                     # Muse or OpenRouter hung up in the middle of an answer


def main(argv):
    Route.settings, Route.key, Route.tls = json.load(open(argv[2])), sys.stdin.read().strip(), trusted()
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)         # the key file, deleted, stays readable while it is open
    server = Server(("127.0.0.1", int(argv[1])), Route)
    if not argv[3:]:
        server.serve_forever()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}/api/v1"
    return subprocess.run([part.replace("{base_url}", base_url) for part in argv[3:]], stdin=subprocess.DEVNULL).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv))
