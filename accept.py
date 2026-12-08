"""Exercise native candidate containers against the disposable Matrix and MinIO lab."""
import hashlib
import json
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
ENV = dict(line.split("=", 1) for line in (ROOT / "lab.env").read_text().splitlines())
PREFIX = ENV["AGENTTEAMS_RESOURCE_PREFIX"]
CONTROLLER = PREFIX + "controller"
MATRIX_API = "/_matrix/client/v3"
STATE_API = "/api/v1/runtime/matrix"
ENCODE = lambda value: quote(value, safe="")


def docker(*args, body=None):
    result = subprocess.run(["docker", *args], input=body, text=True, capture_output=True, timeout=70)
    if result.returncode:
        raise RuntimeError(f"docker {args[0]} failed: {result.stderr.strip()[:350]}")
    return result.stdout.strip()


def service(port):
    return "http://" + docker("port", CONTROLLER, str(port)).splitlines()[0]


def request(base, path, method="GET", token=None, data=None, headers=None):
    fields = {"Content-Type": "application/json", **(headers or {})}
    if token:
        fields["Authorization"] = f"Bearer {token}"
    body = json.dumps(data).encode() if data is not None else None
    try:
        with urlopen(Request(base + path, body, fields, method=method), timeout=12) as response:
            return json.load(response)
    except HTTPError as error:
        message = error.read().decode(errors="replace")[:300]
        raise RuntimeError(f"{method} {path.split('?')[0]} returned HTTP {error.code}: {message}") from None


def wait_for(name, condition, seconds=150):
    end = time.monotonic() + seconds
    last = None
    while time.monotonic() < end:
        try:
            if value := condition():
                return value
        except (RuntimeError, KeyError, OSError) as error:
            last = error
        time.sleep(1)
    raise RuntimeError(f"{name} timed out: {last}")


