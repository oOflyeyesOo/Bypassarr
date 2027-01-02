"""Offline cross-engine test. Use local Linux images with cgroup v2."""
import argparse
import base64
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import time

IMAGES = {
    "rust-chrome": "bypassarr-rs-chrome:local",
    "rust-camoufox": "bypassarr-rs:slim",
    "python-camoufox": "bypassarr-camoufox:perf",
    "python-chrome": "bypassarr-audit:release-local",
}
CLIENT = r'''
import json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import urlopen, Request

class Page(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_GET(self):
        if self.path.startswith("/redirect/"):
            self.send_response(302)
            self.send_header("Location",self.path.replace("/redirect/", "/ready/"))
            self.end_headers()
            return
        key = self.path.split("/")[-1]
        body = b'<main></main><script src="/js/'+key.encode()+b'"></script>'
        kind = "text/html"
        if self.path.startswith("/js/"):
            kind = "text/javascript"
            body = b'document.querySelector("main").textContent="rendered-"+location.pathname.split("/").pop()'
        elif self.path.startswith("/dom/"):
            body += b'<div>sample row</div>'*3000
        self.send_response(200)
        self.send_header("Content-Type",kind)
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        try: self.wfile.write(body)
        except ConnectionError: pass

server=ThreadingHTTPServer(("127.0.0.1",9021),Page)
threading.Thread(target=server.serve_forever,daemon=True).start()
api="http://127.0.0.1:8191/"
for _ in range(120):
    try:
        urlopen(api,timeout=1).close()
        break
    except OSError: time.sleep(.25)
else: raise RuntimeError("readiness failed")
for line in sys.stdin:
    start,count,pause_ms=map(int,line.split())
    rows=[]
    for i in range(start,start+count):
        kind=("ready","redirect","dom")[i%3]
        url=f"http://127.0.0.1:9021/{kind}/{i}"
        req=Request(api+"v1",json.dumps(dict(cmd="request.get",url=url,maxTimeout=10000)).encode(),{"Content-Type":"application/json"})
        t=time.perf_counter()
        with urlopen(req,timeout=15) as res: data=json.load(res)
        ms=round(1000*(time.perf_counter()-t),3)
        doc=data.get("solution") or {}
        html=doc.get("response","")
        if (data.get("status")!="ok" or doc.get("status")!=200 or
            f"<main>rendered-{i}</main>" not in html or
            (kind=="dom" and html.count("sample row")!=3000)):
            raise RuntimeError((i,data.get("message"),doc.get("status"),len(html),html[:90]))
        rows.append([kind,ms])
        if pause_ms:
            time.sleep(pause_ms/1000)
    print(json.dumps(rows),flush=True)
'''


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True, timeout=35).strip()


def counters(cid):
    lines = docker("exec", cid, "cat", "/sys/fs/cgroup/memory.current",
                   "/sys/fs/cgroup/memory.peak", "/sys/fs/cgroup/cpu.stat").splitlines()
    stats = dict(line.split() for line in lines[2:])
    return [round(int(lines[i])/1048576, 2) for i in (0, 1)] + [
        int(stats[key]) for key in ("usage_usec", "user_usec", "system_usec")]


