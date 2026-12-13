from types import SimpleNamespace

from modules.remote_operator_auth import VerifiedOperatorIdentity
from modules.tailscale_whois_transport import (
    TailscaleLocalAPIWhoIsClient, TailscalePrivateChallengeTransport,
    parse_localapi_whois_payload, resolve_tailscale_operator_permission,
)
from modules.remote_operator_auth import resolve_verified_tailscale_identity


def _headers(**extra):
    return {"host": "niblit.ts.net", "origin": "https://niblit.ts.net", **extra}


def test_parse_and_query_localapi_whois_with_cgnat_validation():
    payload = {"UserProfile": {"LoginName": "Operator@Example.com"},
               "Node": {"StableID": "node-stable-1", "ComputedName": "pixel"}}
    identity = parse_localapi_whois_payload(payload)
    assert identity == VerifiedOperatorIdentity("operator@example.com", "node-stable-1", "pixel", "tailscale_localapi_whois")
    calls = []
    def runner(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout='{"UserProfile":{"LoginName":"Operator@Example.com"},"Node":{"ID":123,"ComputedName":"pixel"}}')
    client = TailscaleLocalAPIWhoIsClient(command_runner=runner)
    assert client.query_whois("100.100.20.30")["user_login"] == "operator@example.com"
    assert calls[0][0:3] == ["tailscale", "debug", "localapi"]
    assert calls[0][4] == "v0/whois?addr=100.100.20.30"
    import pytest
    with pytest.raises(ValueError, match="peer_not_in_tailscale_cgnat"):
        client.query_whois("192.0.2.4")


def test_whois_uses_the_actual_remote_host_and_port_when_available():
    request = SimpleNamespace(client=SimpleNamespace(host="100.100.20.30", port=41641), headers=_headers())
    seen = []
    identity = resolve_verified_tailscale_identity(
        request, allowed_logins={"operator@example.com"},
        localapi_whois=lambda address: seen.append(address) or {
            "user_login": "operator@example.com", "node_id": "node-1", "node_name": "pixel",
        },
    )
    assert identity and identity.node_id == "node-1"
    assert seen == ["100.100.20.30:41641"]


