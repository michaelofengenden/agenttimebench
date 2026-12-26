"""Stands between MiniMax Code and OpenRouter in the runs, recall questions and forecasts.

    python3 -I -B mcode_route.py PORT SETTINGS.json < KEY                serve on PORT until stopped
    python3 -I -B mcode_route.py 0 SETTINGS.json COMMAND... < KEY        run COMMAND with a relay of its own on a free
                                                                         port ({base_url} in COMMAND is its address)

MiniMax Code 0.8.8 speaks Anthropic's Messages API to a custom provider, as it does to MiniMax's own API, and OpenRouter
serves that API too. What MiniMax Code has no setting for is done here, from SETTINGS (mcode_log.route_settings), and
everything else passes through as it came, piece by piece:
1. MiniMax Code's model id becomes OpenRouter's, and each request says who may serve it: MiniMax's own servers, with no
   fallback. A request for any other model is refused, so nothing the agent runs can reach another model.
2. Its effort "default" (its subagents' level) becomes no effort at all: OpenRouter refuses the word and takes the
   model's own default when none is given. Its token count before a turn (messages/count_tokens) is answered "not
   here", and it counts by itself.
3. Its web search asks MiniMax's search service (MATRIX_BASE_URL points here), which an OpenRouter key cannot use. The
   agent's own words go to OpenRouter's search instead, and its results come back in the form MiniMax Code reads, less
   our own published pages: they list what other agents did on the same task. A closed-book run's settings turn the
   search off here too.
4. With a usage_file in SETTINGS, each answer's numbers go there, one line per call: who served it, its tokens (the
   thinking ones too, which MiniMax Code does not keep) and what OpenRouter charged. The file is root's.
5. A streamed answer that breaks off is asked for again, up to RETRIES times, as Codex and Claude Code do by themselves.
   MiniMax Code ends the whole run on one ("The run failed: ... Retry after the connection recovers"). An answer is
   therefore held here until it is whole, with pings meanwhile. The time lost counts in the run, as in the other agents,
   and goes to the usage file ("dropped").
The key comes on stdin and stays here: MiniMax Code, and so the commands its agent runs, never hold it.

Nothing here ends a slow request: only MiniMax Code's own limits and OpenRouter's do. Standard library only, Python 3.9+.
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
import time
from urllib.parse import urlsplit

PASS = {"content-type", "accept", "anthropic-version", "anthropic-beta"}
BACK = ("Content-Type", "Retry-After", "X-Generation-Id")
CA_FILES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")
OURS = re.compile(r"agenttime(?!out)", re.I)      # as in muse_route.py
SEARCH_PATH = "/mcp/web_search"
WRITING = threading.Lock()
RETRIES = 5
PING, PING_S = b'event: ping\ndata: {"type":"ping"}\n\n', 10      # Node gives up on a body silent for 300 s


class HungUp(Exception):
    """MiniMax Code closed the connection."""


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
    effort = request.get("output_config")
    if isinstance(effort, dict) and effort.get("effort") == "default":
        effort.pop("effort")                     # the model's own default, which OpenRouter names by leaving it out
        if not effort:
            request.pop("output_config")
    return request


def search_request(query, count, settings):
    """One web search: OpenRouter looks up the words as they stand and lists the pages on the reply, which is cut short
    because nobody reads it."""
    return {"model": next(iter(settings["models"].values())), "provider": settings["provider"],
            "max_tokens": settings.get("search_max_tokens", 16), "messages": [{"role": "user", "content": query}],
            "plugins": [{"id": "web", "engine": "exa", "max_results": count}]}


def search_count(value):
    """MiniMax Code's count (default 10), kept to what OpenRouter's search gives."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 20 else 10