def measure(name, count, target=None, pause_ms=0, idle=False, background_ui=False):
    image = IMAGES[name]
    digest = docker("image", "inspect", "--format", "{{.Id}}", image)
    options = ["ALLOW_PRIVATE_URLS=true", "HTTP_PROBE_FIRST=false", "CLEARANCE_REPLAY=false",
               "RESPONSE_CACHE_TTL=0", "RENDER_ORIGINS=http://127.0.0.1:9021",
               "CHROME_NO_SANDBOX=true", "WARM_POOL_SIZE=1", "PORT=8191"]
    if target:
        options += ["CHROME_SPARE_RENDERER=" + ("true" if target == "spare" else "false"),
                    "CHROME_PREWARM=" + ("true" if target == "prepared" else "false"),
                    "CHROME_TIMINGS=true"]
    if name == "rust-chrome":
        options.append("CHROME_BACKGROUND_UI=" + str(background_ui).lower())
    cid = docker("run", "-d", "--network", "none", "--cpus", "2", "--memory", "3g",
                 "--shm-size", "1g", *[a for opt in options for a in ("-e", opt)], digest)
    try:
        code = "import base64;exec(base64.b64decode('%s'))" % base64.b64encode(CLIENT.encode()).decode()
        with subprocess.Popen(["docker", "run", "--rm", "--network", "container:"+cid,
                               "-i", "--entrypoint", "python", IMAGES["python-chrome"], "-c", code],
                              text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            def block(i, n):
                proc.stdin.write(f"{i} {n} {pause_ms}\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    raise RuntimeError("fixture failed")
                return json.loads(line)

            warm = block(0, 9)
            samples = [counters(cid)]
            rows = []
            for i in range(0, count, 30):
                rows.extend(block(i+9, min(30, count-i)))
                samples.append(counters(cid))
                print(name, len(rows), samples[-1], flush=True)
            cpu_ms = (samples[-1][2]-samples[0][2])/1000
            times = sorted(r[1] for r in rows)
            summary = dict(median=statistics.median(times), p95=times[math.ceil(.95*count)-1],
                           p99=times[math.ceil(.99*count)-1], worst=max(times),
                           cpu_ms=round(cpu_ms/count, 2), peak=samples[-1][1],
                           memory_median=statistics.median(s[0] for s in samples),
                           rps=round(1000*count/(sum(times)+count*pause_ms), 2))
            print(name, summary, flush=True)
            idle_samples = []
            if idle:
                time.sleep(3)
                for _ in range(7):
                    time.sleep(1)
                    idle_samples.append(counters(cid))
                summary["idle_mib"] = statistics.median(s[0] for s in idle_samples)
                print("Idle MiB", summary["idle_mib"], flush=True)
            stages = []
            if target:
                log = subprocess.check_output(["docker", "logs", cid], stderr=subprocess.STDOUT, text=True)
                stages = [dict((k, int(v)) for k, v in (p.split("=") for p in line.split()[1:]))
                          for line in log.splitlines() if line.startswith("render_us ")][9:]
                if len(stages) != count:
                    raise RuntimeError("incomplete Chrome timing log")
                print({k: statistics.median(s[k] for s in stages)/1000
                       for k in stages[0] if k != "prebuilt"})
            return dict(name=name, image=image, digest=digest, warm=warm, samples=samples,
                        background_ui=background_ui if name == "rust-chrome" else None,
                        target=target, pause_ms=pause_ms, stages_us=stages,
                        idle_samples=idle_samples, rows=rows, summary=summary)
    except Exception:
        print(docker("logs", "--tail", "4", cid), file=sys.stderr)
        raise
    finally:
        docker("rm", "-f", cid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--count", type=int, default=300)
    parser.add_argument("--targets", nargs="+", choices=["spare", "optimized", "prepared"])
    parser.add_argument("--pause-ms", type=int, default=0)
    parser.add_argument("--idle", action="store_true", help="sample settled memory after workload")
    parser.add_argument("--background-ui", action="store_true",
                        help="restore Chrome's bundled background pages and address-bar UI")
    parser.add_argument("--builds", choices=list(IMAGES), nargs="+", default=list(IMAGES))
    args = parser.parse_args()
    if args.pause_ms < 0:
        parser.error("pause-ms must be nonnegative")
    if args.count < 3 or args.count % 3:
        parser.error("count must be a positive multiple of three")
    with args.output.open("x", encoding="utf-8") as output:
        for build in args.builds:
            for target in (args.targets if build == "rust-chrome" and args.targets else [None]):
                result = measure(build, args.count, target, args.pause_ms, args.idle, args.background_ui)
                print(json.dumps(result), file=output, flush=True)
