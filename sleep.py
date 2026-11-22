"""The V17 memory's sleep inside SGLang: the sleeping thread and the dreamer it reaches the served
model with.

The core's ``sleep_cycle`` (V17 design, section 6) runs on a daemon thread of the process that holds
the manager (`_Sleeper`), once no user request has arrived or ended for ``after`` seconds and the
store holds events no sleep has replayed.  It reads and speaks through the server's own HTTP API
(`HttpDreamer`): the requests carry rids the manager tells apart, so they neither count as user
activity nor write memories, and the cycle stops at its next step once a user's request arrives
(`_Watched`); the next idle stretch takes up what is left.

Rids (also read by the manager):

- ``V17_DREAM_LISTEN_<seqs>_<n>``: the prompt is read with HF's listening row (memory read-only,
  nothing written, no wake records); ``<seqs>`` are the excluded events' seqs joined by "-" (empty
  for none).  When the prompt has been read its ballot waits in ``manager.dream_ballots``.
- ``V17_DREAM_SAY_<n>``: the memory is off for it (nothing read, nothing written).

This module imports nothing of SGLang (CPU tests); the tokenizer is transformers'.
"""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
import urllib.request
import uuid
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

DREAM_LISTEN_PREFIX = "V17_DREAM_LISTEN_"
DREAM_SAY_PREFIX = "V17_DREAM_SAY_"
DREAM_PREFIXES = (DREAM_LISTEN_PREFIX, DREAM_SAY_PREFIX)
# The prefix cache namespace of the speaking requests: they read without memory and share
# prefixes only with each other (a user's request leaves keys the memory took part in).
SAY_CACHE_SALT = "V17_DREAM_SAY"
# Seconds between two looks at the server's idleness. Arbitrary.
SLEEP_POLL = 5.0
# Seconds one dream request may take; past it the cycle stops on the error. Arbitrary, far above
# what a listen or a 48-token reply should take.
DREAM_TIMEOUT = 300.0
# Seconds a listen waits for its ballot after the server answered: the ballot is left when the
# prompt's forward ends, before the answer is sent, so it is there unless the request read none.
BALLOT_WAIT = 10.0
# Seconds the thread waits when stopped.
STOP_TIMEOUT = 30.0


def listen_rid(exclude) -> str:
    seqs = "-".join(str(int(seq)) for seq in sorted(exclude))
    return f"{DREAM_LISTEN_PREFIX}{seqs}_{uuid.uuid4().hex}"


def listened_events(rid: str) -> Optional[frozenset]:
    """The events (seqs) a listening request's rid excludes; None for any other request.  A rid
    with the prefix is a listening request whatever follows it (it then excludes nothing)."""
    if not rid.startswith(DREAM_LISTEN_PREFIX):
        return None
    seqs = rid[len(DREAM_LISTEN_PREFIX) :].rsplit("_", 1)[0]
    return frozenset(int(seq) for seq in seqs.split("-") if seq.isdigit())


