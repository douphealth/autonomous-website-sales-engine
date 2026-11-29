"""RFC 9309 robots.txt matching (the stdlib parser uses first match and no wildcards).

* Groups: consecutive ``user-agent`` lines followed by rules. The crawler uses every
  group whose product token equals its own (case-insensitive); otherwise the ``*``
  groups. Multiple matching groups are merged.
* Rules: ``allow`` / ``disallow`` paths with ``*`` (any sequence) and a trailing ``$``
  (end of path). The longest matching rule wins; on a tie, ``allow`` wins. An empty
  ``disallow`` matches nothing. ``/robots.txt`` is always allowed.
* ``crawl-delay`` (non-standard) is read from the selected group.
"""
from __future__ import annotations

import re
from urllib.parse import quote, unquote, urlsplit

_SAFE = "/:@!$&'()*+,;=-._~%?"


def _normalize(path: str) -> str:
    """Percent-encode consistently so rule and URL paths compare octet by octet."""
    return quote(unquote(path), safe=_SAFE)


class RobotsPolicy:
    def __init__(self, text: str, agent: str):
        self.agent = agent.lower()
        groups: list[tuple[list[str], list[tuple[str, str]], float | None]] = []
        agents: list[str] = []
        rules: list[tuple[str, str]] = []
        delay: float | None = None
        last_was_agent = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if not last_was_agent and (agents or rules):
                    groups.append((agents, rules, delay))
                    agents, rules, delay = [], [], None
                agents.append(value.lower())
                last_was_agent = True
                continue
            last_was_agent = False
            if not agents:
                continue  # rules before any user-agent line are ignored
            if key in ("allow", "disallow"):
                rules.append((key, value))
            elif key == "crawl-delay":
                try:
                    delay = float(value)
                except ValueError:
                    pass
        if agents or rules:
            groups.append((agents, rules, delay))
        own = [g for g in groups if self.agent in g[0]]
        chosen = own or [g for g in groups if "*" in g[0]]
        self.rules = [(kind, _normalize(path)) for g in chosen for kind, path in g[1] if path or kind == "allow"]
        delays = [g[2] for g in chosen if g[2] is not None]
        self.delay = max(delays) if delays else None

    @staticmethod
    def _match(rule: str, path: str) -> bool:
        anchored = rule.endswith("$")
        pattern = "".join(".*" if ch == "*" else re.escape(ch) for ch in (rule[:-1] if anchored else rule))
        return re.match(pattern + ("$" if anchored else ""), path) is not None

    def can_fetch(self, url: str) -> bool:
        parts = urlsplit(url)
        path = _normalize((parts.path or "/") + ("?" + parts.query if parts.query else ""))
        if path == "/robots.txt":
            return True
        best_len, allowed = -1, True
        for kind, rule in self.rules:
            if not rule or not self._match(rule, path):
                continue
            length = len(rule)
            if length > best_len or (length == best_len and kind == "allow"):
                best_len, allowed = length, kind == "allow"
        return allowed

    def crawl_delay(self) -> float | None:
        return self.delay
