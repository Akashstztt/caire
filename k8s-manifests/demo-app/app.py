"""
CAIRE Demo App
==============
A trivially simple Flask app used as the *target* of CAIRE's healing.
Endpoints exist specifically to trigger each crash type on demand, so
you can validate the full CAIRE pipeline end-to-end against a real
running pod instead of just unit tests.

    GET  /                  -> health check
    POST /simulate/oom       -> allocates memory until OOMKilled
    POST /simulate/crash     -> exits with non-zero code (CrashLoopBackOff)
    GET  /simulate/slow      -> sleeps past the liveness probe timeout
"""

from __future__ import annotations

import os
import sys
import time

from flask import Flask, jsonify

app = Flask(__name__)

_memory_hog: list[bytes] = []


@app.route("/", methods=["GET"])
def health() -> tuple:
    return jsonify({"status": "ok"}), 200


@app.route("/simulate/oom", methods=["POST"])
def simulate_oom() -> tuple:
    """Allocates memory in a tight loop until the kubelet OOMKills the
    container (because no Python-side exception is ever raised — the
    cgroup limit kills the process from outside)."""
    chunk_size_mb = 50
    while True:
        _memory_hog.append(bytearray(chunk_size_mb * 1024 * 1024))
        time.sleep(0.1)


@app.route("/simulate/crash", methods=["POST"])
def simulate_crash() -> tuple:
    """Exits immediately with a non-zero code to trigger CrashLoopBackOff
    on repeated restarts."""
    os._exit(1)


@app.route("/simulate/slow", methods=["GET"])
def simulate_slow() -> tuple:
    """Sleeps long enough to fail the configured liveness probe timeout."""
    time.sleep(30)
    return jsonify({"status": "finally awake"}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
