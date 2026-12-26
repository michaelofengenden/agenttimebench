"""Stands between Mistral Vibe and OpenRouter in the runs, recall questions and forecasts.

    python3 -I -B vibe_route.py PORT SETTINGS.json < KEY                serve on PORT until stopped
    python3 -I -B vibe_route.py 0 SETTINGS.json COMMAND... < KEY        run COMMAND with a relay of its own on a free
                                                                        port ({base_url} in COMMAND is its address)

Vibe 3.2.9 runs here as it does on Mistral's own API (its `mistral` backend), and OpenRouter serves Mistral 5 Flash from
Mistral's servers in a form of its own. This turns one into the other, from SETTINGS (vibe_log.route_settings):
1. Vibe's model id becomes OpenRouter's, and each request says who may serve it: Mistral, with no fallback. A request for
   any other model is refused, so nothing the agent runs can reach another model.
2. The thinking level goes on as OpenRouter names it (reasoning.effort); Mistral gets it as the reasoning_effort that Vibe
   wrote. Vibe sets no limit on an answer's length, and OpenRouter would then add one of 131,072 tokens, so the model's
   own most is asked for.
3. Mistral carries the model's thinking inside a message's content ("thinking" pieces) and Vibe sends all of it back
   with every call. OpenRouter drops such pieces and takes the thinking beside the content ("reasoning"), which it hands
   to Mistral as "thinking" pieces again. So it is moved over on the way out and put back on the way in. (Checked with
   OpenRouter's echo of what it sends to Mistral.)
4. Vibe's web search asks Mistral's conversations service, which an OpenRouter key cannot use. The agent's own words go to
   OpenRouter's search instead, and the pages found come back in the form Vibe reads, less our own published pages: they
   list what other agents did on the same task. A closed-book run's settings turn the search off here too.
5. Vibe offers its model the shell, the file tools and run_typescript (which can read a clock) whatever its settings say.
   A request to an address with /no-tools/ in it (forecasts, and the questions asked without tools) goes on to the model
   without any tool. Vibe's own instructions still describe them and Mistral lets the model call a tool it was not
   offered (15 of 15 tries when told to, "tool_choice": "none" or not), so a call that comes back anyway is
   renamed to a tool that Vibe does not have: Vibe refuses it, nothing runs, and the model goes on, seeing its call under
   the name it wrote.
6. With a usage_file in SETTINGS, each answer's numbers go there, one line per call: who served it, its tokens (the
   thinking ones too) and what OpenRouter charged. The file is root's.
7. An answer goes on piece by piece as it comes. One that breaks off is cut here too, and Vibe asks again by itself, up
   to api_retry_max_elapsed_time after the call began (vibe_log.config sets it past the longest answer). It goes to the
   usage file as "dropped", with the time lost, which counts in the run as in the other agents.
The key comes on stdin and stays here: Vibe, and so the commands its agent runs, never hold it.

Nothing here ends a slow request: only Vibe's own limits and OpenRouter's do. Standard library only, Python 3.9+.
"""
import glob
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

KEEP = ("messages", "tools", "tool_choice", "parallel_tool_calls", "max_tokens", "response_format", "stop", "stream")
TOOL_FIELDS, NO_TOOLS = ("tools", "tool_choice", "parallel_tool_calls"), "/no-tools/"
NOT_OFFERED = "not_offered_"                 # put before the name of a tool called in a turn that is offered none
CA_FILES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")
OWN_CA_FILES = f"{sys.prefix}/lib/python3*/site-packages/certifi/cacert.pem"    # the package's, for an image without any
OURS = re.compile(r"agenttime(?!out)", re.I)      # as in muse_route.py
SEARCH_RESULTS = 10
WRITING = threading.Lock()


def trusted():
    """The image's certificate authorities, wherever it keeps them (a Python we brought along looks elsewhere), and the
    package's own: a bare Debian or Ubuntu image has none."""
    context = ssl.create_default_context()
    for path in [*CA_FILES, *glob.glob(OWN_CA_FILES)]:
        if os.path.isfile(path):
            context.load_verify_locations(path)
    return context


def words(thinking):
    """The text of a "thinking" piece: a list of text pieces, as Mistral writes it, or plain words."""
    if isinstance(thinking, str):
        return thinking
    return "".join(part if isinstance(part, str) else part.get("text") or "" for part in thinking or [])


