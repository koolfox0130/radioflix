#!/usr/bin/python3
"""Operator-only cutover of the managed RadioFlix fixture worker.

Preserve the monitored name, existing recovery program, and old container.
Only the controller's pinned worker identity/state is migrated. Not a
production deployment or a new SentinelX command.
"""
import contextlib
import fcntl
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
from pathlib import Path

OLD = "kool-ai-radioflix-test-worker"
BACKUP = OLD + "-v1-retained"
CANDIDATE = OLD + "-v2-candidate"
FETCHER = "kool-ai-radioflix-test-fetcher-v2"
CONTROL_SHA = "6b9c5574384a4d5199003082db62674bacb8884876b8271b85e80c027c023f77"
BRIDGE_SHA = "0af713bd8e6411662e3d1fab1f9a280ec6dc82037bc16fe39f7beb1e804f8dc9"
ENV = {"PATH":"/usr/sbin:/usr/bin:/sbin:/bin","HOME":"/root"}


def docker(*args, timeout=45):
    return subprocess.check_output(
        ["/usr/bin/docker","--host","unix:///var/run/docker.sock",*args],
        env=ENV, timeout=timeout, text=True, stderr=subprocess.PIPE
    ).strip()


def inspect(name):
    return json.loads(docker("container","inspect",name))[0]


def exists(name):
    try:
        inspect(name)
        return True
    except subprocess.CalledProcessError:
        return False


def require(test, message):
    if not test:
        raise RuntimeError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def safe_dir(path, owner, mode=None):
    s=path.lstat()
    require(stat.S_ISDIR(s.st_mode) and s.st_uid==owner and not s.st_mode&0o022,
            "unsafe directory: "+str(path))
    if mode is not None:
        require(stat.S_IMODE(s.st_mode)==mode,"unexpected directory mode")


def safe_file(path, owner, limit=65536):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as f:
        s=os.fstat(f.fileno())
        require(stat.S_ISREG(s.st_mode) and s.st_uid==owner and s.st_nlink==1
                and not s.st_mode&0o022 and s.st_size<=limit,"unsafe file: "+str(path))
        data=f.read(limit+1)
        require(len(data)<=limit,"oversize file")
        return data


def atomic(path, data, mode=0o600):
    fd,tmp=tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(data)
            os.fchmod(f.fileno(),mode)
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextlib.contextmanager
def lock(path, owner, seconds=12):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        s=os.fstat(fd)
        require(stat.S_ISREG(s.st_mode) and s.st_uid==owner and s.st_nlink==1,
                "unsafe lock file")
        deadline=time.monotonic()+seconds
        while True:
            try:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except BlockingIOError:
                require(time.monotonic()<deadline,"active task; retry later")
                time.sleep(.25)
        yield
    finally:
        os.close(fd)


def valid_result(report):
    if not isinstance(report,dict) or type(report.get("total")) is not int:
        return False
    return (report.get("status")=="PASS" and report.get("isolation")=="PASS"
            and report.get("suite")=="radioflix-runtime-parity"
            and report.get("exit_code")==0 and report.get("total",0)>=24
            and report.get("skipped")==2
            and report.get("passed")==report["total"]-2
            and re.fullmatch(r"[a-f0-9]{40}",report.get("commit","")) is not None)


def candidate_args(dest, link, image, name, mode):
    common=["create","--name",name,"--restart","unless-stopped",
            "--platform","linux/amd64","--read-only","--cap-drop","ALL",
            "--security-opt","no-new-privileges:true",
            "--mount",f"type=bind,src={dest}/bridge.py,dst=/bridge.py,readonly"]
    if mode=="fetcher":
        options=["--user","10001:10001","--network","bridge","--memory","128m",
                 "--cpus","0.25","--pids-limit","16","--tmpfs",
                 "/tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777",
                 "--mount",f"type=bind,src={link},dst=/test-link,readonly",
                 "--mount",f"type=bind,src={dest}/bundle,dst=/bundle"]
    else:
        options=["--user","0:0","--network","none","--memory","192m",
                 "--cpus","0.5","--pids-limit","32","--tmpfs",
                 "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
                 "--cap-add","DAC_OVERRIDE","--cap-add","SETUID","--cap-add","SETGID",
                 "--cap-add","KILL","--mount",f"type=bind,src={link},dst=/test-link",
                 "--mount",f"type=bind,src={dest}/bundle,dst=/bundle,readonly"]
    return [*common,*options,"--entrypoint","/usr/local/bin/python3",image,"-I","-B","/bridge.py",mode]


def restore(control, old_id, old_state, candidate_ids):
    # The caller holds the controller lock. All targets are exact IDs.
    for ident in candidate_ids:
        if exists(ident):
            docker("rm","-f",ident)
    old=inspect(old_id)
    if old["Name"]=="/"+BACKUP:
        docker("rename",old_id,OLD)
    else:
        require(old["Name"]=="/"+OLD,"unknown rollback name")
    docker("update","--restart","unless-stopped",old_id)
    atomic(control/"id",(old_id+"\n").encode())
    if old_state is None:
        (control/"state").unlink(missing_ok=True)
    else:
        atomic(control/"state",old_state)
    if not inspect(old_id)["State"]["Running"]:
        docker("start",old_id)
    require(inspect(old_id)["State"]["Running"],"old worker did not start")


