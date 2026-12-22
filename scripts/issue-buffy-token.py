#!/usr/bin/env python3
"""Issue a short-lived Buffy MCP bearer token into D:/NiblitAIOS/secrets/buffy.token.

The token is never printed. Niblit identity limits the lifetime to 3600 seconds.
Usage:
    python scripts/issue-buffy-token.py [--ttl 3600] [--out D:/NiblitAIOS/secrets/buffy.token]
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _core_issuer() -> str:
    try:
        runtime = json.loads((ROOT / "config" / "runtime.r23.json").read_text(encoding="utf-8"))
        return str(runtime.get("core", {}).get("env", {}).get("NIBLIT_EXTERNAL_ISSUER") or "")
    except Exception:
        return ""


def _claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except Exception:
        return {}


def main() -> int:
    parser = argparse.ArgumentParser(description="Write a short-lived Buffy MCP token file; never prints the token.")
    parser.add_argument("--ttl", type=int, default=3600, help="Lifetime in seconds, 60-3600 (default 3600).")
    parser.add_argument("--out", default="D:/NiblitAIOS/secrets/buffy.token", help="Token file path.")
    args = parser.parse_args()

    os.environ.setdefault("NIBLIT_EXTERNAL_JWT_SECRET_FILE",
                          "D:/NiblitAIOS/secrets/external-jwt.secret")
    from modules import external_identity

    ttl = max(60, min(int(args.ttl), 3600))
    issuer = _core_issuer() or None
    token = external_identity.issue_token("buffy.agent", ttl_seconds=ttl, issuer_override=issuer)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(out, 0o600)
    except OSError:
        pass
    claims = _claims(token)
    expires = claims.get("exp")
    expires_text = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires)) if expires else "unknown"
    print(json.dumps({"ok": True, "principal": "buffy.agent", "token_file": str(out),
                      "expires_at_utc": expires_text, "token_printed": False}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