def message_out(message):
    """One message of the conversation as OpenRouter reads it: thinking beside the content, a picture's address in a
    dictionary."""
    content = message.get("content")
    if not isinstance(content, list):
        return message
    thinking = "".join(words(part.get("thinking")) for part in content if part.get("type") == "thinking")
    rest = [{**part, "image_url": {"url": part["image_url"]}} if isinstance(part.get("image_url"), str) else part
            for part in content if part.get("type") != "thinking"]
    if message.get("role") == "assistant" and all(part.get("type") == "text" for part in rest):
        rest = "".join(part.get("text") or "" for part in rest) or None
    return {**message, "content": rest, **({"reasoning": thinking} if thinking else {})}


def outgoing(body, settings, tools=True):
    """The request as OpenRouter gets it, without its tools when tools is False, or None for a model SETTINGS does not
    name."""
    try:
        asked = json.loads(body if tools else body.replace(NOT_OFFERED.encode(), b""))
        request = {"model": settings["models"][asked["model"]], "provider": settings["provider"],
                   "max_tokens": settings["max_tokens"], "usage": {"include": True},
                   **{name: asked[name] for name in KEEP if asked.get(name) is not None
                      and (tools or name not in TOOL_FIELDS)}}
        request["messages"] = [message_out(message) for message in request["messages"]]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if asked.get("reasoning_effort"):
        request["reasoning"] = {"effort": asked["reasoning_effort"]}
    return request


def message_in(message, tools=True):
    """A message, or a piece of one, as Mistral writes it: the thinking back into the content. With tools False, a tool
    it calls gets a name that Vibe does not know."""
    thinking = message.get("reasoning")
    message = {name: message[name] for name in ("role", "content", "tool_calls") if name in message}
    if thinking:
        text = message.get("content")
        message["content"] = [{"type": "thinking", "thinking": [{"type": "text", "text": thinking}]},
                              *([{"type": "text", "text": text}] if text else [])]
    calls = []
    for call in message.get("tool_calls") or []:
        # Mistral names the function in every piece of a call; "" adds nothing.
        function = {"name": "", **{k: v for k, v in (call.get("function") or {}).items() if v is not None}}
        if function["name"] and not tools:
            function["name"] = NOT_OFFERED + function["name"]
        calls.append({**call, "function": function})
    return {**message, "tool_calls": calls} if calls else message


def answer_in(event, cli_model, tools=True):
    """OpenRouter's answer, or one piece of a streamed one, as Mistral's API gives it."""
    event = {name: value for name, value in event.items() if name in ("id", "object", "created", "model", "choices", "usage")}
    event["model"] = cli_model
    choices = []
    for choice in event.get("choices") or []:
        part = "delta" if "delta" in choice else "message"
        choices.append({"index": choice.get("index") or 0, part: message_in(choice.get(part) or {}, tools),
                        "finish_reason": choice.get("finish_reason")})
    return {**event, "choices": choices}


def search_request(query, settings):
    """One web search: OpenRouter looks up the words as they stand and lists the pages on the reply, which is cut short
    because nobody reads it."""
    return {"model": next(iter(settings["models"].values())), "provider": settings["provider"], "max_tokens": 16,
            "messages": [{"role": "user", "content": query}], "usage": {"include": True},
            "plugins": [{"id": "web", "engine": "exa", "max_results": SEARCH_RESULTS}]}


def search_answer(answer):
    """The pages of a search reply, without our own, in the form of Mistral's conversations service, which Vibe reads: one
    search made, then a message with the text and its sources."""
    pages = {}
    for note_ in ((answer.get("choices") or [{}])[0].get("message") or {}).get("annotations") or []:
        page = note_.get("url_citation") or {}
        if page.get("url") and not OURS.search(json.dumps(page)):
            pages.setdefault(page["url"], page)
    content = []
    for url, page in pages.items():
        title = page.get("title") or url
        content += [{"type": "text", "text": f"{title}\n{url}\n{page.get('content') or ''}\n\n"},
                    {"type": "tool_reference", "tool": "web_search", "title": title, "url": url}]
    return {"object": "conversation.response", "conversation_id": "none", "outputs": [
        {"type": "tool.execution", "name": "web_search"},
        {"type": "message.output", "role": "assistant", "content": content or [{"type": "text", "text": "No pages found."}]}]}