def cutover(base, bridge):
    require(os.geteuid()==0,"run only as operator root")
    safe_dir(base,0)
    link=base/"test-link"
    control=base/"worker-control-v1"
    dest=base/"test-bridge-v2"
    safe_dir(link,10001,0o700)
    safe_dir(control,0,0o700)
    safe_dir(base/"export",0)
    require(sha(safe_file(control/"control.py",0))==CONTROL_SHA,
            "recovery controller version changed")
    drop=Path("/etc/systemd/system/kool-ai-sentinelx-collect.service.d/zz-worker-control.conf")
    require(("ExecStartPost=-/usr/bin/python3 -I "+str(control)+"/control.py").encode()
            in safe_file(drop,0),"controller drop-in changed")
    subprocess.run(["/usr/bin/systemctl","is-active","--quiet","kool-ai-sentinelx-collect.timer"],
                   check=True, env=ENV, timeout=10)
    probe=base/"export/dev-bridge-probe.json"
    p=json.loads(safe_file(probe,0))
    require(valid_result(p) and 0<=time.time()-probe.stat().st_mtime<86400,
            "recent successful isolated probe required")
    code=bridge.read_bytes()
    require(sha(code)==BRIDGE_SHA,"bridge checksum differs")
    require(not os.path.lexists(dest),"candidate directory exists")
    for name in (BACKUP,CANDIDATE,FETCHER):
        require(not exists(name),"container already exists: "+name)
    old=inspect(OLD)
    old_id=old["Id"]
    image=old["Image"]
    require(re.fullmatch(r"[a-f0-9]{64}",old_id) and old["State"]["Running"]
            and old["HostConfig"]["RestartPolicy"]["Name"]=="unless-stopped",
            "old worker not in expected state")
    require(re.fullmatch(r"sha256:[a-f0-9]{64}",image) and
            docker("image","inspect","-f","{{.Os}}/{{.Architecture}}",image)=="linux/amd64",
            "native worker image required")
    require(safe_file(control/"id",0).decode().strip()==old_id,"recovery pin mismatch")
    agents=[n for n in ("sentinelx-cloud-agent-workspace","sentinelx-cloud-agent-devtest")
            if exists(n) and inspect(n)["State"]["Running"]]
    require(len(agents)==1,"expected one active Agent")
    agent=agents[0]
    dest.mkdir(mode=0o700)
    atomic(dest/"bridge.py",code,0o644)
    (dest/"bundle").mkdir(mode=0o700)
    os.chown(dest/"bundle",10001,10001)

    with lock(control/"lock",0):
        require(safe_file(control/"id",0).decode().strip()==old_id,"pin changed")
        old_state=safe_file(control/"state",0) if (control/"state").exists() else None
        atomic(dest/"previous-pin",(old_id+"\n").encode())
        if old_state is not None:
            atomic(dest/"previous-state",old_state)
        created=[]
        switched=False
        try:
            for name,mode in ((FETCHER,"fetcher"),(CANDIDATE,"worker")):
                ident=docker(*candidate_args(dest,link,image,name,mode))
                require(re.fullmatch(r"[a-f0-9]{64}",ident),"invalid candidate ID")
                created.append(ident)
            atomic(dest/"candidate-ids.json",json.dumps(created).encode()+b"\n")
            with lock(link/"lock",10001,seconds=45):
                require(inspect(old_id)["State"]["Running"],"old worker changed")
                switched=True
                docker("stop","-t","10",old_id)
                docker("update","--restart","no",old_id)
                docker("rename",old_id,BACKUP)
                docker("rename",created[1],OLD)
                docker("start",created[0])
                docker("start",created[1])
                time.sleep(1)
                require(all(inspect(i)["State"]["Running"] for i in created),
                        "new containers failed to start")
                atomic(control/"id",(created[1]+"\n").encode())
                atomic(control/"state",b"{}\n")
            output=docker("exec",agent,"kool-ai-radioflix-test",timeout=55)
            report=json.loads(output)
            require(valid_result(report),"dynamic test did not pass")
            atomic(base/"export"/"dev-bridge-migration.json",
                   json.dumps(report).encode()+b"\n",0o640)
            os.chown(base/"export"/"dev-bridge-migration.json",0,10001)
            print(json.dumps(report),flush=True)
        except BaseException:
            print("Cutover failed; restoring retained worker",flush=True)
            if switched:
                with lock(link/"lock",10001,seconds=45):
                    restore(control,old_id,old_state,created)
            else:
                for ident in created:
                    if exists(ident):
                        docker("rm","-f",ident)
            raise
    print("===== Managed worker migration PASS =====",flush=True)


def interrupt(signum, frame):
    raise RuntimeError("operator session interrupted")


if __name__=="__main__":
    os.umask(0o077)
    signal.signal(signal.SIGTERM,interrupt)
    signal.signal(signal.SIGHUP,interrupt)
    if len(sys.argv)!=2:
        sys.exit("Usage: sudo python3 -I migrate_managed_worker.py /absolute/monitor-directory")
    try:
        cutover(Path(sys.argv[1]),Path(__file__).resolve().with_name("sentinelx_test_bridge.py"))
    except (OSError,RuntimeError,subprocess.SubprocessError,ValueError,KeyError) as exc:
        sys.exit("Migration stopped: "+str(exc))
