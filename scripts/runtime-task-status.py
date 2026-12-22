"""Owner-only task-admission status and guarded quarantine recovery.

Recovery never runs automatically and never starts inference or trading. It
requires an explicit confirmation flag, closed producer ports, idle local
models, and an audited single transaction that removes only a quarantined row.
"""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.task_admission import AdmissionRecoveryRefused, recover_quarantined

# Active Niblit request producers and managed edge gateways: Core, Cloud, Lean,
# mobile gateway/portal, lean paper trading runtime, memory desk, client portal,
# MCP gateways, desktop commander, local model MCP, MCS, Buffy and Gordon.
PRODUCER_PORTS = (
    8801, 8791, 8792, 8768, 8100, 8772, 8214,
    8794, 8795, 8796, 8797, 8798, 8806, 8807,
)
# Local llama.cpp model servers that may still hold a request.
MODEL_PORTS = (8766, 8767)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--recover', action='store_true')
    parser.add_argument('--confirm-producers-stopped', action='store_true')
    args = parser.parse_args()
    values = dotenv_values(ROOT / '.env')
    ledger = values.get('NIBLIT_MEMORY_LAB_LEDGER')
    if not ledger or not Path(ledger).is_file():
        raise SystemExit('Configured authority ledger is unavailable')
    db = sqlite3.connect(ledger, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        if not args.recover:
            row = db.execute(
                'SELECT state,owner,started FROM task_admission WHERE singleton=1'
            ).fetchone()
            print(json.dumps({'state': row[0], 'owner': row[1], 'started': row[2]}
                             if row else {'state': 'idle'}))
            return
        result = recover_quarantined(
            db,
            confirm_producers_stopped=args.confirm_producers_stopped,
            producer_ports=PRODUCER_PORTS,
            model_ports=MODEL_PORTS,
            key_path=ROOT / 'runtime/client-portal/gguf-api-key',
        )
        print(json.dumps(result))
    except AdmissionRecoveryRefused as exc:
        raise SystemExit(str(exc))
    finally:
        db.close()


if __name__ == '__main__':
    main()
