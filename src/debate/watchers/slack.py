"""Poll top-level messages. Advance only after the caller persists the batch."""
from debate.slack_bridge import parse_agenda


async def poll(web, channel, oldest):
    params = dict(channel=channel, oldest=oldest, limit=100)
    high = oldest
    items = {}
    while True:
        page = await web._call("conversations.history", params)
        for m in page["messages"]:
            ts = m["ts"]
            high = max(high, ts, key=float)
            if m.get("bot_id") or m.get("subtype") or m.get("thread_ts", ts) != ts:
                continue
            if (m.get("text") or "").strip().upper() in {"[상태]", "[STATUS]"}:
                items["status:" + ts] = dict(thread=ts, notice="status")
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
