"""Process-local 4011/429 protection shared by independent requests."""
import math
import os
import threading
import time


def _positive(name, default):
    try:
        return max(1, int(os.environ.get("TRAE_4011_" + name, default)))
    except ValueError:
        return default


class ModelBreaker:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.window = _positive("WINDOW", 60)
        self.threshold = _positive("DISTINCT_ACCOUNTS", 3)
        self.base = _positive("BREAKER_SECONDS", 60)
        self.maximum = max(self.base, _positive("BREAKER_MAX_SECONDS", 900))
        self.lock = threading.Lock()
        self.states = {}
        self.recovery = {}
        self.gap = min(500, _positive("RECOVERY_GAP_MS", 150)) / 1000

    def recovery_delay(self, key):
        """Space out the first few opens after a successful half-open trial."""
        with self.lock:
            now = self.clock()
            due = now
            for target in ((key[0], None), key):
                if target in self.recovery:
                    start, following = self.recovery[target]
                    if now >= start + self.gap * 4:
                        del self.recovery[target]
                    else:
                        due = max(due, following)
            for target in ((key[0], None), key):
                if target in self.recovery:
                    start, _ = self.recovery[target]
                    self.recovery[target] = (start, min(start + 4 * self.gap, due + self.gap))
            return due - now

    def _prune(self, now):
        for key, (start, _) in list(self.recovery.items()):
            if now >= start + 4 * self.gap:
                del self.recovery[key]
        for key, state in list(self.states.items()):
            if not state["delay"] and state["probe"] is None and now > state["last"] + self.window:
                del self.states[key]

    def admit(self, key, owner):
        """Return seconds to wait. Only one request owns a half-open trial."""
        with self.lock:
            now = self.clock()
            self._prune(now)
            # Serialize new requests to a recently throttled model until it recovers.
            trials = []
            for target in ((key[0], None), key):
                state = self.states.get(target)
                if not state:
                    continue
                if now < state["until"]:
                    return math.ceil(state["until"] - now)
                if state["probe"] is not None and state["probe"] is not owner:
                    return 1
                trials.append(state)
            for state in trials:
                state["probe"] = owner
            return 0

    def _pause(self, key, now, accounts, reason, retry_after):
        state = self.states.setdefault(key, dict(delay=0, until=0, probe=None))
        if not state["delay"] or now >= state["until"]:
            state["delay"] = min(self.maximum, state["delay"] * 2 or self.base)
            state.update(until=now + state["delay"], probe=None)
        state.update(last=now, reason=reason, accounts=accounts,
                     until=max(state["until"], now + retry_after))
        return math.ceil(state["until"] - now)

    def refuse(self, key, uid, reason, retry_after=0):
        with self.lock:
            now = self.clock()
            self._prune(now)
            state = self.states.setdefault(key, dict(delay=0, until=0, probe=None))
            state["last"] = now
            events = {u: t for u, t in state.get("events", {}).items() if now-t <= self.window}
            events[uid] = now
            state["events"] = events
            wait = 0
            if state["delay"] or len(events) >= self.threshold:
                wait = self._pause(key, now, len(events), reason, retry_after)
            # A single noisy model or a single account cannot pause the whole realm.
            shared = (key[0], None)
            groups = []
            for (realm, model), row in self.states.items():
                if realm == key[0] and model is not None:
                    recent = {u for u, t in row.get("events", {}).items() if now-t <= self.window}
                    if len(recent) >= 2:
                        groups.append(recent)
            distinct = set().union(*groups)
            if shared in self.states or (len(groups) >= 2 and len(distinct) >= self.threshold):
                count = max(len(distinct), self.states.get(shared, {}).get("accounts", 0))
                wait = max(wait, self._pause(shared, now, count, reason, retry_after))
            return wait

    def finish(self, key, owner, success=False):
        with self.lock:
            for target in ((key[0], None), key):
                state = self.states.get(target)
                if state and state["probe"] is owner:
                    if success:
                        if state["delay"]:
                            now = self.clock()
                            self.recovery[target] = (now, now + self.gap)
                        del self.states[target]
                        if target[1] is None:
                            for (realm, _), row in self.states.items():
                                if realm == key[0]:
                                    row.pop("events", None)
                    else:
                        state["probe"] = None

    def snapshot(self):
        with self.lock:
            now = self.clock()
            self._prune(now)
            return [dict(realm=realm, model=model, reason=s["reason"],
                         accounts=s["accounts"], wait=max(0, math.ceil(s["until"]-now)),
                         probing=s["probe"] is not None)
                    for (realm, model), s in self.states.items() if s["delay"]]