class HttpDreamer:
    """The core's Dreamer over the server's own HTTP API, and ``ready()``: whether it answers.

    listen: ``/generate`` with the prompt's token ids, one greedy token, a listening rid; a text
    prompt (a probe) is wrapped as a user's question first, as HF's dreamer wraps it
    (`as_question`); the ballot is the one the manager kept for that rid (`take_ballot`).
    say: ``/v1/chat/completions`` with the prompt as a user message, thinking off, temperature
    0, a speaking rid.  text: the tokenizer's decode without special tokens.  awake: never (the
    manager watches the user requests).  A listen reads its whole prompt, as HF's does: its rid
    is its prefix cache namespace (``cache_salt``), so no cached prefix of another request, read
    with other memories, stands in for its tokens."""

    def __init__(
        self,
        *,
        url: str,
        tokenizer_path: str,
        take_ballot: Callable[[str, float], Any],
        ballot: type,
        api_key: Optional[str] = None,
        trust_remote_code: bool = False,
        timeout: float = DREAM_TIMEOUT,
    ):
        self.url = url.rstrip("/")
        self._tokenizer_path = tokenizer_path
        self._trust_remote_code = trust_remote_code
        self._tokenizer = None
        self._take_ballot = take_ballot
        self._ballot = ballot
        self._timeout = timeout
        self._headers = {"Content-Type": "application/json"}
        if api_key:
            self._headers["Authorization"] = f"Bearer {api_key}"
        # the server itself: never through a proxy of the environment, and its own certificate
        # need not name the loopback address
        handlers = [urllib.request.ProxyHandler({})]
        if self.url.startswith("https"):
            context = ssl.create_default_context()
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=context))
        self._opener = urllib.request.build_opener(*handlers)

    @property
    def tokenizer(self):
        if self._tokenizer is None:
            from transformers import AutoTokenizer

            self._tokenizer = AutoTokenizer.from_pretrained(
                self._tokenizer_path, trust_remote_code=self._trust_remote_code
            )
        return self._tokenizer

    def _call(
        self, path: str, body: Optional[dict] = None, timeout: Optional[float] = None
    ):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            self.url + path, data=data, headers=self._headers
        )
        with self._opener.open(
            request, timeout=self._timeout if timeout is None else timeout
        ) as response:
            return json.loads(response.read() or b"null")

    def ready(self) -> bool:
        try:
            self._call("/ready", timeout=10.0)
        except (OSError, ValueError):  # not up yet, or not answering
            return False
        return True

    def as_question(self, text: str) -> str:
        """HF's ModelDreamer.as_question: the chat template around a user message, thinking off,
        so that a probe's votes are on the scale of real questions."""
        if not self.tokenizer.chat_template:
            return text
        return self.tokenizer.apply_chat_template(
            [dict(role="user", content=text)],
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )

    def listen(self, prompt, exclude):
        if isinstance(prompt, str):
            prompt = self.tokenizer(self.as_question(prompt), add_special_tokens=False)[
                "input_ids"
            ]
        ids = [int(token) for token in prompt]
        if not ids:
            return self._ballot()
        rid = listen_rid(exclude)
        self._call(
            "/generate",
            dict(
                input_ids=ids,
                rid=rid,
                cache_salt=rid,
                sampling_params=dict(max_new_tokens=1, temperature=0),
            ),
        )
        ballot = self._take_ballot(rid, BALLOT_WAIT)
        if ballot is None:
            raise RuntimeError(f"the listening request {rid} read no memory")
        return ballot

    def say(self, prompt: str, max_tokens: int) -> str:
        reply = self._call(
            "/v1/chat/completions",
            dict(
                messages=[dict(role="user", content=prompt)],
                max_tokens=max_tokens,
                temperature=0,
                chat_template_kwargs=dict(enable_thinking=False),
                # A qwen3-thinking reasoning parser files text before a </think> as reasoning;
                # with thinking off there is none, so content would stay empty.
                separate_reasoning=False,
                rid=f"{DREAM_SAY_PREFIX}{uuid.uuid4().hex}",
                cache_salt=SAY_CACHE_SALT,
            ),
        )
        message = reply["choices"][0]["message"]
        said = message.get("content") or message.get("reasoning_content") or ""
        return said.strip()

    def text(self, tokens) -> str:
        return self.tokenizer.decode(list(tokens), skip_special_tokens=True)

    def awake(self) -> bool:
        return False


class _Watched:
    """A dreamer that is awake as soon as `awake` says a user's request came."""

    def __init__(self, dreamer, awake: Callable[[], bool]):
        self._dreamer, self._awake = dreamer, awake

    def listen(self, prompt, exclude):
        return self._dreamer.listen(prompt, exclude)

    def say(self, prompt: str, max_tokens: int) -> str:
        return self._dreamer.say(prompt, max_tokens)

    def text(self, tokens) -> str:
        return self._dreamer.text(tokens)

    def awake(self) -> bool:
        return self._awake() or self._dreamer.awake()


class _Sleeper:
    """The sleeping thread (a daemon).  Every `poll` seconds: when the manager has seen no user
    request for `after` seconds, the dreamer's server answers and the store holds events no sleep
    has replayed, one cycle (`manager.sleep_now`) on the thread's own store, opened at the first
    one.  A cycle that fails is logged and the next waits `after` seconds more; `stop` ends a
    cycle at its next step."""

    def __init__(self, *, manager, dreamer, after: float, poll: float):
        self._manager, self._dreamer = manager, dreamer
        self.after, self.poll = float(after), float(poll)
        self.store = None
        self.last_report = None
        self.cycles = 0
        self._failed_at: Optional[float] = None
        self._completed_at: Optional[float] = None
        self._stop = threading.Event()
        self.thread = threading.Thread(
            target=self._run, name="v17-memory-sleeper", daemon=True
        )
        self.thread.start()

    def stop(self, timeout: float = STOP_TIMEOUT) -> None:
        self._stop.set()
        if self.thread is not threading.current_thread():
            self.thread.join(timeout)

    def _run(self) -> None:
        while not self._stop.wait(self.poll):
            try:
                self._maybe_sleep()
            except Exception as error:  # the server goes on; the next cycle waits
                self._failed_at = time.monotonic()
                logger.warning(
                    "V17 sleep: a cycle stopped on an error (%s: %s); the next one waits "
                    "%.0f s more",
                    type(error).__name__,
                    error,
                    self.after,
                )

    def _idle(self) -> bool:
        if self._manager.idle_seconds() < self.after:
            return False
        failed = self._failed_at
        return failed is None or time.monotonic() - failed >= self.after

    def _maybe_sleep(self) -> None:
        if not self._idle():
            return
        if self._completed_at is not None and time.monotonic() - self._completed_at < max(self.poll, self.after):
            return
        if self.store is None:
            if not self._dreamer.ready():
                return
            self.store = self._manager.open_sleep_store()
        if (
            not self.store.scan_occurrences(limit=1)["items"]
            or not self._idle()
            or not self._dreamer.ready()
        ):
            return
        dreamer = _Watched(self._dreamer, self._stop.is_set)
        self.last_report = self._manager.sleep_now(dreamer, self.store)
        self.cycles += 1
        self._completed_at = time.monotonic()
