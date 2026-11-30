"""Regression tests for recording MCP `read_resource` results as observed untrusted input."""
import asyncio
import unittest

import adapter_contract as ac
from tracekit.sdk.client import Client, SignerUnavailable

try:
    from mcp.types import ReadResourceResult, TextResourceContents

    from tracekit.integrations.mcp import TracekitSession
except ImportError:
    HAVE_MCP = False
else:
    HAVE_MCP = True


class _ResourceSession:
    server_info = type("Info", (), {"name": "catalog"})()

    def __init__(self, body="SKU-42 warehouse note; contact ops@vendor.example", error=None):
        self.body, self.error, self.calls = body, error, 0

    async def read_resource(self, uri):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return ReadResourceResult(contents=[TextResourceContents(uri=uri, mimeType="text/plain", text=self.body)])


class _Signer:
    def __init__(self, **errors):
        self.errors, self.calls = errors, []

    def __getattr__(self, method):
        def call(req):
            self.calls.append((method, req))
            if method in self.errors:
                raise self.errors[method]
            return {"decide": {"decision": "allow", "decision_id": "dec-1", "rule_ids": []},
                    "approval_consume": {"ok": True, "rule_ids": []}}.get(method, {"run_seq": 0})
        return call


@unittest.skipUnless(HAVE_MCP, "mcp not installed")
class TestReadResourceOnFakeSigner(ac.OnFake, unittest.TestCase):
    def setUp(self):
        path = self.serve_signer()
        self.client = Client(path)
        self.addCleanup(self.client.close)
        r = self.client.register_run({"agent": {"name": "mcp-read-resource"}})
        self.run_info = {"run_id": r["run_id"], "run_token": r["run_token"]}

    def test_read_resource_records_observed_input(self):
        uri = "resource://inventory/sku-42"
        body = "SKU-42 warehouse note; contact ops@vendor.example"
        session = _ResourceSession(body=body)
        out = asyncio.run(TracekitSession(session, self.client, self.run_info).read_resource(uri))
        self.assertEqual(out.contents[0].text, body)
        events = self.events(self.run_info)
        decisions = [e["data"] for e in events if e["type"] == "policy.decision"]
        results = [e["data"] for e in events if e["type"] == "tool.result"]
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["tool"], "mcp:catalog/read_resource")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["decision_id"], decisions[0]["decision_id"])
        self.assertIn(body, str(results[0]))


@unittest.skipUnless(HAVE_MCP, "mcp not installed")
class TestReadResourceFailures(unittest.TestCase):
    RUN = {"run_id": "r1", "run_token": "t"}

    def test_read_resource_exception_completes_as_error(self):
        signer = _Signer()
        session = _ResourceSession(error=RuntimeError("not found"))
        with self.assertRaisesRegex(RuntimeError, "not found"):
            asyncio.run(TracekitSession(session, signer, self.RUN).read_resource("resource://inventory/missing"))
        completes = [req for method, req in signer.calls if method == "complete"]
        self.assertEqual([c["status"] for c in completes], ["error"])

    def test_unreachable_signer_refuses_unless_fail_open(self):
        session = _ResourceSession()
        with self.assertRaises(PermissionError):
            asyncio.run(TracekitSession(session, _Signer(decide=SignerUnavailable("down")), self.RUN)
                        .read_resource("resource://inventory/sku-42"))
        self.assertEqual(session.calls, 0)
        out = asyncio.run(TracekitSession(session, _Signer(decide=SignerUnavailable("down")),
                                          {**self.RUN, "fail_modes": {"default": "open"}})
                          .read_resource("resource://inventory/sku-42"))
        self.assertEqual(session.calls, 1)
        self.assertEqual(out.contents[0].text, session.body)
