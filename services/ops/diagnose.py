#!/usr/bin/env python3
"""End-to-end health check for this self-hosted Supermemory deployment. Read-only; prints statuses, never keys or content.

  python3 -I services/ops/diagnose.py              run every check; exit 0 OK, 1 WARN, 2 FAIL
  python3 -I services/ops/diagnose.py --self-test  log-parsing checks, no Docker or network

Environment (all optional): SUPERMEMORY_API_URL (remote origin the clients use, e.g. through Tailscale Serve),
SM_LOCAL_URL (default http://127.0.0.1:6767), SM_CHECK_TAG (container used for the search check, default brain_canonical),
SM_BACKUP_DIR (default ~/backups/supermemory), SM_DOC_CAP (default 10000, the lite license cap), SM_DOC_WARN (default 8000).
The daily Paseo health check runs this; see README "Backups" for the backup design it verifies.
"""
import glob, hashlib, json, os, re, subprocess, sys, time, urllib.error, urllib.request
from collections import Counter

HOME = os.path.expanduser("~")
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOCAL = os.environ.get("SM_LOCAL_URL", "http://127.0.0.1:6767")
REMOTE = os.environ.get("SUPERMEMORY_API_URL", "")
TAG = os.environ.get("SM_CHECK_TAG", "brain_canonical")
BACKUPS = os.environ.get("SM_BACKUP_DIR", os.path.join(HOME, "backups/supermemory"))
CAP, WARN_AT = int(os.environ.get("SM_DOC_CAP", 10000)), int(os.environ.get("SM_DOC_WARN", 8000))
RECALL_LIMIT_S = 3.0  # the Claude plugin's fixed SessionStart timeout
SERVER = "supermemory-server-1"
results = []


def report(status, name, detail=""):
    results.append(status)
    print(f"{status:4} {name:44} {detail}")


def sh(cmd):
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return p.returncode, (p.stdout + p.stderr).strip()


def load_key(path):
    try:
        with open(path) as f:
            return json.load(f).get("apiKey", "")
    except (OSError, ValueError):
        return ""


KEY = load_key(os.path.join(HOME, ".supermemory-claude/credentials.json"))


def call(base, path, body=None, auth=True):
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = "Bearer " + KEY
    req = urllib.request.Request(base + path, method="POST" if body is not None else "GET", headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}"), time.time() - start
    except urllib.error.HTTPError as e:
        return e.code, None, time.time() - start
    except (urllib.error.URLError, OSError) as e:
        return type(e).__name__, None, time.time() - start


def zero_memory_loops(lines, min_runs=10):
    """Documents the memory agent re-ran at least min_runs times with 0 memories (Supermemory issue #1971)."""
    runs = Counter(m.group(1) for l in lines if (m := re.search(r"Document (\S+) memory agent completed \(\d+ms, 0 memories\)", l)))
    return {doc: n for doc, n in runs.items() if n >= min_runs}


def big_ingest_lines(lines, threshold_gb=1.0):
    """Ingest-memory lines at or above threshold; both 2026-12-07 key failures followed such a line."""
    return [l for l in lines if (m := re.search(r"(\d+\.\d) GB / \d+\.\d GB ingest memory", l)) and float(m.group(1)) >= threshold_gb]


def self_test():
    lines = [f"2026-12-09T0{i}:00:00Z [Workflow] Document AAA memory agent completed (90000ms, 0 memories)" for i in range(10)]
    lines += ["2026-12-09T01:00:00Z [Workflow] Document BBB memory agent completed (50000ms, 12 memories)",
              "2026-12-09T01:00:00Z [Workflow] Document CCC memory agent completed (50000ms, 0 memories)",
              "2026-12-07T10:29:44Z [ingest] 1 running · 4 queued · 1.6 GB / 2.0 GB ingest memory",
              "2026-12-07T10:28:24Z [ingest] 1 running · 5 queued · 0.1 GB / 2.0 GB ingest memory"]
    assert zero_memory_loops(lines) == {"AAA": 10}, zero_memory_loops(lines)
    assert len(big_ingest_lines(lines)) == 1
    print("self-test passed")


