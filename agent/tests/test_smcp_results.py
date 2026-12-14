"""SMCP A2A §9 (results back to the sender) in rixi's federation port.

The ``result`` section of ``federation_conformance_vectors.json`` is the one the SMCP reference
writes and checks: the reply tip, a proof carrying it, result messages, and the cases a sender
must refuse or drop. Then the whole round: a forwarded task with a reply ticket, results polled
and pushed through the real SMCPToolServer dispatch.
"""
import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("cryptography")
pytest.importorskip("jwt")
import smcp_federation as fed  # noqa: E402  (agent/ on sys.path via conftest)

R = json.loads((Path(__file__).parent / "federation_conformance_vectors.json").read_text())["result"]
FED_SECRET = R["hmac_secret"]


def test_result_vectors_reproduced():
    assert fed.reply_tip(R["reply"]) == R["reply_tip"]
    assert fed._canonical_json(R["reply"]) == R["reply_canonical"]
    assert fed.canonical_proof(R["proof"]) == R["proof_canonical"]
    assert fed.hmac_sign_proof(FED_SECRET, R["proof_canonical"]) == R["proof_signature"]
    for item in R["results"]:
        msg = item["signed"]["result"]
        assert fed._canonical_json(msg) == item["canonical"]
        assert fed.sign_result(msg, hmac_secret=FED_SECRET) == item["signed"]
        again = fed.result_message(msg["ticket"], msg["task_hash"], msg["from"], msg["to"], msg["seq"],
                                   msg["status"], result=msg["result"], note=msg["note"],
                                   final=msg["final"], issued_at=msg["issued_at"])
        assert again == msg


def test_a_proof_with_a_reply_tip_verifies():
    v = fed.ProofValidator(R["worker"], FED_SECRET)
    signed = {"proof": R["proof"], "signature": R["proof_signature"], "sig_alg": "HS256"}
    proof = v.verify(signed, R["sender"], now=R["proof"]["forwarded_at"] + 1)
    assert proof["reply_tip"] == R["reply_tip"]


def _inbox():
    box = fed.ResultInbox(R["sender"], fed.ProofValidator(R["sender"], FED_SECRET))
    box.issue(R["worker"], R["task_hash"], R["reply"], now=R["now"])
    return box


def test_result_cases():
    by_seq = {i["signed"]["result"]["seq"]: i["signed"] for i in R["results"]}
    assert [m["seq"] for m in _inbox().accept(list(by_seq.values()), now=R["now"])] == [1, 2]
    for case in R["cases"]:
        box = _inbox()
        box.accept([by_seq[s] for s in case["accepted"]], now=R["now"])
        if case["expect"] == "drop":
            assert box.accept([case["signed"]], now=R["now"]) == [], case["why"]
        else:
            with pytest.raises(ValueError):
                box.accept([case["signed"]], now=R["now"])
            assert box.after(R["reply"]["ticket"]) == len(case["accepted"]), case["why"]


