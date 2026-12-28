"""Fetch and test two RadioFlix files from the public main commit.

Run fetcher and worker in separate containers. Only the fetcher has network
access; only the worker writes the existing SentinelX test-link result.
This is a fixture test, not a live service or deployment check.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

API = "https://api.github.com/repos/koolfox0130/radioflix"
LINK = Path("/test-link")
BUNDLE = Path("/bundle")
FILES = ("runtime_parity.py", "tests/test_runtime_parity.py")
MAX_FILE = 256 * 1024
MAX_BUNDLE = 1024 * 1024
UID = 10002
EXPECTED_SKIP = "Docker Compose CLI unavailable locally"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github_json(path):
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect()
    )
    req = urllib.request.Request(
        API + path, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "radioflix-nas-fixture-test"
        }
    )
    with opener.open(req, timeout=5) as response:
        data = response.read(MAX_BUNDLE + 1)
    if len(data) > MAX_BUNDLE:
        raise ValueError("response too large")
    return json.loads(data)


def sha1_blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def decode_file(entry):
    if entry["encoding"] != "base64":
        raise ValueError("unsupported encoding")
    data = base64.b64decode("".join(entry["content"].split()), validate=True)
    if not 0 < len(data) <= MAX_FILE or entry["size"] != len(data):
        raise ValueError("invalid size")
    if sha1_blob(data) != entry["sha"]:
        raise ValueError("blob mismatch")
    return data


def fetch(token, get=github_json):
    ref = get("/git/ref/heads/main")
    commit = ref["object"]["sha"]
    if (ref["ref"] != "refs/heads/main" or ref["object"]["type"] != "commit"
            or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        raise ValueError("invalid main ref")
    files = {}
    for name in FILES:
        path = "scripts/nas/" + name
        entry = get("/contents/" + path + "?ref=" + commit)
        if entry["type"] != "file" or entry["path"] != path:
            raise ValueError("unexpected file")
        decode_file(entry)
        files[name] = {key: entry[key] for key in ("encoding", "content", "size", "sha")}
    return {"request_id": token, "status": "READY", "commit": commit, "files": files}


def read_regular(path, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return b""
            data = f.read(limit + 1)
        return data if len(data) <= limit else b""
    except OSError:
        return b""


def write_json(path, value):
    data = json.dumps(value, separators=(",", ":")).encode()
    if len(data)>MAX_BUNDLE:
        raise ValueError("bundle too large")
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            os.fchmod(f.fileno(), 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def get_token():
    data = read_regular(LINK/"request", 32)
    return data.decode() if re.fullmatch(rb"[0-9a-f]{32}", data) else ""


def validate_bundle(bundle, token):
    if bundle["request_id"] != token or bundle["status"] != "READY":
        raise ValueError("wrong request or failed fetch")
    if not re.fullmatch(r"[0-9a-f]{40}", bundle["commit"]):
        raise ValueError("invalid commit")
    if set(bundle["files"]) != set(FILES):
        raise ValueError("wrong file selection")
    return {name: decode_file(bundle["files"][name]) for name in FILES}


def summarize(output, code):
    n = re.search(r"Ran (\d+) tests?", output)
    s = re.search(r"skipped=(\d+)", output)
    total = int(n[1]) if n else 0
    skipped = int(s[1]) if s else 0
    reasons = re.findall(r"\.\.\. skipped '([^']*)'", output)
    ok = code == 0 and total >= 24 and skipped == 2 and reasons == [EXPECTED_SKIP]*2
    return {"status":"PASS" if ok else "FAIL", "total":total,
            "skipped":skipped, "passed":total-skipped if ok else None,
            "exit_code":code}


CHILD_CHECK = """
import os
assert os.getuid()==os.geteuid()==10002
assert os.getgid()==os.getegid()==10002
assert os.getgroups()==[]
for name in ("/test-link", "/bundle"):
    try:
        os.listdir(name)
    except PermissionError:
        pass
    else:
        raise SystemExit(1)
