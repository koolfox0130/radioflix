import contextlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import migrate_managed_worker as m

OLD_ID="a"*64
FETCH_ID="b"*64
NEW_ID="c"*64
AGENT_ID="d"*64
IMAGE="sha256:"+"e"*64
PASS={"status":"PASS","suite":"radioflix-runtime-parity","isolation":"PASS",
      "exit_code":0,"total":24,"skipped":2,"passed":22,"commit":"f"*40}


def container(ident,name,running,policy="unless-stopped"):
    return {"Id":ident,"Name":"/"+name,"Image":IMAGE,
            "State":{"Running":running},"HostConfig":{"RestartPolicy":{"Name":policy}}}


class Engine:
    def __init__(self, result):
        self.items={OLD_ID:container(OLD_ID,m.OLD,True),
                    AGENT_ID:container(AGENT_ID,"sentinelx-cloud-agent-workspace",True)}
        self.result=result
        self.commands=[]

    def find(self,name):
        for k,v in self.items.items():
            if name in (k,v["Name"][1:]):return k,v
        raise subprocess.CalledProcessError(1,["inspect",name])

    def __call__(self,*a,**kw):
        self.commands.append(a)
        if a[:2]==("container","inspect"):
            return json.dumps([self.find(a[-1])[1]])
        if a[:2]==("image","inspect"):
            return "linux/amd64"
        if a[0]=="create":
            name=a[a.index("--name")+1]; ident=FETCH_ID if name==m.FETCHER else NEW_ID
            self.items[ident]=container(ident,name,False)
            return ident
        if a[0]=="exec":return json.dumps(self.result)
        if a[0]=="rename":
            self.find(a[1])[1]["Name"]="/"+a[2]
        elif a[0]=="rm":
            del self.items[self.find(a[-1])[0]]
        elif a[0]=="update":
            self.find(a[-1])[1]["HostConfig"]["RestartPolicy"]["Name"]=a[2]
        elif a[0] in ("start","stop"):
            self.find(a[-1])[1]["State"]["Running"]=a[0]=="start"
        else:raise AssertionError(a)
        return ""


class MigrationTests(unittest.TestCase):
    def simulation(self,result,wrong_pin=False):
        with tempfile.TemporaryDirectory() as d:
            b=Path(d); c=b/"worker-control-v1"; c.mkdir()
            (b/"test-link").mkdir(); (b/"export").mkdir()
            (c/"control.py").write_bytes(b"controller")
            (c/"id").write_text(("0"*64 if wrong_pin else OLD_ID)+"\n")
            (c/"state").write_bytes(b'{"attempt":"prior"}')
            bridge=b/"sentinelx_test_bridge.py";bridge.write_bytes(b"bridge")
            (b/"export/dev-bridge-probe.json").write_text(json.dumps(PASS))
            engine=Engine(result)

            def read(path,owner,*args):
                if str(path).endswith("zz-worker-control.conf"):
                    return ("ExecStartPost=-/usr/bin/python3 -I "+str(c)+"/control.py").encode()
                return path.read_bytes()

            with mock.patch.object(m,"docker",engine),mock.patch.object(m,"safe_dir"), \
                 mock.patch.object(m,"safe_file",side_effect=read),mock.patch.object(m,"lock",side_effect=lambda *a,**k:contextlib.nullcontext()), \
                 mock.patch.object(m.os,"geteuid",return_value=0),mock.patch.object(m.os,"chown"), \
                 mock.patch.object(m.subprocess,"run"),mock.patch.object(m.time,"sleep"), \
                 mock.patch.object(m,"CONTROL_SHA",m.sha(b"controller")),mock.patch.object(m,"BRIDGE_SHA",m.sha(b"bridge")):
                error=None
                try:m.cutover(b,bridge)
                except RuntimeError as e:error=str(e)
            return engine,(c/"id").read_text().strip(),(c/"state").read_bytes(),error

    def test_success_preserves_name_and_pins_new_worker(self):
        e,pin,state,error=self.simulation(PASS)
        self.assertIsNone(error)
        self.assertEqual(pin,NEW_ID)
        self.assertEqual(e.items[NEW_ID]["Name"],"/"+m.OLD)
        self.assertTrue(e.items[NEW_ID]["State"]["Running"])
        self.assertTrue(e.items[FETCH_ID]["State"]["Running"])
        self.assertEqual(e.items[OLD_ID]["Name"],"/"+m.BACKUP)
        self.assertFalse(e.items[OLD_ID]["State"]["Running"])
        self.assertEqual(e.items[OLD_ID]["HostConfig"]["RestartPolicy"]["Name"],"no")
        self.assertEqual(state,b"{}\n")

    def test_failed_test_restores_old_worker_pin_and_state(self):
        e,pin,state,error=self.simulation({"status":"FAIL"})
        self.assertIn("did not pass",error)
        self.assertEqual(pin,OLD_ID)
        self.assertEqual(e.items[OLD_ID]["Name"],"/"+m.OLD)
        self.assertTrue(e.items[OLD_ID]["State"]["Running"])
        self.assertEqual(e.items[OLD_ID]["HostConfig"]["RestartPolicy"]["Name"],"unless-stopped")
        self.assertEqual(state,b'{"attempt":"prior"}')
        self.assertNotIn(NEW_ID,e.items)
        self.assertNotIn(FETCH_ID,e.items)

    def test_pin_mismatch_never_creates_or_stops(self):
        e,pin,state,error=self.simulation(PASS,wrong_pin=True)
        self.assertIn("pin mismatch",error)
        self.assertFalse(any(c[0] in ("create","stop","rename") for c in e.commands))

    def test_candidate_isolation(self):
        f=m.candidate_args(Path("/example"),Path("/link"),IMAGE,m.FETCHER,"fetcher")
        w=m.candidate_args(Path("/example"),Path("/link"),IMAGE,m.CANDIDATE,"worker")
        self.assertEqual(f[f.index("--network")+1],"bridge")
        self.assertEqual(w[w.index("--network")+1],"none")
        self.assertEqual(w[w.index("--user")+1],"0:0")
        self.assertNotIn("/var/run/docker.sock"," ".join(f+w))
        self.assertIn("type=bind,src=/link,dst=/test-link,readonly",f)
        self.assertIn("type=bind,src=/example/bundle,dst=/bundle,readonly",w)


if __name__=="__main__":unittest.main()
