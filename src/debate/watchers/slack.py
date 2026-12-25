"""Poll top-level messages. Advance only after the caller persists the batch."""
from debate.slack_bridge import parse_agenda

#: 단독으로 보낸 명령 메시지 → 알림 종류. 대소문자·앞뒤 공백을 무시한다.
COMMANDS = {
    "[상태]": "status",
    "[STATUS]": "status",
    "[TOKEN-REPORT]": "tokens",
    "[TOKEN]": "tokens",
    "[비용]": "tokens",
}


async def poll(web, channel, oldest, inclusive=False):
    params = dict(channel=channel, oldest=oldest, limit=100)
    if inclusive:
        params["inclusive"] = True
    high = oldest
    items = {}
    while True:
        page = await web._call("conversations.history", params)
        for m in page["messages"]:
            ts = m["ts"]
            high = max(high, ts, key=float)
            if m.get("bot_id") or m.get("subtype") or m.get("thread_ts", ts) != ts:
                continue
            command = COMMANDS.get((m.get("text") or "").strip().upper())
            if command:
                items[f"{command}:{ts}"] = dict(thread=ts, notice=command)
                continue
            a = parse_agenda(m, default_channel=channel)
            if a:
                items[ts] = dict(topic=a.topic, user=m.get("user", ""), thread=ts)
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            if page.get("has_more"):
                raise RuntimeError("incomplete history")
            return high, items
        params["cursor"] = cursor
