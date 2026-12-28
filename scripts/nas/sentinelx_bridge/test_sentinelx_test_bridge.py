import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sentinelx_test_bridge as bridge


TOKEN = "a"*32
COMMIT = "b"*40


def entry(name, content=b"fixture\n"):
    return {
        "type":"file", "path":"scripts/nas/"+name, "encoding":"base64",
        "content":base64.b64encode(content).decode(), "size":len(content),
        "sha":bridge.sha1_blob(content)
    }


def fake(path):
    if path == "/git/ref/heads/main":
        return {"ref":"refs/heads/main","object":{"type":"commit","sha":COMMIT}}
    for name in bridge.FILES:
        if path == "/contents/scripts/nas/"+name+"?ref="+COMMIT:
            return entry(name)
    raise AssertionError(path)


class BridgeTests(unittest.TestCase):
    def test_immutable_commit_for_both_downloads(self):
        getter=mock.Mock(side_effect=fake)
        result=bridge.fetch(TOKEN,getter)
        self.assertEqual(result["commit"],COMMIT)
        self.assertEqual(bridge.validate_bundle(result,TOKEN),
                         {name:b"fixture\n" for name in bridge.FILES})
        self.assertEqual(getter.call_count,3)
        self.assertTrue(all("?ref="+COMMIT in c.args[0]
                            for c in getter.call_args_list[1:]))

    def test_reject_invalid_ref(self):
        with self.assertRaises(ValueError):
            bridge.fetch(TOKEN,lambda _:{"ref":"refs/heads/main","object":{"type":"commit","sha":"main"}})

    def test_reject_tampered_content(self):
        b=bridge.fetch(TOKEN,fake)
        b["files"][bridge.FILES[0]]["content"]=base64.b64encode(b"edited!\n").decode()
        with self.assertRaises(ValueError):
            bridge.validate_bundle(b,TOKEN)

    def test_reject_wrong_request(self):
        with self.assertRaises(ValueError):
            bridge.validate_bundle(bridge.fetch(TOKEN,fake),"c"*32)

    def test_reject_extra_file(self):
        b=bridge.fetch(TOKEN,fake)
        b["files"]["../../other"]=entry("other")
        with self.assertRaises(ValueError):
            bridge.validate_bundle(b,TOKEN)

    def test_reject_unexpected_path_from_api(self):
        def wrong(path):
            v=fake(path)
            if "path" in v:
                v["path"]="other.py"
            return v
        with self.assertRaises(ValueError):
            bridge.fetch(TOKEN,wrong)

    def test_reject_oversize(self):
        with self.assertRaises(ValueError):
            bridge.decode_file(entry("x",b"x"*(bridge.MAX_FILE+1)))

    def test_reject_failure_bundle(self):
        with self.assertRaises(ValueError):
            bridge.validate_bundle({"request_id":TOKEN,"status":"FETCH_ERROR"},TOKEN)

    def test_link_rejects_nonregular_or_oversize(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/"request").write_bytes(b"x"*33)
            self.assertEqual(bridge.read_regular(root/"request",32),b"")
            (root/"link").symlink_to(root/"request")
            self.assertEqual(bridge.read_regular(root/"link",40),b"")
            self.assertEqual(bridge.read_regular(root,32),b"")

    def test_atomic_result(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"result"
            bridge.write_json(p,{"status":"PASS"})
            self.assertEqual(json.loads(p.read_text()),{"status":"PASS"})

    def test_fixture_skip_policy(self):
        good=("test_one ... skipped '"+bridge.EXPECTED_SKIP+"'\n")*2
        good+="Ran 24 tests in 0.1s\nOK (skipped=2)\n"
        self.assertEqual(bridge.summarize(good,0)["passed"],22)
        self.assertEqual(bridge.summarize(good,1)["status"],"FAIL")
        self.assertEqual(bridge.summarize(good.replace(bridge.EXPECTED_SKIP,"wrong",1),0)["status"],"FAIL")
        self.assertEqual(bridge.summarize(good.replace("24 tests","2 tests"),0)["status"],"FAIL")

    def test_previous_bundle_not_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)
            bridge.write_json(p/"bundle.json",bridge.fetch("c"*32,fake))
            with mock.patch.object(bridge,"BUNDLE",p), mock.patch.object(bridge.time,"monotonic",side_effect=[0,0,25]), mock.patch.object(bridge.time,"sleep"):
                self.assertEqual(bridge.await_bundle(TOKEN)["status"],"FETCH_TIMEOUT")


if __name__=="__main__":
    unittest.main()