def main():
    # Containers
    code, out = sh("docker ps -a --format '{{.Names}}|{{.Status}}' | grep supermemory")
    rows = dict(l.split("|", 1) for l in out.splitlines() if "|" in l)
    down = [n for n in (SERVER, "supermemory-codex-bridge-1", "supermemory-mcp-1", "supermemory-caddy-1") if not rows.get(n, "").startswith("Up")]
    report("FAIL" if down else "OK", "containers up", f"down: {down}" if down else f"{len(rows)} running")
    _, started = sh(f"docker inspect {SERVER} --format '{{{{.State.StartedAt}}}}'")

    # Health and auth, local and remote
    for label, base in (("local", LOCAL), ("remote", REMOTE)):
        if not base:
            report("WARN", f"{label} checks", "SUPERMEMORY_API_URL not set, remote path untested")
            continue
        s, _, t = call(base, "/v3/health", auth=False)
        report("OK" if s == 200 else "FAIL", f"health {label}", f"{s} {t:.2f}s")
        s, _, t = call(base, "/v3/session")
        if s == 401:
            _, srv = sh(f"docker exec {SERVER} cat /data/api-key")
            same = hashlib.sha256(srv.strip().encode()).digest() == hashlib.sha256(KEY.strip().encode()).digest()
            report("FAIL", f"auth {label}", "401 with a key that matches the server's own: server fault, restart per the daily check"
                   if same else "401 and the client key differs from /data/api-key: credential problem")
        else:
            report("OK" if s == 200 else "FAIL", f"auth {label}", f"{s} {t:.2f}s")

    # One key everywhere
    _, srv = sh(f"docker exec {SERVER} cat /data/api-key")
    codex = load_key(os.path.join(HOME, ".codex/supermemory.json"))
    digests = {hashlib.sha256(k.strip().encode()).hexdigest() for k in (KEY, codex, srv) if k}
    report("OK" if len(digests) == 1 else "FAIL", "key: Claude = Codex = server", "hashes compared, none printed")

    # Search and recall latency (the path SessionStart uses)
    base = REMOTE or LOCAL
    s, b, t = call(base, "/v3/search", {"q": "memory", "limit": 3, "containerTags": [TAG]})
    report("OK" if s == 200 else "FAIL", f"search {TAG}", f"{s} results={len((b or {}).get('results', []))} {t:.2f}s")
    s, _, t = call(base, "/v4/profile", {"containerTag": TAG, "q": "memory"})
    report("FAIL" if s != 200 else "WARN" if t > RECALL_LIMIT_S else "OK", "recall /v4/profile latency",
           f"{s} {t:.2f}s (plugin gives up at {RECALL_LIMIT_S:.0f}s)")

    # Server log since the current boot
    _, logs = sh(f"docker logs --timestamps --since {started} {SERVER} 2>&1")
    lines = logs.splitlines()
    auth_errors = [l for l in lines if "[local-auth]" in l]
    report("WARN" if auth_errors else "OK", "no [local-auth] errors since boot", f"{len(auth_errors)} lines, boot {started[:19]}")
    big = big_ingest_lines(lines)
    report("WARN" if big else "OK", "no >=1 GB ingest spikes since boot", f"last: {big[-1][:30]}" if big else "")
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 86400))
    loops = zero_memory_loops([l for l in lines if l[:19] >= since])
    report("WARN" if loops else "OK", "no 0-memory re-run loops (24 h)", ", ".join(f"{d}x{n}" for d, n in loops.items()))

    # Capacity under the lite license cap
    s, b, _ = call(LOCAL, "/v3/documents/list", {"limit": 1, "page": 1})
    total = ((b or {}).get("pagination") or {}).get("totalItems")
    if total is None:
        report("FAIL", "document count", f"{s}")
    else:
        report("FAIL" if total >= CAP - 500 else "WARN" if total >= WARN_AT else "OK", "capacity",
               f"{total} of {CAP} documents (warn at {WARN_AT})")
    s, b, _ = call(LOCAL, "/v3/documents/processing")
    report("OK" if s == 200 else "WARN", "source-processing queue", f"{(b or {}).get('totalCount')} documents")

    # Backups: Drive is the only kept copy, newest three
    code, out = sh("launchctl list | grep com.ryan.supermemory-backup")
    report("OK" if code == 0 else "FAIL", "launchd backup job loaded", out[:60])
    drive = sorted(glob.glob(os.path.join(HOME, "Library/CloudStorage/GoogleDrive-*/*/Supermemory backups (encrypted)/sm-*.tgz.gpg")), key=os.path.getmtime)
    age_h = (time.time() - os.path.getmtime(drive[-1])) / 3600 if drive else 0.0
    report("FAIL" if not drive else "WARN" if age_h > 36 or len(drive) > 3 else "OK", "Drive backups",
           f"{len(drive)} copies, newest {age_h:.0f} h old" if drive else "none found (Drive not mounted?)")
    local = glob.glob(os.path.join(BACKUPS, "*.tgz"))
    report("WARN" if len(local) > 1 else "OK", "local archives (only one may wait for upload)", f"{len(local)}")

    # Deployment config
    code, out = sh(f"cd {REPO} && docker compose -f compose.yml config -q")
    report("OK" if code == 0 else "FAIL", "compose.yml valid", out[:80])

    worst = "FAIL" if "FAIL" in results else "WARN" if "WARN" in results else "OK"
    print(f"SUMMARY {worst}: {results.count('OK')} ok, {results.count('WARN')} warn, {results.count('FAIL')} fail")
    return {"OK": 0, "WARN": 1, "FAIL": 2}[worst]


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    else:
        sys.exit(main())
