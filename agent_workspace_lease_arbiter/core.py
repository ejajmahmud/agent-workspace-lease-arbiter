"""Core advisory glob/path and symbol-range lease arbiter with TTL and deadlock prevention."""
import fnmatch
import posixpath
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


class LeaseMode(str, Enum):
    READ = "READ"
    WRITE = "WRITE"


def _normalize_pattern(raw: str) -> str:
    cleaned = raw.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    norm = posixpath.normpath(cleaned) if cleaned else "."
    if norm == ".." or norm.startswith("../"):
        raise ValueError(f"Path traversal outside workspace forbidden: {raw!r}")
    return norm


def _has_glob(pat: str) -> bool:
    return any(ch in pat for ch in ("*", "?", "["))


def _glob_to_regex(pattern: str) -> re.Pattern:
    """Convert POSIX glob with '**/' (zero or more dirs) and '*' (single segment) to regex."""
    i = 0
    n = len(pattern)
    parts: List[str] = ["^"]
    while i < n:
        if pattern[i:i + 3] == "**/":
            parts.append("(?:.+/)?")
            i += 3
        elif pattern[i:i + 2] == "**":
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                parts.append(re.escape("["))
                i += 1
            else:
                parts.append(pattern[i:end + 1])
                i = end + 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _match_glob_or_prefix(concrete_or_pat: str, pattern: str) -> bool:
    if _glob_to_regex(pattern).match(concrete_or_pat) is not None:
        return True
    if pattern.endswith("/**"):
        prefix = pattern[:-3]
        if concrete_or_pat == prefix or concrete_or_pat.startswith(prefix + "/"):
            return True
    if not _has_glob(pattern) and concrete_or_pat.startswith(pattern + "/"):
        return True
    return False


def _paths_overlap(a: str, b: str) -> bool:
    if a == b:
        return True
    if a == "**" or b == "**":
        return True
    ga, gb = _has_glob(a), _has_glob(b)
    if not ga and not gb:
        return a.startswith(b + "/") or b.startswith(a + "/")
    if not ga and gb:
        return _match_glob_or_prefix(a, b)
    if ga and not gb:
        return _match_glob_or_prefix(b, a)
    # Both contain globs: compare static directory prefixes
    pa = a.split("*", 1)[0].split("?", 1)[0].split("[", 1)[0].rstrip("/")
    pb = b.split("*", 1)[0].split("?", 1)[0].split("[", 1)[0].rstrip("/")
    if not pa or not pb:
        return True
    return pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/")


@dataclass(frozen=True)
class ResourceTarget:
    path: str
    start_line: Optional[int] = None
    end_line: Optional[int] = None
    symbol: Optional[str] = None

    def __post_init__(self) -> None:
        norm = _normalize_pattern(self.path)
        object.__setattr__(self, "path", norm)
        if (self.start_line is None) != (self.end_line is None):
            raise ValueError("start_line and end_line must both be set or both be None")
        if self.start_line is not None and self.end_line is not None:
            if self.start_line <= 0 or self.end_line < self.start_line:
                raise ValueError(f"Invalid line range {self.start_line}..{self.end_line}")

    def canonical_key(self) -> Tuple[str, int, int, str]:
        return (
            self.path,
            self.start_line or 0,
            self.end_line or 0,
            self.symbol or "",
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "startLine": self.start_line,
            "endLine": self.end_line,
            "symbol": self.symbol,
        }


def _symbol_ranges_overlap(a: ResourceTarget, b: ResourceTarget) -> bool:
    # Whole-file lease (no line range and no symbol) overlaps everything on matching path
    a_whole = a.start_line is None and a.symbol is None
    b_whole = b.start_line is None and b.symbol is None
    if a_whole or b_whole:
        return True

    if a.start_line is not None and b.start_line is not None:
        assert a.end_line is not None and b.end_line is not None
        return a.start_line <= b.end_line and b.start_line <= a.end_line

    if a.symbol is not None and b.symbol is not None:
        return a.symbol == b.symbol

    # One specifies line range and the other only symbol name -> conservatively overlap
    return True


