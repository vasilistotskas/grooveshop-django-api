# shellcheck shell=bash
# Sourced by fetching.sh and replay.sh. Serve the unpacked releases in
# $work, or the common fixture and scripted failures for fetching.sh.
work=$(mktemp -d)
server=
trap '[ -z "$server" ] || kill "$server"; rm -rf "$work"' EXIT

start_server() {
  python3 -I - "$work" "$1" <<'PYTHON' &
import http.server
import pathlib
import sys

work, here = map(pathlib.Path, sys.argv[1:])
releases = {}
repos = dict(line.split() for line in (here / "services.txt").read_text().splitlines())
for schema in work.glob("*-v*/**/schema.yml"):
    release, path = schema.relative_to(work).as_posix().split("/", 1)
    service, tag = release.split("-", 1)
    releases[f"/repos/{repos[service]}/contents/{path}?ref={tag}"] = schema


class Files(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with (work / "asked").open("a") as asked:
            asked.write(self.path + "\n")
        before = (work / "asked").read_text().splitlines().count(self.path) - 1
        file = releases.get(self.path)
        refusals = ""
        if (work / "refusals").exists():
            refusals = (work / "refusals").read_text()
            if self.path.partition("?")[0].endswith("levels.txt"):
                file = here / "storefront-levels.txt"
            else:
                file = here / "tests/fixtures/consumer.yml"
        status = 200 if file else 404
        for line in refusals.splitlines():
            refused, times, end = line.split()
            if self.path.endswith(end) and before < int(times):
                status = int(refused)
        auth = "Bearer test" if (work / "signed").exists() else None
        if (
            self.headers.get("Accept") != "application/vnd.github.raw+json"
            or self.headers.get("Authorization") != auth
            or not self.path.startswith("/repos/vasilistotskas/grooveshop-")
        ):
            status = 400
        self.send_response(status)
        self.end_headers()
        if status == 200:
            self.wfile.write(file.read_bytes())

    def log_message(self, *args):
        pass


server = http.server.HTTPServer(("127.0.0.1", 0), Files)
(work / "port.new").write_text(str(server.server_port))
(work / "port.new").rename(work / "port")
server.serve_forever()
PYTHON
  server=$!
  for _ in {1..50}; do [ -f "$work/port" ] && break; sleep 0.1; done
  [ -f "$work/port" ] || { echo "the test's server did not start"; exit 1; }
}