def usage_line(status, provider, usage, kind="messages"):
    """One call's numbers for the usage file, from OpenRouter's usage block (its prompt tokens hold the cached ones)."""
    usage = usage if isinstance(usage, dict) else {}
    return {"kind": kind, "status": status, "provider": provider, "input": usage.get("prompt_tokens") or 0,
            "cached_input": (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0,
            "output": usage.get("completion_tokens") or 0,
            "reasoning": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0,
            "cost": usage.get("cost") or 0}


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

    def reply(self, status, data, headers=()):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        for name, value in (("Content-Type", "application/json"), ("Content-Length", str(len(body))), *headers):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def ask(self, request):
        """(connection, answer) of one request to OpenRouter."""
        upstream = urlsplit(self.settings["upstream"])
        connection = (http.client.HTTPSConnection(upstream.netloc, context=self.tls) if upstream.scheme == "https" else
                      http.client.HTTPConnection(upstream.netloc))
        connection.request("POST", upstream.path + "/chat/completions", json.dumps(request, ensure_ascii=False).encode(),
                           {"Content-Type": "application/json", "Authorization": "Bearer " + self.key})
        return connection, connection.getresponse()

    def stream(self, answer, cli_model, tools=True):
        """A streamed answer to Vibe, one event at a time as it arrives; its numbers to the usage file at the end, also
        when Vibe hangs up first. An answer that ends without its last event is ended here without one too."""
        provider, usage, whole, begun = None, None, False, time.monotonic()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while True:
                try:
                    line = answer.readline()
                except (OSError, http.client.HTTPException):
                    line = b""
                if not line:
                    return
                if line.startswith(b"data:"):
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        whole = True
                    else:
                        try:
                            event = json.loads(data)
                        except ValueError:
                            return
                        provider, usage = event.get("provider") or provider, event.get("usage") or usage
                        if event.get("error"):       # Vibe reads "error" as an answer to ask for again
                            event["choices"] = [{"delta": {}, "finish_reason": "error"}]
                        line = b"data: " + json.dumps(answer_in(event, cli_model, tools), ensure_ascii=False).encode() + b"\n"
                self.wfile.write(line)
                self.wfile.flush()
                if whole:
                    self.wfile.write(b"\n")
                    return
        finally:
            note(self.settings, usage_line(200, provider, usage) if whole else
                 {**usage_line("dropped", provider, usage), "lost_s": round(time.monotonic() - begun, 1)})

    def handle_one(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.split("?")[0]
        searching, tools = path.endswith("/conversations") and self.settings.get("search", True), NO_TOOLS not in path
        try:
            request = (search_request(str(json.loads(body)["inputs"]), self.settings) if searching else
                       outgoing(body, self.settings, tools) if path.endswith("/chat/completions") else None)
        except (ValueError, KeyError, TypeError):
            request = None
        if request is None:                      # Mistral's other services, or a model this run may not use
            return self.reply(404, {"message": "not served here"})
        try:
            connection, answer = self.ask(request)
        except (OSError, http.client.HTTPException):
            note(self.settings, usage_line("unreached", None, None))
            return self.reply(502, {"message": "OpenRouter could not be reached"})
        cli_model = next(iter(self.settings["models"]))
        try:
            if answer.status == 200 and request.get("stream"):
                return self.stream(answer, cli_model, tools)
            data = answer.read()
            found = json.loads(data) if answer.status == 200 else {}
            note(self.settings, usage_line(answer.status, found.get("provider"), found.get("usage"),
                                           "search" if searching else "messages"))
            if answer.status != 200:
                return self.reply(answer.status, data, [("Retry-After", answer.headers["Retry-After"])]
                                  if answer.headers.get("Retry-After") else ())
            self.reply(200, search_answer(found) if searching else answer_in(found, cli_model, tools))
        except (ValueError, http.client.HTTPException):
            self.reply(502, {"message": "OpenRouter's answer broke off"})
        finally:
            connection.close()

    do_GET = do_POST = handle_one

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    request_queue_size = 128                     # subagents ask at the same time

    def handle_error(self, request, client_address):
        pass                                     # Vibe or OpenRouter hung up in the middle of an answer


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
