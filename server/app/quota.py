"""Keep only normalized window counters, never CLI transcripts."""
import json
import time

_last = {}
_windows = ('five_hour', 'seven_day')
_MAX_RESET = 253402289000  # Shared timestamp ceiling with both desktop clients.


def record(line):
    try:
        event = json.loads(line)
        if event.get('type') != 'rate_limit_event':
            return
        windows = event['rate_limit_info']['unifiedWindows']
        now = int(time.time())
        result = {}
        for key in _windows:
            item = windows.get(key)
            if not isinstance(item, dict):
                continue
            used, reset = item.get('utilization'), item.get('resetsAt')
            if (type(used) in (float, int) and 0 <= used <= 1
                    and (reset is None or (type(reset) is int and now < reset <= _MAX_RESET))):
                result[key] = dict(used_percentage=round(used * 100, 2), resets_at=reset)
        if not result:
            return  # Keep the timestamp and allow the previous windows to expire.
        _last.clear()
        _last.update(result, updated_at=now)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return


def snapshot():
    now = time.time()
    return dict(updated_at=_last.get('updated_at'), **{
        k: _last[k] if k in _last and (_last[k]['resets_at'] is None or _last[k]['resets_at'] > now) else None
        for k in _windows
    })
