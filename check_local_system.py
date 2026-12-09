"""Read-only local setup check; --query exercises the actual PDF/LLM pipeline.

No index rebuild, model download or database migration. Writes a JSON diagnosis
only. Run with the same virtual environment and variables as start_fuelcast.cmd.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--query', help='Optional natural-language rule question')
    parser.add_argument('--ship-id', default='FUELCAST-CPS-POSEIDON')
    parser.add_argument('--start', default='2025-01-01 00:00:00')
    parser.add_argument('--end', default='2026-01-01 00:00:00')
    parser.add_argument('--output', default='outputs/diagnostic.json')
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    os.environ.setdefault('MARITIME_PROJECT_ROOT', str(root))
    os.environ.setdefault('MARITIME_DB_PATH', str(root / 'data/fuelcast_poseidon.db'))
    result = {'release': '2026.12.06-chat-workspace-r2', 'time_utc': datetime.now(timezone.utc).isoformat(), 'checks': {}}
    started = time.monotonic()
    try:
        import app
        for name, check in (
            ('operational_context', lambda: app.validated_context(args.ship_id, None, args.start, args.end)),
            ('rule_index', lambda: app.BACKENDS.get('rag').status()),
            ('local_model', lambda: app.BACKENDS.get('router').check_connection()),
        ):
            try:
                result['checks'][name] = {'ok': True, 'detail': check()}
                print(f'OK {name}', flush=True)
            except Exception as exc:
                result['checks'][name] = {'ok': False, 'error': str(exc)}
                print(f'FAIL {name}: {exc}', flush=True)
        if args.query:
            context_check = result['checks']['operational_context']
            if not context_check['ok']:
                raise RuntimeError('운항 DB를 확인한 뒤 질문 시험을 실행하세요.')
            response = app.execute_job('diagnostic', 'copilot', {
                'query': args.query, 'mode': '규정 검색', 'context': context_check['detail']})
            result['query'] = args.query
            result['response'] = response
            result['model_diagnostics'] = app.BACKENDS.get('router').diagnostics()
            print(response['answer'], flush=True)
    except Exception as exc:
        result['error'] = str(exc)
        print(f'FAIL {exc}', flush=True)
    result['elapsed_seconds'] = round(time.monotonic() - started, 2)
    result['ok'] = (bool(result['checks']) and all(c['ok'] for c in result['checks'].values())
                    and 'error' not in result
                    and result.get('response', {}).get('answer_state', 'complete') == 'complete')
    path = Path(args.output).expanduser()
    if not path.is_absolute():
        path = root / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    print(f'Diagnostic: {path.resolve()}')
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