def targets_overlap(a: ResourceTarget, b: ResourceTarget) -> bool:
    """Return True if two workspace ResourceTargets intersect in path/glob and symbol range."""
    if not _paths_overlap(a.path, b.path):
        return False
    return _symbol_ranges_overlap(a, b)


@dataclass(frozen=True)
class LeaseRequest:
    target: ResourceTarget
    mode: LeaseMode = LeaseMode.WRITE


@dataclass
class LeaseRecord:
    lease_id: str
    agent_id: str
    target: ResourceTarget
    mode: LeaseMode
    acquired_at_s: float
    expires_at_s: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "leaseId": self.lease_id,
            "agentId": self.agent_id,
            "target": self.target.to_dict(),
            "mode": self.mode.value,
            "acquiredAtS": self.acquired_at_s,
            "expiresAtS": self.expires_at_s,
        }


@dataclass(frozen=True)
class LeaseConflict:
    requested_target: ResourceTarget
    requested_mode: LeaseMode
    blocking_lease_id: str
    blocking_agent_id: str
    blocking_target: ResourceTarget
    blocking_mode: LeaseMode

    def to_dict(self) -> Dict[str, Any]:
        return {
            "requestedTarget": self.requested_target.to_dict(),
            "requestedMode": self.requested_mode.value,
            "blockingLeaseId": self.blocking_lease_id,
            "blockingAgentId": self.blocking_agent_id,
            "blockingTarget": self.blocking_target.to_dict(),
            "blockingMode": self.blocking_mode.value,
        }


@dataclass
class LeaseDecision:
    granted: bool
    agent_id: str
    leases: List[LeaseRecord] = field(default_factory=list)
    conflicts: List[LeaseConflict] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "granted": self.granted,
            "agentId": self.agent_id,
            "leases": [l.to_dict() for l in self.leases],
            "conflicts": [c.to_dict() for c in self.conflicts],
        }


