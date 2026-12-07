"""Plugin-level Antigravity/AGY CLI Stop hook: unread-message-only continuation."""

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request


BASE_DIR = pathlib.Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / 'relay_config.json'


def _hub_url():
    env_url = os.environ.get('TEAM_HUB_URL', '').strip()
    if env_url:
        return env_url.rstrip('/')
    if CONFIG_PATH.is_file():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding='utf-8-sig'))
            if isinstance(raw, dict) and raw.get('hub_url'):
                return str(raw['hub_url']).strip().rstrip('/')
        except (OSError, ValueError):
            pass
    return 'http://127.0.0.1:58767'


def _hub_token():
    token = os.environ.get('TEAM_HUB_TOKEN', '').strip()
    if token or os.name != 'nt':
        return token
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment', 0, winreg.KEY_QUERY_VALUE) as key:
            val, _ = winreg.QueryValueEx(key, 'TEAM_HUB_TOKEN')
            return val.strip() if isinstance(val, str) else ''
    except OSError:
        return ''


def run(payload):
    if not isinstance(payload, dict):
        return {}
    if payload.get('continuationActive'):
        return {}
    reason_code = payload.get('terminationReason')
    if reason_code and reason_code != 'NO_TOOL_CALL':
        return {}
    session_id = payload.get('conversationId') or payload.get('session_id')
    if not isinstance(session_id, str) or not session_id.strip():
        return {}
    token = _hub_token()
    if not token:
        return {}
    body = json.dumps({'session_id': session_id.strip()}, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        f'{_hub_url()}/agy-cli/stop-inbox',
        data=body,
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json; charset=utf-8',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=0.45) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except (OSError, ValueError, urllib.error.URLError):
        return {}
    delivery = data.get('delivery') if isinstance(data, dict) else None
    prompt = delivery.get('prompt') if isinstance(delivery, dict) else None
    if not prompt:
        return {}
    return {
        'decision': 'continue',
        'reason': (
            prompt
            + '\n\n[Team Hub] 收尾前收到队友消息；请先确保 wait-inbox 以 IsDaemon=true（不要设置 NotificationTimeoutSeconds）在后台运行，再处理本条消息。'
        ),
    }


def main():
    if sys.stdin is None or sys.stdout is None:
        return 0
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    print(json.dumps(run(payload), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