def test_a_registered_signer_must_sign_results_ps256():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = key.public_key().public_bytes(serialization.Encoding.PEM,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    box = _inbox()
    box.validator.register_peer_public_key(R["worker"], pub)
    with pytest.raises(ValueError):          # HS256 from a node with a registered key
        box.accept([R["results"][0]["signed"]], now=R["now"])
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    signed = fed.sign_result(R["results"][0]["signed"]["result"], private_key_pem=pem)
    assert signed["sig_alg"] == "PS256"
    assert [m["seq"] for m in box.accept([signed], now=R["now"])] == [1]


def test_check_reply_refuses():
    good = fed.new_reply("nodeA", modes=["push"])
    assert good["modes"] == ["pull", "push"]
    assert fed.check_reply(good, "nodeA") is good
    for bad, sender in [({**good, "to": "nodeC"}, "nodeA"),
                        ({**good, "extra": 1}, "nodeA"),
                        ({**good, "modes": ["push"]}, "nodeA"),
                        ({**good, "ticket": "AB" * 32}, "nodeA"),
                        ({**good, "accept_until": time.time() - 1}, "nodeA"),
                        ({**good, "accept_until": time.time() + 40 * 86400}, "nodeA"),
                        ({**good, "v": 2}, "nodeA")]:
        with pytest.raises(ValueError):
            fed.check_reply(bad, sender)
    with pytest.raises(ValueError):
        fed.new_reply("nodeA", accept_until=time.time() + 31 * 86400)


def test_outbox_numbers_signs_and_waits():
    out = fed.ResultOutbox("nodeB", hmac_secret=FED_SECRET)
    reply = fed.new_reply("nodeA")
    t = out.register(reply, "h" * 64, "nodeA")
    with pytest.raises(ValueError):
        out.register(reply, "h" * 64, "nodeA")            # one ticket, once
    with pytest.raises(ValueError):
        out.poll(t, 0, "nodeC")                           # only the sender polls
    assert out.poll(t, 0, "nodeA")["results"] == []
    threading.Timer(0.2, out.post, args=(t, "running")).start()
    t0 = time.time()
    got = out.poll(t, 0, "nodeA", wait=5)["results"]      # returns once there is one
    assert time.time() - t0 < 3 and [s["result"]["seq"] for s in got] == [1]
    out.post(t, "done", result={"n": 1})
    assert out.post(t, "running") is None                 # nothing after the final one
    got = out.poll(t, 1, "nodeA")["results"]              # acknowledges 1
    assert [(s["result"]["seq"], s["result"]["final"]) for s in got] == [(2, True)]
    box = fed.ResultInbox("nodeA", fed.ProofValidator("nodeA", FED_SECRET))
    box.issue("nodeB", "h" * 64, reply)
    with pytest.raises(ValueError):                       # 2 without 1 is a gap
        box.accept(got, "nodeB")
    out.poll(t, 2, "nodeA")                               # final acknowledged: forgotten
    assert t not in out.tickets


def test_outbox_keeps_at_most_the_limit():
    out = fed.ResultOutbox("nodeB", hmac_secret=FED_SECRET, keep=3)
    t = out.register(fed.new_reply("nodeA"), "h" * 64, "nodeA")
    for i in range(5):
        out.post(t, "running", result=i)
    out.post(t, "done")
    assert [s["result"]["seq"] for s in out.pending(t)] == [4, 5, 6]


# ───────────────────────── through the real server ─────────────────────────
SECRET = "integration-secret-value-32-bytes-x"


def _server(node_id, **kw):
    import smcp as rixi_smcp
    server = rixi_smcp.SMCPToolServer({}, secret_key=SECRET, api_key="k", node_id=node_id,
                                      federation_enabled=True, federation_hmac_secret=FED_SECRET, **kw)
    fernet, mac = rixi_smcp._derive_keys(SECRET, "")
    conn = server._new_fed_receiver()
    token = server._issue_token("peer")

    async def invoke(tool_name, **params):
        env = rixi_smcp._envelope(mac, fernet, "tool_invoke",
                                  {"token": token, "tool_name": tool_name, "parameters": params}, True)
        resp = await server.handle_message(env, fed=conn)
        out = rixi_smcp._decrypt(fernet, resp)
        if resp.get("type") == "error":
            raise RuntimeError(out.get("error") if isinstance(out, dict) else out)
        return out["result"]
    return server, invoke


def test_a_task_that_finishes_at_once_reports_done():
    server, invoke = _server("nodeB")
    caps = server.capabilities()
    assert "federated_result_poll" in caps and "federated_result" in caps
    inbox = fed.ResultInbox("nodeA", fed.ProofValidator("nodeA", FED_SECRET))

    async def run():
        task = {"type": "storage", "task_id": "t1"}
        ack = await fed.forward_request(invoke, "nodeA", "nodeB", task, client_jwt="unused",
                                        hmac_secret=FED_SECRET, inbox=inbox)
        assert ack["status"] == "success" and ack["reply"]["accepted"] is True
        got = await fed.poll_results(invoke, "nodeA", "nodeB", ack["reply"]["ticket"], inbox)
        assert [(m["seq"], m["status"], m["final"]) for m in got] == [(1, "done", True)]
        assert got[0]["result"]["processed_by"] == "nodeB"
        assert inbox.done(ack["reply"]["ticket"])
    asyncio.run(run())


def test_a_long_task_reports_as_it_goes_and_is_polled():
    holder = {}

    def dispatch(task, user, metadata):
        holder["ticket"] = metadata["reply_ticket"]
        metadata["reply_pending"] = True
        return {"status": "accepted"}

    server, invoke = _server("nodeB", federation_dispatch=dispatch)
    inbox = fed.ResultInbox("nodeA", fed.ProofValidator("nodeA", FED_SECRET))

    async def run():
        ack = await fed.forward_request(invoke, "nodeA", "nodeB", {"type": "job", "task_id": "t2"},
                                        client_jwt="unused", hmac_secret=FED_SECRET, inbox=inbox)
        ticket = ack["reply"]["ticket"]
        assert ticket == holder["ticket"]
        assert await fed.poll_results(invoke, "nodeA", "nodeB", ticket, inbox) == []
        server.post_result(ticket, "running", note="half way")
        asyncio.get_running_loop().call_later(0.2, lambda: server.post_result(ticket, "done", result=42))
        got = await fed.poll_results(invoke, "nodeA", "nodeB", ticket, inbox)
        got += await fed.poll_results(invoke, "nodeA", "nodeB", ticket, inbox, wait=5)
        assert [(m["seq"], m["status"]) for m in got] == [(1, "running"), (2, "done")]
        assert got[1]["result"] == 42
    asyncio.run(run())


def test_a_failing_dispatch_reports_failed():
    def dispatch(task, user, metadata):
        raise RuntimeError("boom")

    server, invoke = _server("nodeB", federation_dispatch=dispatch)
    out = server.federation_outbox

    async def run():
        inbox = fed.ResultInbox("nodeA", fed.ProofValidator("nodeA", FED_SECRET))
        with pytest.raises(RuntimeError):
            await fed.forward_request(invoke, "nodeA", "nodeB", {"type": "x"}, client_jwt="unused",
                                      hmac_secret=FED_SECRET, inbox=inbox)
        (record,) = out.tickets.values()
        assert record["out"][0]["result"]["status"] == "failed"
        assert record["out"][0]["result"]["note"] == "boom"
    asyncio.run(run())


def test_results_pushed_to_the_sender_server():
    holder = {}

    def dispatch(task, user, metadata):
        holder["ticket"] = metadata["reply_ticket"]
        metadata["reply_pending"] = True
        return {"status": "accepted"}

    worker, to_worker = _server("nodeB", federation_dispatch=dispatch)
    sender, to_sender = _server("nodeA")

    async def run():
        ack = await fed.forward_request(to_worker, "nodeA", "nodeB", {"type": "job"},
                                        client_jwt="unused", hmac_secret=FED_SECRET,
                                        inbox=sender.federation_results, reply_modes=("push",))
        ticket = ack["reply"]["ticket"]
        worker.post_result(ticket, "running")
        worker.post_result(ticket, "done", result="ok")
        assert await fed.push_results(to_sender, "nodeB", worker.federation_outbox, ticket) == 2
        assert sender.federation_results.done(ticket)
        assert ticket not in worker.federation_outbox.tickets     # final acknowledged
    asyncio.run(run())


def test_a_reply_that_does_not_match_the_proof_is_refused():
    server, invoke = _server("nodeB")

    async def run():
        ephemeral, pub = fed.initiator_ecdh_start()
        ke = await invoke("federated_key_exchange", peer_node="nodeA", peer_pub_hex=pub)
        key = fed.initiator_ecdh_finish(ephemeral, ke["peer_pub_hex"], "nodeA", "nodeB")
        task = {"type": "x"}
        reply = fed.new_reply("nodeA")
        other = fed.new_reply("nodeA")
        for r, tip in [(reply, fed.reply_tip(other)), (reply, ""), (None, fed.reply_tip(reply)),
                       (fed.new_reply("nodeC"), None)]:
            signed = fed.build_signed_proof("unused", task, "nodeB", "nodeA", hmac_secret=FED_SECRET,
                                            reply_tip=fed.reply_tip(r) if tip is None else tip)
            payload = {"task": task, "auth_proof": signed}
            if r is not None:
                payload["reply"] = r
            enc = fed.encrypt_request(key, fed.session_id_for("nodeA", "nodeB"), payload)
            with pytest.raises(RuntimeError):
                await invoke("federated_forward", from_node="nodeA", encrypted_request=enc)
        assert server.federation_outbox.tickets == {}
    asyncio.run(run())


def test_a_receiver_without_an_outbox_ignores_the_reply():
    receiver = fed.FederationReceiver("nodeB", FED_SECRET)

    async def invoke(tool_name, **params):
        return receiver.key_exchange(params) if tool_name == "federated_key_exchange" \
            else receiver.forward(params)

    async def run():
        inbox = fed.ResultInbox("nodeA", fed.ProofValidator("nodeA", FED_SECRET))
        ack = await fed.forward_request(invoke, "nodeA", "nodeB", {"type": "x"}, client_jwt="unused",
                                        hmac_secret=FED_SECRET, inbox=inbox)
        assert ack["status"] == "success" and "reply" not in ack
    asyncio.run(run())