class LeaseArbiter:
    """Deadlock-free advisory workspace lease arbiter with logical clock & TTL reaping."""

    def __init__(self, initial_time_s: float = 0.0, default_ttl_s: float = 60.0) -> None:
        self._now_s = float(initial_time_s)
        self.default_ttl_s = float(default_ttl_s)
        self._leases: Dict[str, LeaseRecord] = {}
        self._seq = 0

    @property
    def now_s(self) -> float:
        return self._now_s

    def advance_clock(self, delta_s: float) -> int:
        if delta_s < 0:
            raise ValueError("Logical clock cannot move backwards")
        self._now_s += delta_s
        return self.reap_expired()

    def set_clock(self, now_s: float) -> int:
        self._now_s = float(now_s)
        return self.reap_expired()

    def reap_expired(self) -> int:
        expired_ids = [lid for lid, rec in self._leases.items() if rec.expires_at_s <= self._now_s]
        for lid in expired_ids:
            del self._leases[lid]
        return len(expired_ids)

    def active_leases(self) -> List[LeaseRecord]:
        self.reap_expired()
        return sorted(self._leases.values(), key=lambda r: r.lease_id)

    def _conflicts_with(
        self, agent_id: str, req: LeaseRequest, existing: LeaseRecord
    ) -> bool:
        if existing.agent_id == agent_id:
            # Same agent can hold/re-enter compatible leases without blocking itself
            return False
        if req.mode == LeaseMode.READ and existing.mode == LeaseMode.READ:
            return False
        return targets_overlap(req.target, existing.target)

    def acquire(
        self,
        agent_id: str,
        target: ResourceTarget,
        mode: LeaseMode = LeaseMode.WRITE,
        ttl_s: Optional[float] = None,
    ) -> LeaseDecision:
        return self.acquire_batch(agent_id, [LeaseRequest(target=target, mode=mode)], ttl_s=ttl_s)

    def acquire_batch(
        self,
        agent_id: str,
        requests: Sequence[LeaseRequest],
        ttl_s: Optional[float] = None,
    ) -> LeaseDecision:
        """Atomically acquire multiple leases in canonical order (all-or-nothing, deadlock-free)."""
        self.reap_expired()
        effective_ttl = self.default_ttl_s if ttl_s is None else float(ttl_s)
        if effective_ttl <= 0:
            raise ValueError("ttl_s must be positive")

        # Sort canonically so lock-order inversion across concurrent agents cannot happen
        ordered = sorted(requests, key=lambda r: (r.target.canonical_key(), r.mode.value))
        conflicts: List[LeaseConflict] = []

        for req in ordered:
            for existing in self._leases.values():
                if self._conflicts_with(agent_id, req, existing):
                    conflicts.append(LeaseConflict(
                        requested_target=req.target,
                        requested_mode=req.mode,
                        blocking_lease_id=existing.lease_id,
                        blocking_agent_id=existing.agent_id,
                        blocking_target=existing.target,
                        blocking_mode=existing.mode,
                    ))

        if conflicts:
            return LeaseDecision(granted=False, agent_id=agent_id, leases=[], conflicts=conflicts)

        granted: List[LeaseRecord] = []
        for req in ordered:
            self._seq += 1
            lid = f"lease-{self._seq:05d}"
            rec = LeaseRecord(
                lease_id=lid,
                agent_id=agent_id,
                target=req.target,
                mode=req.mode,
                acquired_at_s=self._now_s,
                expires_at_s=self._now_s + effective_ttl,
            )
            self._leases[lid] = rec
            granted.append(rec)

        return LeaseDecision(granted=True, agent_id=agent_id, leases=granted, conflicts=[])

    def renew(self, lease_id: str, agent_id: str, ttl_s: Optional[float] = None) -> LeaseRecord:
        self.reap_expired()
        if lease_id not in self._leases:
            raise KeyError(f"Lease {lease_id!r} not found or expired")
        rec = self._leases[lease_id]
        if rec.agent_id != agent_id:
            raise PermissionError(f"Agent {agent_id!r} does not own lease {lease_id!r}")
        effective_ttl = self.default_ttl_s if ttl_s is None else float(ttl_s)
        rec.expires_at_s = self._now_s + effective_ttl
        return rec

    def release(self, lease_id: str, agent_id: Optional[str] = None) -> bool:
        rec = self._leases.get(lease_id)
        if rec is None:
            return False
        if agent_id is not None and rec.agent_id != agent_id:
            raise PermissionError(f"Agent {agent_id!r} cannot release lease owned by {rec.agent_id!r}")
        del self._leases[lease_id]
        return True

    def release_agent(self, agent_id: str) -> int:
        to_del = [lid for lid, rec in self._leases.items() if rec.agent_id == agent_id]
        for lid in to_del:
            del self._leases[lid]
        return len(to_del)

    def detect_wait_for_cycles(
        self, pending_by_agent: Dict[str, Sequence[LeaseRequest]]
    ) -> List[List[str]]:
        """Detect cycles in agent wait-for graph given pending requests against active leases."""
        self.reap_expired()
        edges: Dict[str, Set[str]] = {}
        for waiter, reqs in pending_by_agent.items():
            blockers: Set[str] = set()
            for req in reqs:
                for existing in self._leases.values():
                    if self._conflicts_with(waiter, req, existing):
                        blockers.add(existing.agent_id)
            if blockers:
                edges[waiter] = blockers

        cycles: List[List[str]] = []
        state: Dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
        stack: List[str] = []

        def dfs(node: str) -> None:
            state[node] = 1
            stack.append(node)
            for nxt in sorted(edges.get(node, ())):
                if state.get(nxt, 0) == 1:
                    idx = stack.index(nxt)
                    cycles.append(stack[idx:] + [nxt])
                elif state.get(nxt, 0) == 0 and nxt in edges:
                    dfs(nxt)
            stack.pop()
            state[node] = 2

        for agent in sorted(edges):
            if state.get(agent, 0) == 0:
                dfs(agent)
        return cycles
