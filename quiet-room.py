import json
import sys
from urllib.parse import urlencode

from accept import Acceptance

lab = Acceptance("openhuman", sys.argv[1])
room = lab.create_room("quiet-full-state")
since = lab.matrix("/sync?timeout=0")["next_batch"]
params = {"since": since, "timeout": 0}
delta = lab.matrix("/sync?" + urlencode(params))
full = lab.matrix("/sync?" + urlencode({**params, "full_state": "true"}))
quiet = full["rooms"]["join"][room]
assert room not in delta.get("rooms", {}).get("join", {}), delta
assert not quiet.get("timeline", {}).get("events", []), quiet
assert any(event["type"] == "m.room.member" and event["content"]["membership"] == "join"
           for event in quiet["state"]["events"]), quiet
print(json.dumps({"room": room, "since": since, "timeline": "unchanged", "membership_restored": True}))
