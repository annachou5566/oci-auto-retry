"""Durable, fail-closed OCI API cooldown shared across GitHub workflow runs."""
import base64
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

MIN_INTERVAL = 300
MAX_ALIGNMENT_WAIT = 60
MAX_STRIKES = 6
MAX_TIMESTAMP = 253402300799
STATE_BRANCH = "oci-hunter-state"
SAFE_OUTCOMES = {"AUDIT_ONLY", "NO_CAPACITY", "PENDING", "PENDING_NOTIFICATION",
                 "READY", "EXISTING_ARM", "NOT_ARMED", "WINDOW_CLOSED", "RATE_LIMIT"}


def validate(state):
    if not isinstance(state, dict) or set(state) != {"version", "not_before", "strikes", "lease"}:
        raise ValueError("Invalid cooldown state schema; do not launch.")
    if type(state["version"]) is not int or state["version"] != 1:
        raise ValueError("Unknown cooldown state version.")
    if type(state["not_before"]) is not int or not 0 <= state["not_before"] <= MAX_TIMESTAMP:
        raise ValueError("Invalid cooldown timestamp.")
    if type(state["strikes"]) is not int or not 0 <= state["strikes"] <= MAX_STRIKES:
        raise ValueError("Invalid cooldown counter.")
    if not isinstance(state["lease"], str) or (state["lease"] and not re.fullmatch(r"[0-9]+:[0-9]+", state["lease"])):
        raise ValueError("Invalid cooldown lease.")
    return state


def rate_limit_deadline(headers, strikes, now):
    """Return (not-before UTC epoch, next strikes, source); never cap Retry-After."""
    if type(strikes) is not int or not 0 <= strikes <= MAX_STRIKES:
        raise ValueError("Invalid cooldown counter.")
    header = next((v for k, v in (headers or {}).items() if k.lower() == "retry-after"), None)
    if header is None:
        # Conservative cadence-scale fallback, not an Oracle-mandated duration.
        deadline = math.ceil(now + min(1800 * 2 ** strikes, 86400))
        source = "fallback"
    else:
        value = str(header).strip()
        if re.fullmatch(r"[0-9]+", value):
            deadline = math.ceil(now + int(value))
        else:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    raise ValueError("Timezone missing")
                deadline = math.ceil(max(now, date.timestamp()))
            except (TypeError, ValueError, OverflowError):
                raise ValueError("Unrecognized Retry-After; stop for owner review.") from None
        source = "Retry-After"
    if not 0 <= deadline <= MAX_TIMESTAMP:
        raise ValueError("Unrepresentable Retry-After; stop for owner review.")
    return deadline, min(strikes + 1, MAX_STRIKES), source


def claim(state, owner, now):
    validate(state)
    if state["lease"]:
        raise ValueError("Prior OCI attempt unfinished; review inventory before resuming.")
    if now < state["not_before"]:
        return None
    return validate(dict(state, lease=owner, not_before=math.ceil(now + MIN_INTERVAL)))


def complete(state, owner, outcome, retry_not_before="", next_strikes=""):
    validate(state)
    if state["lease"] != owner or not owner:
        raise ValueError("Cooldown lease mismatch; stop for review.")
    if outcome not in SAFE_OUTCOMES:
        raise ValueError("Uncertain OCI outcome; preserve lease for review.")
    if outcome == "RATE_LIMIT":
        if not re.fullmatch(r"[0-9]+", retry_not_before or "") or not re.fullmatch(r"[0-9]+", next_strikes or ""):
            raise ValueError("Missing retry deadline; preserve lease.")
        deadline, strikes = int(retry_not_before), int(next_strikes)
        if not 0 <= deadline <= MAX_TIMESTAMP or strikes != min(state["strikes"] + 1, MAX_STRIKES):
            raise ValueError("Inconsistent retry deadline/counter.")
        return validate(dict(state, lease="", not_before=max(state["not_before"], deadline), strikes=strikes))
    return validate(dict(state, lease="", strikes=0))


def gh(method, endpoint, body=None):
    args = ["gh", "api", "--method", method, endpoint]
    if body is not None:
        args += ["--input", "-"]
    result = subprocess.run(args, input=json.dumps(body) if body is not None else None,
                            capture_output=True, text=True, timeout=25)
    if result.returncode:
        raise ValueError("GitHub cooldown state access failed; no additional OCI calls.")
    return json.loads(result.stdout)


def load():
    endpoint = "repos/" + os.environ["GITHUB_REPOSITORY"] + "/contents/cooldown.json"
    result = gh("GET", endpoint + "?ref=" + STATE_BRANCH)
    return validate(json.loads(base64.b64decode(result["content"]))), result["sha"], endpoint


def save(state, sha, endpoint):
    validate(state)
    content = base64.b64encode((json.dumps(state, separators=(",", ":")) + "\n").encode()).decode()
    gh("PUT", endpoint, {"branch": STATE_BRANCH, "sha": sha, "content": content,
                         "message": "Update OCI hunter cooldown state"})


def output(key, value):
    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
        f.write(f"{key}={value}\n")


def utc_text(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def main(command):
    state, sha, endpoint = load()
    if command == "check":
        print("COOLDOWN_STATE_READ_OK")
        return
    owner = os.environ["GITHUB_RUN_ID"] + ":" + os.environ["GITHUB_RUN_ATTEMPT"]
    if command == "begin":
        now = time.time()
        new = claim(state, owner, now)
        remaining = state["not_before"] - now
        if new is None and state["strikes"] == 0 and 0 < remaining <= MAX_ALIGNMENT_WAIT:
            print("COOLDOWN_ALIGN: waiting for", utc_text(state["not_before"]), flush=True)
            time.sleep(remaining)
            # Reload before acquiring the lease; never trust the pre-wait deadline.
            state, sha, endpoint = load()
            new = claim(state, owner, time.time())
        if new is None:
            print("COOLDOWN: no OCI requests before", utc_text(state["not_before"]))
            output("allowed", "false")
            output("outcome", "COOLDOWN")
            return
        save(new, sha, endpoint)
        output("strikes", state["strikes"])
        output("allowed", "true")
        print("COOLDOWN_GATE_OK: one guarded API session authorized.")
    elif command == "finish":
        if os.getenv("HUNTER_CONCLUSION") != "success":
            raise ValueError("OCI step failed or was interrupted; preserve lease for review.")
        new = complete(state, owner, os.environ.get("HUNTER_OUTCOME", ""),
                       os.environ.get("RETRY_NOT_BEFORE", ""), os.environ.get("NEXT_STRIKES", ""))
        save(new, sha, endpoint)
        print("COOLDOWN_STATE_SAVED: next permitted API session", utc_text(new["not_before"]))
    else:
        raise ValueError("Unknown cooldown command.")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as e:
        print("COOLDOWN_GUARD:", type(e).__name__, "- stopped; inspect state and OCI before retrying.")
        if isinstance(e, ValueError):
            print(str(e))
        sys.exit(1)