def test_localapi_timeout_is_classified_and_fails_closed():
    import subprocess
    import pytest
    def timeout_runner(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout", 1))
    client = TailscaleLocalAPIWhoIsClient(command_runner=timeout_runner, timeout_seconds=1)
    with pytest.raises(RuntimeError, match="tailscale_localapi_timeout"):
        client.query_whois("100.100.20.30:41641")


def test_direct_whois_permission_and_header_origin_boundaries():
    result = resolve_tailscale_operator_permission(
        headers=_headers(), peer_ip="100.100.20.30",
        scope="operator.command.execute", allowed_logins={"OPERATOR@example.com"},
        whois_fetcher=lambda ip: {"user_login": "Operator@Example.com", "node_id": "n-1", "node_name": "pixel"},
        allowed_scopes={"operator.command.execute"},
    )
    assert result["ok"] and result["identity"].login == "operator@example.com"
    assert resolve_tailscale_operator_permission(
        headers=_headers(), peer_ip="100.100.20.30", scope="operator.command.execute",
        allowed_logins={"operator@example.com"}, whois_fetcher=lambda _: {},
    )["ok"] is False
    assert resolve_tailscale_operator_permission(
        headers=_headers(**{"x-forwarded-for": "100.100.20.30"}),
        peer_ip="100.100.20.30", scope="operator.command.execute",
        allowed_logins={"operator@example.com"}, whois_fetcher=lambda _: {},
    )["reason"] == "untrusted_forwarded_headers"
    assert resolve_tailscale_operator_permission(
        headers={"host": "evil.example", "origin": "https://niblit.ts.net"},
        peer_ip="100.100.20.30", scope="operator.command.execute",
        allowed_logins={"operator@example.com"},
        whois_fetcher=lambda _: {"user_login": "operator@example.com", "node_id": "n-1", "node_name": "pixel"},
    )["ok"] is False
    assert resolve_tailscale_operator_permission(
        headers=_headers(), peer_ip="100.100.20.30", scope="niblit.approve",
        allowed_logins={"operator@example.com"}, whois_fetcher=lambda _: {},
    )["reason"] == "forbidden_remote_scope"


def test_loopback_and_serve_headers_never_identify_an_android_device():
    args = dict(headers=_headers(**{"tailscale-user-login": "Operator@Example.com",
                                    "tailscale-user-name": "Operator"}),
                peer_ip="127.0.0.1", scope="operator.command.execute",
                allowed_logins={"operator@example.com"})
    assert resolve_tailscale_operator_permission(**args)["ok"] is False
    assert resolve_tailscale_operator_permission(**args, serve_proxy_configured=True)["ok"] is False
    assert resolve_tailscale_operator_permission(
        **{**args, "headers": _headers(**{"tailscale-user-login": "other@example.com",
                                          "tailscale-user-name": "Other"})},
        serve_proxy_configured=True,
    )["ok"] is False


def test_private_transport_only_delivers_challenge_metadata():
    delivered = []
    transport = TailscalePrivateChallengeTransport(
        allowed_logins={"operator@example.com"},
        whois_fetcher=lambda _: {"user_login": "operator@example.com", "node_id": "n-1", "node_name": "pixel"},
        deliver_private=lambda identity, packet: delivered.append((identity, packet)) or True,
    )
    packet = {"challenge": {"challenge_id": "c1", "action_digest": "abc"},
              "prompt": {"decisions": ["approve_once", "deny"]}}
    assert transport.dispatch(peer_ip="100.100.20.30", headers=_headers(), packet=packet)
    assert delivered[0][1] == packet
    import pytest
    with pytest.raises(PermissionError, match="unauthenticated_or_unallowlisted_tailscale_peer"):
        transport.dispatch(peer_ip="192.0.2.1", headers=_headers(), packet=packet)
    assert not transport.dispatch(peer_ip="100.100.20.30", headers=_headers(),
                                  packet={**packet, "command": "injected"})


def test_remote_transport_wrapper_revalidates_response_peer_before_bridge():
    from modules.tailscale_whois_transport import RemoteOperatorApprovalTransport
    from modules.remote_operator_auth import VerifiedOperatorIdentity
    from types import SimpleNamespace

    calls, deliveries = [], []
    transport = TailscalePrivateChallengeTransport(
        allowed_logins={"operator@example.com"},
        whois_fetcher=lambda _: {"user_login": "operator@example.com", "node_id": "n-1", "node_name": "pixel"},
        deliver_private=lambda identity, packet: deliveries.append((identity, packet)) or True,
    )
    class Bridge:
        def submit_response(self, **kwargs):
            calls.append(kwargs)
            return {"ok": True, "operator_identity": "operator@example.com"}
    wrapper = RemoteOperatorApprovalTransport(transport=transport, bridge=Bridge())
    identity = VerifiedOperatorIdentity("operator@example.com", "n-1", "pixel", "tailscale_localapi_whois")
    assert wrapper.send_to_verified_identity(
        identity, {"challenge": {
            "challenge_id": "c1", "operator_id": "operator@example.com",
            "device_id": "n-1", "tailscale_node_id": "n-1",
            "tailscale_peer": {"node_id": "n-1", "login": "operator@example.com",
                           "node_name": "pixel", "peer_ip": "", "source": "tailscale_localapi_whois"},
        }, "prompt": {"decisions": ["approve", "reject"]}})
    assert deliveries
    from types import SimpleNamespace
    request = SimpleNamespace(client=SimpleNamespace(host="100.100.20.30"), headers=_headers())
    result = wrapper.receive_signed_response(
        request=request, challenge_id="c1", decision="approve_once", signature_der_b64="signature")
    assert result["ok"] and len(calls) == 1
    spoofed = SimpleNamespace(client=SimpleNamespace(host="100.100.20.30"), headers=_headers(**{"x-forwarded-for": "100.100.20.31"}))
    import pytest
    with pytest.raises(PermissionError, match="untrusted_forwarded_headers"):
        wrapper.receive_signed_response(
            request=spoofed, challenge_id="c1", decision="approve_once", signature_der_b64="signature")
    assert len(calls) == 1


def test_permission_gate_rejects_protected_id_in_free_text_payload():
    result = resolve_tailscale_operator_permission(
        headers=_headers(), peer_ip="100.100.20.30",
        scope="operator.command.execute", allowed_logins={"operator@example.com"},
        whois_fetcher=lambda _: {"user_login": "operator@example.com", "node_id": "n-1", "node_name": "pixel"},
        payload={"note": "not an order but references 622748453"},
    )
    assert result["ok"] is False
    assert result["reason"] == "protected_position_excluded"