def search_results(answer):
    """The pages of a search reply as MiniMax Code reads them, without our own."""
    found = {}
    for note in ((answer.get("choices") or [{}])[0].get("message") or {}).get("annotations") or []:
        page = note.get("url_citation") or {}
        if page.get("url") and page["url"] not in found:
            found[page["url"]] = {"title": page.get("title") or "", "url": page["url"], "content": page.get("content") or ""}
    return [page for page in found.values() if not OURS.search(json.dumps(page))]


def usage_line(status, provider, usage, kind="messages"):
    """One call's numbers for the usage file, from OpenRouter's usage block (Anthropic's form: input_tokens leaves the
    cached input out)."""
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("output_tokens_details") or usage.get("completion_tokens_details") or {}
    cached = usage.get("cache_read_input_tokens") or 0
    fresh = usage.get("input_tokens", usage.get("prompt_tokens")) or 0
    return {"kind": kind, "status": status, "provider": provider,
            "input": fresh + cached + (usage.get("cache_creation_input_tokens") or 0), "cached_input": cached,
            "output": usage.get("output_tokens", usage.get("completion_tokens")) or 0,
            "reasoning": details.get("thinking_tokens", details.get("reasoning_tokens")) or 0,
            "cost": usage.get("cost") or 0}


def pieces(answer):
    """(lines, its event) of a streamed answer, one server-sent event at a time; the event is None for a comment. Ends
    where the stream ends, also when it breaks off."""
    lines = b""
    while True:
        try:
            line = answer.readline()
        except (OSError, http.client.HTTPException):
            line = b""
        lines += line
        if line.strip():
            continue
        if lines.strip():
            data = b"".join(part[5:] for part in lines.splitlines() if part.startswith(b"data:"))
            try:
                event = json.loads(data)
            except ValueError:
                event = None
            yield lines, event if isinstance(event, dict) else None
        if not line:
            return
        lines = b""


