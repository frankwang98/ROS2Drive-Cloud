"""Verify the Cloud API round trip through an MQTT broker and the native C++ runner."""
import argparse
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from uuid import uuid4


def wait_for(label, read, ready, timeout=20):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = read()
            if ready(last):
                print(f"PASS {label}", flush=True)
                return last
        except HTTPError as exc:
            if exc.code not in (404, 503):
                raise
            last = repr(exc)
        except (URLError, TimeoutError) as exc:
            last = repr(exc)
        time.sleep(0.15)
    raise AssertionError(f"Timed out waiting for {label}; last response: {str(last)[:2000]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--robot-id", default="native-ci")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    prefix = f"/api/v2/robots/{quote(args.robot_id, safe='')}"

    def request(path, body=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {} if body is None else {"Content-Type": "application/json"}
        with urlopen(Request(base + path, data=data, headers=headers), timeout=3) as response:
            return json.load(response)

    def snapshot():
        return request(prefix + "/snapshot")

    def runtime(snap):
        return snap["typed"].get("runtime_status", {}).get("payload", {})

    def pose(snap):
        return snap["robot"]["telemetry"].get("sdc/odometry", {}).get("value", {}).get("pose")

    def mission_path(mission_id):
        return prefix + "/missions/" + mission_id

    def dispatch(mission_id, from_pose, distance):
        # Use a short straight section at the start of the port_transport scenario.
        begin = {"x": from_pose["x"], "y": from_pose["y"], "theta": 0}
        end = {**begin, "x": begin["x"] + distance}
        published = request(prefix + "/missions", {
            "mission_id": mission_id, "mission_type": 1, "route": [begin, end],
            "speed_limit": 1, "goal_tolerance": 0.55, "timeout_s": 20,
            "allow_preempt": True,
        })
        assert published["mission_id"] == mission_id and published["status"] == "PUBLISHED", published

    def terminal(mission_id, expected):
        def matches(snap):
            result = snap["typed"].get("mission_result", {}).get("payload", {})
            return (result.get("mission_id") == mission_id
                    and result.get("final_state") == expected)
        wait_for(f"{mission_id} result returned by C++ via MQTT: {expected}", snapshot, matches)
        wait_for(f"{mission_id} terminal state available from Cloud API",
                 lambda: request(mission_path(mission_id)),
                 lambda row: row.get("status") == expected)

    wait_for("Cloud API ready", lambda: request("/healthz"), lambda row: row["status"] == "ok")
    initial = wait_for(
        "native heartbeat, odometry and runtime visible over Cloud API",
        snapshot,
        lambda snap: snap["robot"]["connection"]["state"] == "ONLINE"
        and pose(snap) and runtime(snap).get("mission_id") == "port-transport",
    )
    start_pose = pose(initial)
    run_id = uuid4().hex[:12]
    done = f"native-{run_id}-finish"
    dispatch(done, start_pose, 2)
    terminal(done, "SUCCEEDED")
    after = wait_for("native odometry moved along the dispatched route", snapshot,
                     lambda snap: pose(snap) and pose(snap)["x"] > start_pose["x"] + 1)

    canceled = f"native-{run_id}-cancel"
    dispatch(canceled, pose(after), 8)
    wait_for("C++ activated exactly the dispatched mission", snapshot,
             lambda snap: runtime(snap).get("mission_id") == canceled
             and runtime(snap).get("mission_state") == "ACTIVE")
    response = request(mission_path(canceled) + "/cancel", {})
    assert response["status"] == "PUBLISHED", response
    terminal(canceled, "CANCELED")


if __name__ == "__main__":
    main()