with open("/proc/self/status") as f:
    status=dict(line.rstrip().split(":",1) for line in f if ":" in line)
assert int(status["CapEff"],16)==0
assert status["NoNewPrivs"].strip()=="1"
"""

CHILD_ENV = {"PATH":"/usr/local/bin:/usr/bin:/bin", "HOME":"/tmp", "TMPDIR":"/tmp"}
CHILD_ID = {"user":UID, "group":UID, "extra_groups":[], "umask":0o077}


def run_suite(bundle, token):
    files = validate_bundle(bundle, token)
    if os.geteuid() != 0:
        raise RuntimeError("worker supervisor requires container root")
    for directory in (LINK, BUNDLE):
        info=directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid!=10001
                or info.st_gid!=10001 or stat.S_IMODE(info.st_mode)!=0o700):
            raise RuntimeError("unsafe communication directory")
    check=subprocess.run(
        [sys.executable,"-I","-B","-c",CHILD_CHECK],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=CHILD_ENV, cwd="/tmp", timeout=2, check=False, **CHILD_ID
    )
    if check.returncode:
        return {"status":"ISOLATION_FAILED"}
    # The test child cannot traverse either 0700 communication directory.
    # It receives no credentials, no network or Docker socket, and a bounded tmpfs.
    with tempfile.TemporaryDirectory(dir="/tmp") as d, tempfile.TemporaryFile(dir="/tmp") as log:
        root = Path(d)
        root.chmod(0o755)
        for name, data in files.items():
            p=root/name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.parent.chmod(0o755)
            p.write_bytes(data)
            p.chmod(0o644)
        p = subprocess.Popen(
            [sys.executable, "-I", "-B", str(root/FILES[1]), "-v"],
            cwd="/tmp", stdout=log, stderr=subprocess.STDOUT,
            env=CHILD_ENV, start_new_session=True, **CHILD_ID
        )
        try:
            code = p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait(timeout=3)
            return {"status":"TIMEOUT"}
        log.seek(0)
        out = log.read(128*1024+1)
        if len(out)>128*1024:
            return {"status":"OUTPUT_LIMIT"}
        result=summarize(out.decode(errors="replace"), code)
        result["isolation"]="PASS"
        return result


def await_bundle(token):
    deadline=time.monotonic()+24
    while time.monotonic()<deadline:
        try:
            b=json.loads(read_regular(BUNDLE/"bundle.json", MAX_BUNDLE))
            if b.get("request_id")==token:
                return b
        except (ValueError, AttributeError):
            pass
        time.sleep(.2)
    return {"request_id":token,"status":"FETCH_TIMEOUT"}


def loop(mode):
    last = ""
    try:
        r=json.loads(read_regular(LINK/"result",4096))
        if r.get("request_id")==get_token():
            last=r["request_id"]
    except (ValueError, AttributeError, KeyError):
        pass
    while True:
        token=get_token()
        if token and token!=last:
            last=token
            if mode=="fetcher":
                try:
                    data=fetch(token)
                except Exception:
                    data={"request_id":token,"status":"FETCH_ERROR"}
                write_json(BUNDLE/"bundle.json",data)
            else:
                b=await_bundle(token)
                try:
                    result=run_suite(b,token) if b["status"]=="READY" else {"status":b["status"]}
                    if re.fullmatch(r"[0-9a-f]{40}", b.get("commit","")):
                        result["commit"]=b["commit"]
                except Exception:
                    result={"status":"ERROR"}
                result.update(request_id=token,suite="radioflix-runtime-parity")
                write_json(LINK/"result",result)
        time.sleep(.3)


if __name__=="__main__":
    if len(sys.argv)!=2 or sys.argv[1] not in ("worker","fetcher"):
        sys.exit(2)
    loop(sys.argv[1])