def note(settings, line):
    """Append one call's numbers to the usage file, if there is one. Never stops an answer."""
    if not settings.get("usage_file"):
        return
    try:
        with WRITING:
            with os.fdopen(os.open(settings["usage_file"], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as out:
                out.write(json.dumps(line) + "\n")
    except OSError:
        pass


class Route(http.server.BaseHTTPRequestHandler):
    settings, key, tls = {}, "", None

    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def ask(self, path, request):
        """(connection, answer) of one POST to OpenRouter."""
        upstream = urlsplit(self.settings["upstream"])
        connection = (http.client.HTTPSConnection(upstream.netloc, context=self.tls) if upstream.scheme == "https" else
                      http.client.HTTPConnection(upstream.netloc))
        headers = {name.title(): value for name, value in self.headers.items() if name.lower() in PASS}
        connection.request("POST", upstream.path + path, json.dumps(request, ensure_ascii=False).encode(),
                           {**headers, "Content-Type": "application/json", "Authorization": "Bearer " + self.key})
        return connection, connection.getresponse()

    def pass_on(self, answer):
        """OpenRouter's answer to MiniMax Code, line by line as it arrives; its numbers to the usage file at the end,
        also when MiniMax Code hangs up first."""
        provider, usage = None, None
        try:
            self.send_response(answer.status)
            for name in BACK:
                if answer.headers.get(name):
                    self.send_header(name, answer.headers[name])
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while True:
                line = answer.readline()
                if not line:
                    return
                if line.startswith(b"data:") and b'"usage"' in line and answer.status == 200:
                    try:
                        event = json.loads(line[5:])
                    except ValueError:
                        event = None
                    if isinstance(event, dict) and event.get("type") == "message_start":
                        provider = (event.get("message") or {}).get("provider")
                    elif isinstance(event, dict) and isinstance(event.get("usage"), dict):
                        usage = event["usage"]
                self.wfile.write(line)
                self.wfile.flush()
        finally:
            note(self.settings, usage_line(answer.status, provider, usage))

    def send(self, data):
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except OSError:
            raise HungUp from None
        self.sent = time.monotonic()

    def whole_answer(self, answer, begun):
        """One streamed answer, held until its last event: (whether it was whole, whether MiniMax Code has its first
        event, what is still held). Only comments, pings and that first event go on at once."""
        held, provider, usage, start, whole = [], None, None, time.monotonic(), False
        try:
            for lines, event in pieces(answer):
                kind = (event or {}).get("type")
                if kind == "message_start":
                    provider = (event.get("message") or {}).get("provider")
                    if not begun:
                        begun = True
                        self.send(lines)
                    continue
                if isinstance((event or {}).get("usage"), dict):
                    usage = event["usage"]
                if whole or (begun and kind in (None, "ping")):
                    self.send(lines)
                    continue
                held.append(lines)
                if kind == "message_stop":
                    whole = True
                    self.send(b"".join(held))
                elif kind == "error":
                    break
                elif begun and time.monotonic() - self.sent > PING_S:
                    self.send(PING)
        except HungUp:
            note(self.settings, usage_line(200, provider, usage))
            raise
        note(self.settings, usage_line(200, provider, usage) if whole else
             {**usage_line("dropped", provider, usage), "lost_s": round(time.monotonic() - start, 1)})
        return whole, begun, b"".join(held)

    def hold(self, connection, answer, request):
        """A streamed answer to MiniMax Code, asked for again when it breaks off. After the last try the broken answer
        goes on as it is, and MiniMax Code ends the run on it."""
        self.close_connection, self.sent, begun = True, time.monotonic(), False
        try:
            self.send_response(200)
            for name in BACK:
                if answer.headers.get(name):
                    self.send_header(name, answer.headers[name])
            self.send_header("Connection", "close")
            self.end_headers()
            for again in range(RETRIES + 1):
                whole, begun, held = (self.whole_answer(answer, begun) if answer and answer.status == 200
                                      else (False, begun, held))
                if whole or again == RETRIES:
                    break
                connection.close()
                time.sleep(2 ** again)
                try:
                    connection, answer = self.ask("/messages", request)
                except (OSError, http.client.HTTPException):
                    answer = None
            if not whole:
                self.send(held)
        except (HungUp, OSError):
            pass
        finally:
            connection.close()

    def handle_one(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.split("?")[0]
        searching = path.endswith(SEARCH_PATH) and self.settings.get("search", True)
        try:
            asked = json.loads(body) if searching else None
            request = (search_request(str(asked["query"]), search_count(asked.get("count")), self.settings) if searching
                       else outgoing(body, self.settings) if path.endswith("/messages") else None)
        except (ValueError, KeyError, TypeError):
            request = None
        if request is None:                      # MiniMax's other services, or a model this run may not use
            return self.reply(404, {"error": {"code": 404, "message": "not served here"}})
        try:
            connection, answer = self.ask("/chat/completions" if searching else "/messages", request)
        except (OSError, http.client.HTTPException):
            return self.reply(502, {"error": {"code": 502, "message": "OpenRouter could not be reached"}})
        if not searching and answer.status == 200 and request.get("stream"):
            return self.hold(connection, answer, request)
        try:
            if searching and answer.status == 200:
                found = json.loads(answer.read())
                note(self.settings, usage_line(200, found.get("provider"), found.get("usage"), "search"))
                return self.reply(200, {"results": search_results(found)})
            self.pass_on(answer)
        finally:
            connection.close()

    do_GET = do_POST = handle_one

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    request_queue_size = 128                     # subagents ask at the same time

    def handle_error(self, request, client_address):
        pass                                     # MiniMax Code or OpenRouter hung up in the middle of an answer


def main(argv):
    Route.settings, Route.key, Route.tls = json.load(open(argv[2])), sys.stdin.read().strip(), trusted()
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)         # the key file, deleted, stays readable while it is open
    server = Server(("127.0.0.1", int(argv[1])), Route)
    if not argv[3:]:
        server.serve_forever()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    return subprocess.run([part.replace("{base_url}", base_url) for part in argv[3:]], stdin=subprocess.DEVNULL).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv))