def event_key(room, event):
    return hashlib.sha256(json.dumps([room, event], separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def deadline(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


@contextmanager
def freeze_native(worker):
    # Pause the processes without putting Docker's container state into Paused.
    # The latter makes the Controller correctly reject any Worker-scoped API call.
    signal_children = """
import os, signal, sys
for pid in [int(p) for p in os.listdir('/proc') if p.isdecimal()]:
    if pid > 1 and pid not in {os.getpid(), os.getppid()}:
        try:
            os.kill(pid, getattr(signal, sys.argv[1]))
        except ProcessLookupError:
            pass
"""
    docker("kill", "--signal", "STOP", worker)
    try:
        docker("exec", worker, "python3", "-c", signal_children, "SIGSTOP")
        yield
    finally:
        try:
            docker("exec", worker, "python3", "-c", signal_children, "SIGCONT")
        finally:
            docker("kill", "--signal", "CONT", worker)


class Acceptance:
    def __init__(self, runtime, tag):
        self.runtime = runtime
        self.run_id = secrets.token_hex(4)
        self.name = f"case-{runtime}-{self.run_id}"
        self.worker = PREFIX + "worker-" + self.name
        image_runtime = {"deepseek-harness": "deepseek"}.get(runtime, runtime)
        self.image = f"agentteams-1814/{image_runtime}:{tag}"
        self.matrix_url = service(6167)
        self.controller_url = service(8090)
        self.human = self.login()
        self.worker_token = None
        self.worker_user = None

    def login(self):
        saved = ROOT / "admin-token"
        if not saved.is_file():
            credentials = self.matrix("/login", method="POST", data={
                "type": "m.login.password",
                "identifier": {"type": "m.id.user", "user": ENV["AGENTTEAMS_ADMIN_USER"]},
                "password": ENV["AGENTTEAMS_ADMIN_PASSWORD"],
                "device_id": "AT1814-LAB-HUMAN",
            })
            saved.touch(mode=0o600)
            saved.write_text(credentials["access_token"])
        return saved.read_text().strip()

    def matrix(self, path, method="GET", data=None, token=None):
        return request(self.matrix_url, MATRIX_API + path, method, token or getattr(self, "human", None), data)

    def state(self, path="", data=None, snapshot=None):
        headers = {"X-AgentTeams-Reply-Scope": "device-v1"}
        if snapshot:
            headers["If-Match"] = snapshot["etag"]
            headers["X-AgentTeams-Process-ID"] = snapshot["state"]["active_start"]["process_id"]
        return request(self.controller_url, STATE_API + path, "POST" if data is not None else "GET",
                       self.worker_token, data, headers)

    def emit(self, case, **details):
        print(json.dumps({"runtime": self.runtime, "run": self.run_id, "case": case, **details}), flush=True)

    def create(self):
        checks = () if self.runtime == "openhuman" else (
            "--llm-heartbeat-enabled=false", "--autonomous-checks-enabled=false",
        )
        docker("exec", CONTROLLER, "agt", "create", "worker", "--name", self.name,
               "--image", self.image, "--runtime", self.runtime, "--no-wait", *checks)
        self.worker_token = wait_for("Worker-scoped API token", lambda: docker(
            "exec", self.worker, "sh", "-c", 'cat "$AGENTTEAMS_AUTH_TOKEN_FILE"'))
        snapshot = wait_for("native durable sync token", lambda: (
            s if (s := self.state())["state"]["consumers"] else None))
        self.worker_user = next(iter(snapshot["state"]["consumers"].values()))["account"]
        info = json.loads(docker("exec", CONTROLLER, "agt", "get", "workers", self.name, "-o", "json"))
        room = info["roomID"]
        self.matrix("/join/" + ENCODE(room), "POST", {})
        self.emit("candidate", image=self.image, image_id=docker("inspect", "--format", "{{.Image}}", self.worker),
                  matrix_account=self.worker_user, container=self.worker)
        self.roundtrip(room, "baseline")
        return room

    def create_room(self, label):
        return self.matrix("/createRoom", "POST", {
            "name": f"{self.name}-{label}", "preset": "private_chat",
        })["room_id"]

    def invite(self, room):
        self.matrix(f"/rooms/{ENCODE(room)}/invite", "POST", {"user_id": self.worker_user})

    def joined(self, room):
        return self.worker_user in self.matrix(f"/rooms/{ENCODE(room)}/joined_members")["joined"]

    def send(self, room, label, mention=True):
        marker = f"AT1814-{self.run_id}-{label}"
        content = {"msgtype": "m.text" if mention else "m.notice", "body": marker}
        if mention:
            content["m.mentions"] = {"user_ids": [self.worker_user]}
            content["body"] = f"@{self.name} {marker}"
        event = self.matrix(f"/rooms/{ENCODE(room)}/send/m.room.message/{secrets.token_hex(8)}",
                            "PUT", content)["event_id"]
        return event, marker

    def messages(self, room):
        return self.matrix(f"/rooms/{ENCODE(room)}/messages?dir=b&limit=100")["chunk"]

    def replies(self, room, marker):
        return [event for event in self.messages(room)
                if event.get("sender") == self.worker_user and
                event.get("content", {}).get("body", "").strip() == f"reply-{marker}"]

    def check_reply(self, room, source, marker):
        try:
            replies = wait_for(f"exact native reply to {marker}", lambda: self.replies(room, marker))
        except RuntimeError:
            observed = [event["content"].get("body", "")[:160] for event in self.messages(room)
                        if event.get("sender") == self.worker_user and event.get("type") == "m.room.message"]
            self.emit("reply-timeout", room=room, source=source, marker=marker, observed=observed[:5])
            raise
        assert len(replies) == 1, (marker, [r["event_id"] for r in replies])
        self.emit("matrix-reply", room=room, source=source, marker=marker, reply=replies[0]["event_id"])
        return replies[0]

    def roundtrip(self, room, label):
        return self.check_reply(room, *self.send(room, label))

    def store_state(self, state):
        key = f'{ENV["AGENTTEAMS_FS_BUCKET"]}/{state["member_prefix"]}/runtime/matrix/state.json'
        payload = json.dumps(state)
        docker("exec", "-i", CONTROLLER, "sh", "-ec",
               'file=$(mktemp); trap \'rm -f "$file"\' EXIT; cat > "$file"; mc cp --disable-multipart "$file" "$1"',
               "fixture", "lab/" + key, body=payload)
        object_info = json.loads(docker("exec", CONTROLLER, "mc", "stat", "--json", "lab/" + key))
        assert object_info["etag"].strip('"') == hashlib.md5(payload.encode()).hexdigest(), object_info
        assert self.state()["state"] == state

    def s1_s2(self, healthy):
        affected = self.create_room("gap")
        self.invite(affected)
        wait_for("affected room joined", lambda: self.joined(affected))
        self.roundtrip(affected, "before-gap")
        for index in range(53):
            self.send(affected, f"history-{index}", mention=False)
        sync_filter = {"room": {"rooms": [affected], "timeline": {"limit": 1}}}
        query = urlencode({"timeout": 0, "filter": json.dumps(sync_filter)})
        gap = self.matrix("/sync?" + query)["rooms"]["join"][affected]["timeline"]["prev_batch"]
        invitation = self.create_room("invite-after-failure")
        missing = hashlib.sha256(f"missing-row-{self.run_id}".encode()).hexdigest()
        with freeze_native(self.worker):
            state = self.state()["state"]
            prior_cursors = state["consumers"]
            room = state["rooms"][affected]
            room.setdefault("gaps", []).append(gap)
            room.setdefault("backfill", {})[gap] = {
                "from_token": gap, "until": "$lab-event-outside-retained-history",
                "before": "", "deadline": deadline(115),
            }
            state["pending"].insert(0, missing)
            self.store_state(state)
            self.invite(invitation)
            a = self.send(affected, "S1-affected")
            b = self.send(healthy, "S1-healthy")
        self.check_reply(affected, *a)
        self.check_reply(healthy, *b)
        after = self.state()["state"]
        backfill = after["rooms"][affected]["backfill"][gap]
        assert backfill.get("scanned") == 50 and backfill.get("degraded") == "budget", backfill
        self.emit("S1-pass", affected=affected, healthy=healthy, gap=gap, backfill=backfill)
        wait_for("new invite joined while unavailable input stays pending", lambda: self.joined(invitation))
        self.roundtrip(invitation, "S2-invite")
        after = self.state()["state"]
        assert missing in after["pending"] and prior_cursors != after["consumers"]
        self.emit("S2-pass", retained_missing_input=missing, invite=invitation)
        return affected, gap, backfill

    def execution(self, room, event):
        return self.state(f"/events/{event_key(room, event)}/execution")

    def seed_unknown(self, room):
        event, marker = self.send(room, "S3-unknown-tool")
        source = next(item for item in self.messages(room) if item["event_id"] == event)
        snapshot = self.state()
        active = snapshot["state"]["active_start"]
        identity = {"instance_id": active["instance_id"], "process_id": active["process_id"]}
        self.state(data={**identity, "action": "ingest", "inputs": [{
            "room_id": room, "event_id": event, "intent": "message", "work": {"kind": "message"},
            "input": {name: source[name] for name in ("sender", "type", "origin_server_ts", "content")},
        }]}, snapshot=snapshot)
        ep = f"/events/{event_key(room, event)}/execution"
        headers = {"X-AgentTeams-Process-ID": active["process_id"], "X-AgentTeams-Reply-Scope": "device-v1"}

        def post(old, data):
            return request(self.controller_url, STATE_API + ep, "POST", self.worker_token, data,
                           {**headers, "If-Match": old["etag"]})

        old = self.execution(room, event)
        claimed = post(old, {**identity, "action": "claim", "generation": old["execution"].get("generation", 0)})
        digest = hashlib.sha256(marker.encode()).hexdigest()
        evidence = json.dumps([{"id": "previous-call", "name": "fixture_unknown_tool", "arguments_sha256": digest}])
        saved = post(claimed, {**identity, "action": "checkpoint", "generation": claimed["execution"]["generation"],
                              "checkpoint": {"version": 1, "operation": {
                                  "id": "tools:" + digest, "state": "started", "evidence": evidence,
                              }}})
        assert saved["recovery"] == "verify"
        return event, marker, saved["execution"]["checkpoint"]["operation"]

    def s3_s4(self, healthy, affected, gap, backfill):
        unknown_room = self.create_room("unknown")
        self.invite(unknown_room)
        wait_for("unknown-tool test room joined", lambda: self.joined(unknown_room))
        self.roundtrip(unknown_room, "S3-room-ready")
        with freeze_native(self.worker):
            unknown, unknown_marker, operation = self.seed_unknown(unknown_room)
            marker = f"AT1814-{self.run_id}-S3-drop-ack"
            rule = ROOT / "faults" / ("reply-" + marker)
            rule.touch()
        source, marker = self.send(healthy, "S3-drop-ack")
        try:
            reply = self.check_reply(healthy, source, marker)
            log = docker("logs", PREFIX + "matrix-proxy")
            faults = [item for line in log.splitlines() if (item := json.loads(line)).get("reply") == "reply-" + marker]
            assert faults and all(item["event_id"] == reply["event_id"] for item in faults), faults
            original = self.execution(healthy, source)
            delivery_before_restart = original["execution"]["checkpoint"]["delivery"]
            assert delivery_before_restart in {"pending", "delivered"}, original
            original_count = sum(row.get("marker") == marker for row in self.model_requests())
            assert original_count > 0
            previous = self.state()["state"]["active_start"]
            started = docker("inspect", "--format", "{{.State.StartedAt}}", self.worker)
            docker("restart", "--time", "2", self.worker)
        finally:
            rule.unlink(missing_ok=True)

        active = wait_for("restarted native recovery process", lambda: (
            s if (s := self.state()["state"]["active_start"]) != previous else None))
        assert docker("inspect", "--format", "{{.State.StartedAt}}", self.worker) != started
        delivered = wait_for("durable acknowledgement after restart", lambda: (
            e if (e := self.execution(healthy, source))["execution"]["checkpoint"]["delivery"] == "delivered" else None))
        assert delivered["execution"].get("message_attempts") == original["execution"].get("message_attempts")
        pinned = self.execution(unknown_room, unknown)
        assert pinned["recovery"] == "verify" and pinned["execution"]["checkpoint"]["operation"] == operation
        model_requests = self.model_requests()
        assert sum(entry.get("marker") == marker for entry in model_requests) == original_count
        assert not any(entry.get("marker") == unknown_marker for entry in model_requests)
        assert [item["event_id"] for item in self.replies(healthy, marker)] == [reply["event_id"]]
        self.emit("S3-pass", source=source, room=healthy, dropped=faults, unknown_event=unknown,
                  reply=reply["event_id"], delivery_before_restart=delivery_before_restart)
        post = self.roundtrip(healthy, "S4-after-restart")
        assert self.state()["state"]["rooms"][affected]["backfill"][gap] == backfill
        self.emit("S4-pass", previous_process=previous, current_process=active, preserved_gap=gap, reply=post["event_id"])

    def model_requests(self):
        return [json.loads(row) for row in docker("logs", PREFIX + "model").splitlines()]

    def native_unresolved_room(self, healthy):
        blocked = self.create_room("undecodable")
        self.invite(blocked)
        wait_for("undecodable test room joined", lambda: self.joined(blocked))
        invite = self.create_room("invite-during-undecodable-sync")
        with freeze_native(self.worker):
            poison = self.matrix(f"/rooms/{ENCODE(blocked)}/send/m.room.encrypted/{self.run_id}",
                                 "PUT", {"algorithm": "isolated.unsupported-fixture"})["event_id"]
            source, marker = self.send(healthy, "S2-health-while-native-decode-unresolved")
            self.invite(invite)
        reply = self.check_reply(healthy, source, marker)
        wait_for("invitation handled while native decoding remains unresolved", lambda: self.joined(invite))
        log = docker("logs", PREFIX + "matrix-proxy")
        batches = [item for line in log.splitlines()
                   if (item := json.loads(line)).get("event") == "undecodable-sync"
                   and item["event_id"] == poison]
        assert batches and all(item["room"] == blocked for item in batches), batches
        cursors = self.state()["state"]["consumers"].values()
        sdk_cursors = [value["token"] for value in cursors
                       if value["format"] == "matrix-rust-sdk-sync-v3" and value["account"] == self.worker_user]
        assert sdk_cursors == [batches[-1]["since"]], (sdk_cursors, batches)
        assert sdk_cursors[0] not in {item["next_batch"] for item in batches}, (sdk_cursors, batches)
        self.emit("S2-sdk-pass", unresolved_room=blocked, unresolved_event=poison, invitation=invite,
                  healthy_room=healthy, healthy_source=source, reply=reply["event_id"],
                  batches=batches, cursor_held=True)


if __name__ == "__main__":
    runtime, tag = sys.argv[1:3]
    acceptance = Acceptance(runtime, tag)
    room = acceptance.create()
    affected, gap, backfill = acceptance.s1_s2(room)
    acceptance.s3_s4(room, affected, gap, backfill)
    if runtime == "openhuman":
        acceptance.native_unresolved_room(room)
