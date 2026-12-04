"""SMCP 4.0 in rixi's SMCP client and server (SMCP protocol §10, OAA specs/08 profile version 2)."""
import asyncio

import pytest

import smcp as rixi_smcp
import smcp_v4 as v4


def _tools():
    return {"add": {"description": "a+b", "parameters": {}, "handler": lambda p: p["a"] + p["b"]}}


def _run(server_kw, client_kw):
    async def go():
        server = rixi_smcp.SMCPToolServer(_tools(), **server_kw)
        srv = await server.serve("127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            cfg = rixi_smcp.SMCPConfig()
            cfg.server_url, cfg.node_id = f"ws://127.0.0.1:{port}", "rixi-agent"
            for k, v in client_kw.items():
                setattr(cfg, k, v)
            c = rixi_smcp.SMCPClient(cfg)
            await c.connect()
            try:
                return server, c, await c.invoke_tool("add", a=2, b=3)
            finally:
                await c.disconnect()
        finally:
            srv.close()
            await srv.wait_closed()
    return asyncio.run(go())


def test_version_4_with_a_pinned_server_key(tmp_path):
    key = str(tmp_path / "server.key")
    pub = v4.public_hex(v4.load_or_create_identity(key))
    server, c, r = _run({"secret_key": "s" * 40, "api_key": "k", "identity_key": key},
                        {"api_key": "k", "server_key": pub})
    assert r == 5 and c._session.server_key == pub and set(c.capabilities) == {"add"}


def test_version_3_still_served_next_to_4(tmp_path):
    _, c, r = _run({"secret_key": "s" * 40, "api_key": "k", "identity_key": str(tmp_path / "k")},
                   {"api_key": "k", "secret_key": "s" * 40})
    assert r == 5 and c._session is None


def test_a_wrong_pin_sends_nothing(tmp_path):
    with pytest.raises(RuntimeError, match="pinned"):
        _run({"secret_key": "s" * 40, "api_key": "k", "identity_key": str(tmp_path / "k")},
             {"api_key": "k", "server_key": "ab" * 32})


def test_v4_only_needs_no_secret_and_client_keys_sign_in(tmp_path):
    skey, ckey = str(tmp_path / "s.key"), str(tmp_path / "c.key")
    spub = v4.public_hex(v4.load_or_create_identity(skey))
    cpub = v4.public_hex(v4.load_or_create_identity(ckey))
    common = {"secret_key": "", "api_key": "k", "identity_key": skey, "v4_only": True,
              "client_keys": {"keyed-agent": [cpub]}}
    _, _, r = _run(common, {"server_key": spub, "identity_key": ckey})            # no api_key at all
    assert r == 5
    with pytest.raises(RuntimeError, match="Authentication failed"):
        _run(common, {"server_key": spub})                                       # no key, no api_key
    with pytest.raises(Exception):
        _run(common, {"api_key": "k", "secret_key": "s" * 40})                  # version 3 refused


def test_an_agent_with_a_registered_key_must_prove_it(tmp_path):
    skey, ckey = str(tmp_path / "s.key"), str(tmp_path / "c.key")
    spub = v4.public_hex(v4.load_or_create_identity(skey))
    cpub = v4.public_hex(v4.load_or_create_identity(ckey))
    kw = {"secret_key": "s" * 40, "api_keys": {"keyed-agent": "k2"}, "identity_key": skey,
          "client_keys": {"keyed-agent": [cpub]}}
    _, _, r = _run(kw, {"server_key": spub, "api_key": "k2", "identity_key": ckey})
    assert r == 5
    with pytest.raises(RuntimeError, match="registered key"):
        _run(kw, {"server_key": spub, "api_key": "k2"})
    with pytest.raises(RuntimeError, match="registered key"):
        _run(kw, {"api_key": "k2", "secret_key": "s" * 40})                     # not over version 3 either
