"""Say what is growing, not just that memory is high.

Production (Nov 5): after each restart the bot's own RSS climbs about
25 MB an hour until the 512 MB container is OOM-killed (~3 h). The
existing guard only reports "high host RSS". Every 30 minutes this takes
a census of garbage-collected objects by type and, when RSS grew, logs the
types whose counts grew most. Counts and type names only: no values.

Two limits of that census, found while tracing the Nov 5 kill (round-5
P1-15): it can only see garbage-collected objects, and the bot's largest
known in-memory structures are not that shape. A numpy array is not
GC-tracked at all, and neither is a dict or list holding only plain
scalars (str/int/float/bytes) -- which is exactly what the checkpoint
fingerprint memo (str -> (int, str)), the checkpoint "recent" maps
(str -> str) and the window memos hold. So "top_growth=[none]" while RSS
climbs does not exonerate anything; it is the expected output for growth
in those structures. The holder walk below (added in #383) is the part
that can see them, because it walks from live owners instead of from the
GC list -- which is why a receipt that sees a big step now runs the
holders walk on that very receipt instead of waiting for the next
high-RSS slot.

Root cause of the recurring >=50 MB steps, found 2026-12-21: they were
the holders walk itself. The walk dedupes the whole ~2.5M-object graph
by id() in one plain ``set`` -- a 128 MB set table plus ~2.5M fresh
PyLong objects (~70 MB) allocated on every walk, classified by the byte
census as "set+62/+128" steps, with the dead set left behind for
samples at a time so the after-trim floor ratcheted. Two earlier
investigations read the set as a mirror of the quote-shadow table (a
cardinality coincidence: ~2.39M rows vs ~2.4M process objects); the
element range is ASLR-shaped heap addresses that change per boot over
a flat table, i.e. id() values, and the owner walks skip this module's
own frames by design, so the walk could never name itself. The walk's
visited store is now _IdSet: one flat, reused array table -- see there.
"""
from __future__ import annotations

import gc
import logging
import sys
import threading
import time
from array import array
from collections import Counter
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime

from parlay_bot.discord_app.memory_census_log import MemoryCensusLog
from parlay_bot.perpetuals import host_memory

_LOG = logging.getLogger(__name__)
MIB = 1024 * 1024
GREW_MB = 8
HOLDERS_ABOVE_MB = 350
HOLDERS_EVERY_S = 2 * 3600
# A receipt that sees a real step (>= GREW_MB in 30 minutes, the same
# threshold that warns) runs the holders walk on that receipt: the Nov 5
# kill's biggest step (+89 MB in 30 minutes, no GC count growth) fell
# between the 2-hour high-RSS slots, so no holder line ever named it.
HOLDERS_GROWTH_EVERY_S = 30 * 60
# One receipt per hour is stored (logged at WARNING, the level
# RecentProblems captures) regardless of growth: stored receipts used
# to exist only for >= GREW_MB steps, so slow steady growth -- the
# exact Nov 5 OOM failure mode -- left no trace in rival_problem_log
# for hours at a time (diagnosis 2026-11-28).
STORED_EVERY_S = 3600
# The holders walk gets a wall-clock bound on top of its node budget:
# the budget caps DISTINCT objects visited, but a live graph can keep a
# walk busy far past any useful answer (fan-out over already-seen
# objects costs pops, not budget), and on 2026-12-01 a receipt sample
# that entered the walk never returned -- the stored receipt stream
# stopped for ~9 hours with no error anywhere, because the sample's
# only logging happens after the walk. Exceeding the deadline ends the
# walk as partial, which the receipt already knows how to say.
HOLDERS_WALK_TIMEOUT_S = 120
TOP = 8
# The container census counts ENTRIES, not bytes, and looks where the
# holders walk cannot: module globals, class attributes, and containers
# held by library objects (the Discord client state is the standing
# example -- its types are not parlay_bot types, so the walk skips
# them). The 2026-12-08 -> 2026-12-10 step window is why: repeated
# >=50 MB steps whose byte census showed only dict/set TABLE growth
# (+1.5..+3.8 MB per interval, i.e. a few large containers gaining
# entries whose keys/values are atomics the GC census never sees),
# while every holder the walk could name stayed flat for days. A
# per-owner entry count, stored on the same cadence as the holders
# line, turns "some dict somewhere grows" into a named owner with a
# per-interval entry delta.
CONTAINER_MIN_LEN = 1000
CONTAINER_TOP = 10
CONTAINER_LOG_TOP = 6


def _malloc_trim() -> bool:
    """Return freed C-heap pages to the OS (glibc only; a no-op elsewhere).

    Many worker threads each get their own glibc malloc arena; memory Python
    frees stays mapped in them, so RSS can grow while live objects do not.
    The receipt reports RSS before and after, which tells the two apart.
    """
    try:
        import ctypes

        return bool(ctypes.CDLL("libc.so.6").malloc_trim(0))
    except (OSError, AttributeError):
        return False


# glibc mallopt parameter for the maximum number of malloc arenas.
M_ARENA_MAX = -8
ARENA_CAP = 2


def limit_allocator_arenas(max_arenas: int = ARENA_CAP) -> bool:
    """Cap glibc malloc arenas (glibc only; a no-op elsewhere).

    Measured live 2026-11-26 on the production bot: 642 MB of RSS sat in
    anonymous mappings against 150 MB in the main heap -- 59 anonymous
    regions of 4 MB or more across 23 threads -- while every GC-visible
    holder (path/window memos, checkpoint cache) was flat for hours and
    the post-trim floor still climbed ~20 MB/h to the container kill.
    Freed blocks were stranding in per-thread arenas, which malloc_trim
    cannot drain (it trims only the main arena). Capping arena creation
    forces freed blocks back into a couple of arenas that reuse and the
    trim can actually return to the OS. Most effective before worker
    threads spawn (main.py calls it first); harmless to repeat.
    """
    try:
        import ctypes

        return bool(ctypes.CDLL("libc.so.6").mallopt(M_ARENA_MAX, max_arenas))
    except (OSError, AttributeError):
        return False


def release_job_memory() -> tuple[int, bool]:
    """Return a finished job's freed memory to the OS, at job end.

    gc.collect() drops reference cycles among tracked objects, then
    malloc_trim hands the freed C-heap pages back. The 2026-12-01 census
    verdict named records_backup and archive on exactly this pattern:
    their bracketed steps (+363 MB for one records_backup run, fifteen
    steps of +22..+55 MB for archive) carried NO tracked-object growth
    -- the memory was transient, already freed at Python level, and
    simply stayed mapped in the allocator. The periodic receipt trims
    on its own 30-minute cadence, which left the worst step's level
    held for minutes after the job ended; the 2026-12-01T03:21Z kill
    landed ~3 minutes after records_backup's +363 MB step closed at
    1,228 MB, the level the process died at. Releasing inside the job
    bracket, before the after snapshot, closes that window and makes
    the census row itself measure the post-release RSS.

    Fail-safe like the rest of this module: returns (0, False) on any
    failure and never raises into the job it serves.
    """
    try:
        collected = gc.collect()
    except Exception:  # noqa: BLE001 - instrumentation must not break jobs
        _LOG.warning("RivaL memory release gc failed", exc_info=True)
        collected = 0
    return collected, _malloc_trim()


class _IdSet:
    """The holders walk's visited-id store: exact membership, flat bytes.

    The walk dedupes ~2.5M live objects by id(). As a plain ``set`` that
    store was itself the bot's biggest recurring allocation: a 128 MB
    set table plus ~2.5M fresh PyLong objects (~70 MB) built on EVERY
    walk, then left behind as a frozen leftover the scans kept
    classifying as an unexplained "set+128" step (root-caused
    2026-12-21 -- see the module docstring). This table stores the same
    ids in one flat ``array('Q')`` open-addressing table: 8 bytes per
    slot, no per-id objects, capacity sized to the graph and REUSED
    across walks, so a walk's allocation is ~zero in steady state and
    no second copy ever exists. Membership is exact over the same id
    values, so _deep_size visits exactly the objects it visited with a
    set and holder sizes are unchanged.

    Ids are unique only among live objects, so the table is cleared
    before and after every walk (see _acquire_walk_seen): a stale id
    could otherwise alias a new object at a recycled address and skip
    it. 0 is the empty sentinel; no object lives at address 0.
    """

    __slots__ = ("_count", "_shift", "_slots", "_table", "_used", "_used_len")

    _PHI = 0x9E3779B97F4A7C15
    _MASK64 = (1 << 64) - 1
    _LOAD = 0.7

    def __init__(self, slots: int = 1 << 16) -> None:
        if slots < 16 or slots & (slots - 1):
            raise ValueError("slots must be a power of two >= 16")
        self._slots = slots
        self._shift = 64 - (slots.bit_length() - 1)
        self._table = array("Q", bytes(8 * slots))
        self._used = array("I")
        self._used_len = 0
        self._count = 0

    def __len__(self) -> int:
        return self._count

    @property
    def capacity(self) -> int:
        return self._slots

    def _probe(self, oid: int) -> tuple[int, bool]:
        table = self._table
        mask = self._slots - 1
        i = ((oid >> 4) * self._PHI & self._MASK64) >> self._shift
        while True:
            current = table[i]
            if current == oid:
                return i, True
            if current == 0:
                return i, False
            i = (i + 1) & mask

    def __contains__(self, oid: int) -> bool:
        return self._probe(oid)[1]

    def add(self, oid: int) -> None:
        i, found = self._probe(oid)
        if found:
            return
        if (self._count + 1) > self._slots * self._LOAD:
            self._grow()
            i, _found = self._probe(oid)
        self._table[i] = oid
        if self._used_len == len(self._used):
            self._used.append(i)
        else:
            self._used[self._used_len] = i
        self._used_len += 1
        self._count += 1

    def _grow(self) -> None:
        old = self._table
        self._slots *= 2
        self._shift = 64 - (self._slots.bit_length() - 1)
        self._table = array("Q", bytes(8 * self._slots))
        self._used = array("I")
        self._used_len = 0
        self._count = 0
        for oid in old:
            if oid:
                i, _found = self._probe(oid)
                self._table[i] = oid
                self._used.append(i)
                self._used_len += 1
                self._count += 1

    def clear(self) -> None:
        # Zero exactly the slots this table filled; both buffers keep
        # their capacity, so the next walk reuses them as-is.
        table = self._table
        used = self._used
        for j in range(self._used_len):
            table[used[j]] = 0
        self._used_len = 0
        self._count = 0


_WALK_SEEN: _IdSet | None = None
_WALK_SEEN_LOCK = threading.Lock()


def _acquire_walk_seen() -> tuple[_IdSet, bool]:
    """The one shared walk table, or a private one if a walk is running.

    Walks are serialized by the receipt loop, but an abandoned sample's
    thread cannot be killed, so a restarted loop's walk can overlap it:
    the second walk gets a private table rather than corrupting the
    shared one. The shared table is cleared on acquire AND on release
    -- ids are only unique among live objects (see _IdSet).
    """
    global _WALK_SEEN
    if _WALK_SEEN_LOCK.acquire(blocking=False):
        if _WALK_SEEN is None:
            _WALK_SEEN = _IdSet()
        _WALK_SEEN.clear()
        return _WALK_SEEN, True
    return _IdSet(), False


def _release_walk_seen(seen: _IdSet, *, shared: bool) -> None:
    try:
        seen.clear()
    finally:
        if shared:
            _WALK_SEEN_LOCK.release()


def _deep_size(root, seen: _IdSet, budget: list, deadline: float | None = None) -> int:
    """Bytes reachable from ``root`` not already counted (bounded walk).

    ``deadline`` is a monotonic timestamp: past it the walk stops and
    reports the budget as exhausted, so the caller reads the result as
    partial. Checked on a pop cadence, not per pop -- already-seen
    objects cost pops without spending budget, so the budget alone
    cannot bound the walk's wall-clock time on a live graph.
    """
    total = 0
    stack = [root]
    pops = 0
    while stack and budget[0] > 0:
        obj = stack.pop()
        pops += 1
        if pops % 4096 == 0:
            # Relinquish the GIL on the deadline-check cadence: the
            # walk runs in a worker thread, and an unbroken
            # multi-million-pop run starves the event loop thread
            # sharing the interpreter (2026-12-21 loop-stall
            # investigation). The totals computed are unaffected.
            time.sleep(0)
            if deadline is not None and time.monotonic() > deadline:
                budget[0] = 0
                break
        oid = id(obj)
        if oid in seen:
            continue
        seen.add(oid)
        budget[0] -= 1
        # A test double's __sizeof__ is itself a mock: calling it records a
        # call (new objects) on every visit, so the walk never ends. Skip.
        if getattr(type(obj), "__module__", None) == "unittest.mock":
            continue
        try:
            total += sys.getsizeof(obj)
        except TypeError:
            continue
        if isinstance(obj, dict):
            stack.extend(obj.keys())
            stack.extend(obj.values())
        elif isinstance(obj, (list, tuple, set, frozenset)):
            stack.extend(obj)
        elif hasattr(obj, "__dict__") and not isinstance(obj, type):
            stack.append(vars(obj))
        elif hasattr(obj, "__slots__"):
            for slot in getattr(type(obj), "__slots__", ()):
                if hasattr(obj, slot):
                    stack.append(getattr(obj, slot))
    return total


def memory_holders(top: int = 10, node_budget: int = 4_000_000,
                   timeout_s: float | None = None,
                   ) -> tuple[list[tuple[str, int]], bool]:
    """Largest attributes of RivaL objects: "Class.attr" -> bytes reachable.

    Each byte is counted once, for the first holder walked (largest objects
    are not known in advance, so attribution between shared holders is
    approximate). Names and sizes only, never values.

    Returns ``(holders, partial)``: ``partial`` is True when the node
    budget ran out OR the walk's wall-clock deadline passed, so the list
    may be missing holders and the sizes are lower bounds -- a partial
    list must never be read as "nothing big".
    Text and bytes attributes are counted by their own size (they have no
    referents to walk); skipping them hid multi-megabyte payloads and
    JSON text held on a holder.
    """
    if timeout_s is None:
        timeout_s = HOLDERS_WALK_TIMEOUT_S
    deadline = time.monotonic() + timeout_s
    seen, shared_seen = _acquire_walk_seen()
    budget = [node_budget]
    sizes: dict[str, int] = {}

    def _ours(o) -> bool:
        module = getattr(type(o), "__module__", "")
        # Some C types expose __module__ as a descriptor, not a string.
        return (isinstance(module, str) and module.startswith("parlay_bot")
                and not isinstance(o, type) and isinstance(getattr(o, "__dict__", None), dict))

    try:
        owners = [o for o in gc.get_objects() if _ours(o)]
        for owner in owners:
            seen.add(id(owner))
            seen.add(id(vars(owner)))
        for owner in owners:
            if time.monotonic() > deadline:
                budget[0] = 0
                break
            for name, value in list(vars(owner).items()):
                if isinstance(value, (int, float, bool, type(None))):
                    continue
                if isinstance(value, (str, bytes)):
                    size = sys.getsizeof(value)
                else:
                    size = _deep_size(value, seen, budget, deadline)
                if size >= 512 * 1024:
                    key = f"{type(owner).__name__}.{name}"
                    sizes[key] = sizes.get(key, 0) + size
        holders = sorted(sizes.items(), key=lambda kv: kv[1], reverse=True)[:top]
        return holders, budget[0] <= 0
    finally:
        _release_walk_seen(seen, shared=shared_seen)


def container_census(top: int = CONTAINER_TOP) -> list[tuple[str, int]]:
    """Largest live containers by ENTRY COUNT, named by owner.

    Returns ``[(owner_name, len), ...]``, largest first. Owners are
    module globals (``mod:<module>.<name>``), class attributes
    (``cls:<Class>.<name>``), and instance attributes
    (``<Class>.<name>``, the largest single instance's count per
    name). Only dict/set/frozenset/list values with at least
    CONTAINER_MIN_LEN entries are named: below that, a container
    cannot carry a >=50 MB step. len() only -- no deep walk -- so
    this is cheap next to the holders walk it complements. Fail-safe
    by section: a section that raises is skipped, never propagated,
    because instrumentation must not break the receipt.
    """
    best: dict[str, int] = {}

    def offer(name: str, value: object) -> None:
        if not isinstance(value, (dict, set, frozenset, list)):
            return
        try:
            n = len(value)
        except Exception:  # noqa: BLE001 - a hostile len() must not break this
            return
        if n >= CONTAINER_MIN_LEN and n > best.get(name, 0):
            best[name] = n

    try:
        for mod_name, module in list(sys.modules.items()):
            if module is None:
                continue
            namespace = None
            with suppress(Exception):  # some modules refuse vars()
                namespace = vars(module)
            if not isinstance(namespace, dict):
                continue
            short = mod_name.rsplit(".", 1)[-1] if mod_name else "?"
            for name, value in list(namespace.items()):
                offer(f"mod:{short}.{name}", value)
    except Exception:  # noqa: BLE001 - instrumentation must not break jobs
        _LOG.warning("RivaL memory container census (modules) failed",
                     exc_info=True)
    try:
        for obj in gc.get_objects():
            obj_type = type(obj)
            # A test double's attribute access is itself a mock (see
            # _deep_size): skip doubles rather than record calls on them.
            if getattr(obj_type, "__module__", None) == "unittest.mock":
                continue
            if isinstance(obj, type):
                namespace = None
                with suppress(Exception):  # some types refuse vars()
                    namespace = vars(obj)
                if not isinstance(namespace, Mapping):  # vars(cls) is a mappingproxy
                    continue
                # The owner is the class itself, not its metaclass:
                # type(cls).__name__ is just "type" for every class.
                cls_name = getattr(obj, "__name__", "?")
                for name, value in list(namespace.items()):
                    offer(f"cls:{cls_name}.{name}", value)
                continue
            # Some live objects raise on ANY getattr (pydantic's mock
            # validator is the measured example): the fetch is guarded
            # per object so one hostile object cannot blind the pass.
            namespace = None
            with suppress(Exception):
                namespace = getattr(obj, "__dict__", None)
            if isinstance(namespace, dict):
                for name, value in list(namespace.items()):
                    offer(f"{obj_type.__name__}.{name}", value)
    except Exception:  # noqa: BLE001 - instrumentation must not break jobs
        _LOG.warning("RivaL memory container census (objects) failed",
                     exc_info=True)
    return sorted(best.items(), key=lambda kv: kv[1], reverse=True)[:top]


def _frame_locals_index(deadline: float) -> dict[int, str]:
    """id(value) -> "frame:mod.func.key" for every live frame local.

    One pass over GC frames and every thread's stack (f_back chains),
    built once per _object_owner call and shared by its recursion:
    re-walking the stacks per hop multiplied the cost by the fan-out
    (measured in tests: minutes). This module's own frames are
    skipped, as everywhere in this scan. Best-effort: past the
    deadline the index is partial and the caller proceeds with what
    it has.
    """
    import types as _types

    index: dict[int, str] = {}
    frames: list = []
    with suppress(Exception):
        for obj in gc.get_objects():
            if isinstance(obj, _types.FrameType):
                frames.append(obj)
    with suppress(Exception):
        for frame in list(sys._current_frames().values()):
            left = 64
            while frame is not None and left > 0:
                frames.append(frame)
                frame = frame.f_back
                left -= 1
    for frame in frames:
        if time.monotonic() > deadline:
            break
        if frame.f_globals.get("__name__") == __name__:
            continue
        namespace = None
        with suppress(Exception):
            namespace = frame.f_locals
        if isinstance(namespace, dict):
            mod = frame.f_globals.get("__name__", "?").rsplit(".", 1)[-1]
            label = f"frame:{mod}.{frame.f_code.co_name}"
            for key, value in list(namespace.items()):
                index.setdefault(id(value), f"{label}.{key}")
    return index


def _object_attr_owner(ref, target) -> str | None:
    """Name ``Type.attr`` when a plain object holds ``target`` in an
    attribute -- through its ``__dict__`` or any ``__slots__`` entry
    across its MRO.

    The one referrer class the dict/container walks cannot see: a
    ``__slots__`` holder has no ``__dict__`` to enter the owner map,
    and it is not a container to recurse into. The 2026-12-17/18 live
    chain (set <- cell <- list <- object) dead-ended exactly there,
    one hop short of the holder's name (Workstream B, section 4; this
    is the v9 follow-up it specified). Names and attribute names
    only, never values. Fail-safe per object: some live objects raise
    on any getattr, and an unset slot raises AttributeError.
    """
    import types as _types

    if isinstance(ref, (dict, list, tuple, set, frozenset, type,
                        _types.ModuleType, _types.FrameType,
                        _types.CellType)):
        return None
    obj_type = type(ref)
    namespace = None
    with suppress(Exception):
        namespace = getattr(ref, "__dict__", None)
    if isinstance(namespace, dict):
        for key, value in list(namespace.items()):
            if value is target:
                return f"{obj_type.__name__}.{key}"
    seen: set[str] = set()
    for klass in obj_type.__mro__:
        slots = vars(klass).get("__slots__")
        if slots is None:
            continue
        names = (slots,) if isinstance(slots, str) else slots
        for name in names:
            if name in seen or name in ("__dict__", "__weakref__"):
                continue
            seen.add(name)
            value = None
            with suppress(Exception):
                value = getattr(ref, name)
            if value is target:
                return f"{obj_type.__name__}.{name}"
    return None


def _object_owner(target, dict_owners: dict[int, str],
                  depth: int = 0, shared: dict | None = None) -> str | None:
    """Name what holds ``target`` when the direct checks cannot.

    An owning dict (module namespace or instance __dict__, via
    ``dict_owners``) names it ``owner.key``; a frame whose locals
    hold it (the shared _frame_locals_index) names it
    ``frame:mod.func.key``. Container referrers recurse
    (depth-capped): the 2026-12-17 chain was set <- cell <- list <-
    list, anonymous at every single level. Names and keys only,
    never values. None when nothing names it.

    Bounded like the holders walk: ``shared`` carries one 10 s
    deadline and one frame index for the WHOLE largest_sets scan,
    so however many candidates reach this walk, its total cost is
    capped -- an unbounded referrer walk is the 2026-12-01 failure
    mode, and this one runs inside the receipt it serves. Fail-safe
    throughout.
    """
    if shared is None:
        shared = {"deadline": time.monotonic() + 10, "frame_index": None}
    deadline = shared["deadline"]
    if time.monotonic() > deadline:
        return None
    if shared["frame_index"] is None:
        shared["frame_index"] = _frame_locals_index(deadline)
    label = shared["frame_index"].get(id(target))
    if label is not None:
        return label
    try:
        referrers = gc.get_referrers(target)
    except Exception:  # noqa: BLE001 - instrumentation must not break jobs
        return None
    for ref in referrers[:256]:
        if isinstance(ref, dict):
            owner = dict_owners.get(id(ref))
            if owner is not None:
                for key, value in list(ref.items()):
                    if value is target:
                        return f"{owner}.{key}"
                if target in ref:
                    return f"{owner}<key>"
                return f"{owner}[]"
    # A plain-object holder (v9): a __slots__ object never enters
    # dict_owners and is not a container, so without this pass the
    # walk dead-ends one hop short of its name.
    for ref in referrers[:256]:
        owner = _object_attr_owner(ref, target)
        if owner is not None:
            return owner
        if time.monotonic() > deadline:
            return None
    if depth < 2:
        for ref in referrers[:256]:
            if isinstance(ref, (list, tuple, set, frozenset)):
                owner = _object_owner(ref, dict_owners, depth + 1, shared)
                if owner is not None:
                    return f"{owner}[{type(ref).__name__}]"
                if time.monotonic() > deadline:
                    return None
    return None


def _set_owner(target, dict_owners: dict[int, str],
               frame_owners: dict[int, str],
               cell_owners: dict[int, str] | None = None,
               shared: dict | None = None) -> str:
    """Best-effort owner label for one set object, from its referrers.

    Names and structure only, never values. The byte census can say
    "set+128.0" but cannot name the set; this names the first owner
    found, strongest first: frame local, module global, instance
    attribute, class attribute, closure cell, containing container.
    Frame locals come from the caller's f_locals scan, not from
    get_referrers: on CPython 3.11 a frame's fast locals are not
    traversed as referrers until f_locals is materialized, so a set
    held only in a running task's local has NO referrers at all --
    measured locally while building this scan. Referrers inside this
    module are the scan's own bookkeeping and are skipped.
    """
    import types as _types

    label = frame_owners.get(id(target))
    if label is not None:
        return label
    weak = ""
    try:
        referrers = gc.get_referrers(target)
    except Exception:  # noqa: BLE001 - instrumentation must not break jobs
        return "unknown"
    for ref in referrers:
        if isinstance(ref, _types.FrameType):
            if ref.f_globals.get("__name__") == __name__:
                continue
            mod = ref.f_globals.get("__name__", "?").rsplit(".", 1)[-1]
            return f"frame:{mod}.{ref.f_code.co_name}"
        # A suspended generator/coroutine is a direct referrer of its
        # frame's locals (its tp_traverse visits them) while the frame
        # itself never appears in gc.get_objects() -- measured locally
        # on CPython 3.11 while building this scan. An asyncio task's
        # set lives exactly there, so name it through the frame.
        frame = None
        if isinstance(ref, _types.GeneratorType):
            frame = ref.gi_frame
        elif isinstance(ref, _types.CoroutineType):
            frame = ref.cr_frame
        elif isinstance(ref, _types.AsyncGeneratorType):
            frame = ref.ag_frame
        if frame is not None:
            if frame.f_globals.get("__name__") == __name__:
                continue
            mod = frame.f_globals.get("__name__", "?").rsplit(".", 1)[-1]
            return f"frame:{mod}.{frame.f_code.co_name}"
        if isinstance(ref, type):
            with suppress(Exception):
                for key, value in list(vars(ref).items()):
                    if value is target:
                        return f"cls:{ref.__name__}.{key}"
            continue
        if isinstance(ref, dict):
            owner = dict_owners.get(id(ref))
            if owner is not None:
                for key, value in list(ref.items()):
                    if value is target:
                        return f"{owner}.{key}"
                # The set is a KEY of this dict, or nested one level
                # down (a dict-of-sets value): name the dict's owner.
                if any(value is target for value in ref.values()):
                    return f"{owner}[]"
                if target in ref:
                    return f"{owner}<key>"
                continue
            if not weak:
                weak = "dict"
            continue
        if isinstance(ref, _types.CellType):
            # A closure cell: the caller's map names the function
            # whose __closure__ holds this cell, or the frame whose
            # cellvar it is. (The first live catch, 2026-12-17T14:09Z,
            # was exactly this shape -- a 64 MB / 2,374,166-entry set
            # whose only referrer was a cell -- and the referrer walk
            # alone could not name it: the cell's own referrers are
            # the frame, which is not a GC object, and any function
            # that shares the cell.)
            if cell_owners:
                label = cell_owners.get(id(ref))
                if label is not None:
                    return label
            # The cell's own referrers, resolved fully: whoever holds
            # the cell -- a function, a frame, or a suspended
            # generator/coroutine whose frame owns the cellvar. The
            # third live catch (2026-12-17T17:07Z, still just
            # "cell(closure)") proved the holder is none of the shapes
            # the map scans reach, so ask the cell directly.
            cell_referrers: list = []
            with suppress(Exception):
                cell_referrers = gc.get_referrers(ref)
            for cell_ref in cell_referrers:
                if isinstance(cell_ref, _types.FunctionType):
                    # This module's own functions are the scan's
                    # bookkeeping (a genexp inside _set_owner captures
                    # the target as a cellvar; its cell is not an
                    # owner) -- the same skip every frame branch makes.
                    if cell_ref.__module__ == __name__:
                        continue
                    mod = cell_ref.__module__.rsplit(".", 1)[-1]
                    return f"closure:{mod}.{cell_ref.__qualname__}"
                cell_frame = None
                if isinstance(cell_ref, _types.FrameType):
                    cell_frame = cell_ref
                elif isinstance(cell_ref, _types.GeneratorType):
                    cell_frame = cell_ref.gi_frame
                elif isinstance(cell_ref, _types.CoroutineType):
                    cell_frame = cell_ref.cr_frame
                elif isinstance(cell_ref, _types.AsyncGeneratorType):
                    cell_frame = cell_ref.ag_frame
                if cell_frame is not None:
                    # Skip this module's own frames, as every other
                    # frame branch does: a previous scan's _set_owner
                    # frame survives in a referrer cycle (frame ->
                    # materialized locals -> referrers list -> frame)
                    # and its genexp cellvar chain otherwise names the
                    # SCAN as the owner of whatever it last named --
                    # measured locally 2026-12-17, where a module
                    # global set came back "frame:..._set_owner" on
                    # the scan after the one that named it correctly.
                    if cell_frame.f_globals.get("__name__") == __name__:
                        continue
                    mod = cell_frame.f_globals.get(
                        "__name__", "?").rsplit(".", 1)[-1]
                    return f"frame:{mod}.{cell_frame.f_code.co_name}"
                if isinstance(cell_ref, tuple):
                    # A function's __closure__ is a tuple of cells: the
                    # tuple, not the function, is the cell's immediate
                    # referrer. Hop once more to the function holding
                    # that tuple. (Fourth live catch, 2026-12-17T18:14Z:
                    # set:cell(closure)=64MB/2415355, still unnamed.)
                    with suppress(Exception):
                        for tup_ref in gc.get_referrers(cell_ref):
                            if isinstance(tup_ref, _types.FunctionType):
                                if tup_ref.__module__ == __name__:
                                    continue
                                mod = tup_ref.__module__.rsplit(".", 1)[-1]
                                return (f"closure:{mod}."
                                        f"{tup_ref.__qualname__}")
                if isinstance(cell_ref, list):
                    # Fifth live catch (2026-12-17T19:20Z): the cell's
                    # ONLY referrer was a list -- cell(closure)[list:1].
                    # Resolve the list's owner the same way: an owning
                    # dict (module/instance), a frame, or one more hop.
                    list_referrers: list = []
                    with suppress(Exception):
                        list_referrers = gc.get_referrers(cell_ref)
                    for list_ref in list_referrers:
                        if isinstance(list_ref, dict):
                            owner = dict_owners.get(id(list_ref))
                            if owner is not None:
                                for key, value in list(
                                        list_ref.items()):
                                    if value is cell_ref:
                                        return f"{owner}.{key}[cell]"
                            continue
                        if isinstance(list_ref, _types.FrameType):
                            if (list_ref.f_globals.get("__name__")
                                    == __name__):
                                continue
                            mod = list_ref.f_globals.get(
                                "__name__", "?").rsplit(".", 1)[-1]
                            return (f"frame:{mod}."
                                    f"{list_ref.f_code.co_name}[cell]")
                    # Seventh pass (2026-12-17): name the list itself
                    # through the generic holder walk (owning dict,
                    # frame locals incl. live stacks, one container
                    # hop) before falling back to the type census.
                    holder = _object_owner(cell_ref, dict_owners,
                                           shared=shared)
                    if holder is not None:
                        return f"cell(closure)[list@{holder}]"
                    if not weak:
                        # Sixth live catch (2026-12-17T20:28Z): the list
                        # resolved to nothing either, but the elements
                        # are ints (2,392,000 of them). Census the
                        # list's referrers by type -- a __slots__ holder
                        # names itself here.
                        census: dict[str, int] = {}
                        for list_ref in list_referrers:
                            name = type(list_ref).__name__
                            census[name] = census.get(name, 0) + 1
                        detail = ",".join(
                            f"{name}:{count}"
                            for name, count in sorted(census.items())[:6])
                        weak = (f"cell(closure)[list<-{detail}]"
                                if detail else "cell(closure)[list]")
            if not weak:
                census: dict[str, int] = {}
                for cell_ref in cell_referrers:
                    name = type(cell_ref).__name__
                    census[name] = census.get(name, 0) + 1
                detail = ",".join(
                    f"{name}:{count}"
                    for name, count in sorted(census.items())[:6])
                weak = f"cell(closure)[{detail}]" if detail else "cell(closure)"
            continue
        if isinstance(ref, (list, tuple, set, frozenset)):
            if not weak:
                weak = f"in {type(ref).__name__}"
            continue
        # A plain-object holder (v9): a set held directly in a
        # __slots__ attribute has no __dict__ referrer for the walks
        # above to name -- the last unnamed referrer class.
        owner = _object_attr_owner(ref, target)
        if owner is not None:
            return owner
    return weak or "unknown"


def largest_sets(top: int = 3) -> list[tuple[str, int, int]]:
    """Largest live set/frozenset objects by table bytes, with owners.

    Returns ``[(owner_label, bytes, len), ...]``, largest first. Only
    sets whose table is at least 1 MB are named: below that a set
    cannot carry a >=50 MB step. This scan exists because the
    2026-12-16 -> 2026-12-17 steps were classified "set+62/+64/+128 MB"
    by the byte census while every named holder stayed flat and the
    container census (module globals, class attributes, instance
    attributes only) never named a set above ~2k entries: the growing
    set is held somewhere that census cannot see -- a frame local of a
    running task, a closure, or nested inside another container.
    Walking referrers of the largest set objects names it wherever it
    lives. Fail-safe by section, like the rest of this module.
    """
    found: list[tuple[int, int, object]] = []
    try:
        for obj in gc.get_objects():
            if type(obj) in (set, frozenset):
                try:
                    size = sys.getsizeof(obj)
                except (TypeError, OverflowError):
                    continue
                if size >= MIB:
                    found.append((size, id(obj), obj))
    except Exception:  # noqa: BLE001 - instrumentation must not break jobs
        _LOG.warning("RivaL memory largest_sets scan failed", exc_info=True)
        return []
    found.sort(key=lambda item: item[0], reverse=True)
    if not found:
        return []
    candidates = {oid for _size, oid, _obj in found[:top]}
    # One pass naming every module-global dict and instance __dict__
    # by owner, so _set_owner can resolve a referrer dict in O(1);
    # the same pass materializes frame locals to name sets held only
    # in a running task's local variables (see _set_owner).
    dict_owners: dict[int, str] = {}
    frame_owners: dict[int, str] = {}
    cell_owners: dict[int, str] = {}
    try:
        for mod_name, module in list(sys.modules.items()):
            if module is None:
                continue
            namespace = None
            with suppress(Exception):
                namespace = vars(module)
            if isinstance(namespace, dict):
                short = mod_name.rsplit(".", 1)[-1] if mod_name else "?"
                dict_owners[id(namespace)] = f"mod:{short}"
        import types as _types

        def _scan_frame(frame) -> None:
            if frame.f_globals.get("__name__") == __name__:
                return
            namespace = None
            with suppress(Exception):
                namespace = frame.f_locals
            if isinstance(namespace, dict):
                mod = frame.f_globals.get("__name__", "?").rsplit(".", 1)[-1]
                label = f"frame:{mod}.{frame.f_code.co_name}"
                for value in list(namespace.values()):
                    if id(value) in candidates:
                        frame_owners[id(value)] = label

        for obj in gc.get_objects():
            if isinstance(obj, _types.FrameType):
                _scan_frame(obj)
                continue
            if isinstance(obj, _types.TracebackType):
                tb = obj
                while tb is not None:
                    if tb.tb_frame is not None:
                        _scan_frame(tb.tb_frame)
                    tb = tb.tb_next
                continue
            # Suspended generators/coroutines are GC objects while
            # their frames are not: reach the frame through them.
            # f_locals unwraps cell variables, so a set held as a
            # task's cellvar is named here too.
            frame = None
            if isinstance(obj, _types.GeneratorType):
                frame = obj.gi_frame
            elif isinstance(obj, _types.CoroutineType):
                frame = obj.cr_frame
            elif isinstance(obj, _types.AsyncGeneratorType):
                frame = obj.ag_frame
            if frame is not None:
                _scan_frame(frame)
                continue
            if isinstance(obj, _types.FunctionType):
                with suppress(Exception):  # __module__ can be None
                    closure = getattr(obj, "__closure__", None)
                    if closure:
                        mod = (obj.__module__ or "?").rsplit(".", 1)[-1]
                        for cell in closure:
                            cell_owners.setdefault(
                                id(cell), f"closure:{mod}.{obj.__qualname__}")
                continue
            namespace = None
            with suppress(Exception):  # some objects raise on ANY getattr
                namespace = getattr(obj, "__dict__", None)
            if isinstance(namespace, dict):
                dict_owners.setdefault(id(namespace), type(obj).__name__)
        # Live stacks last: a set held as a cellvar/local of a frame
        # that is EXECUTING on some thread (a long-running worker, a
        # to_thread job) is reachable no other way -- frames are not
        # GC objects and a running coroutine's frame is not suspended
        # under its task. The second live catch (2026-12-17T16:19Z,
        # set:cell(closure)=64MB/2390099) survived the closure and
        # suspended-frame scans, which leaves exactly this shape.
        with suppress(Exception):
            for frame in list(sys._current_frames().values()):
                depth = 0
                while frame is not None and depth < 64:
                    _scan_frame(frame)
                    frame = frame.f_back
                    depth += 1
    except Exception:  # noqa: BLE001 - owner naming is best-effort
        _LOG.warning("RivaL memory largest_sets owner map failed",
                     exc_info=True)
    # One shared budget + frame index for every _object_owner call
    # in this scan (see _object_owner): the deep holder walk is
    # capped at 10 s total, not 10 s per candidate.
    owner_shared = {"deadline": time.monotonic() + 10,
                    "frame_index": None}
    out: list[tuple[str, int, int]] = []
    for size, _oid, obj in found[:top]:
        kind = "frozenset" if type(obj) is frozenset else "set"
        label = f"{kind}:{_set_owner(obj, dict_owners, frame_owners, cell_owners, shared=owner_shared)}"
        # Element signature of the largest set only: type names (and
        # tuple component types) of a few elements, never values. The
        # owner hunt needs the key space: 2.37M tuples of four strings
        # is a different builder than 2.37M datetimes.
        if not out:
            with suppress(Exception):
                sample = next(iter(obj))
                if isinstance(sample, tuple):
                    sig = "tuple[" + ",".join(
                        type(part).__name__ for part in sample[:6]) + "]"
                elif isinstance(sample, int):
                    # Magnitude bucket only (digit count), never the
                    # value: epoch seconds, epoch millis, row ids and
                    # hashes live at different magnitudes.
                    digits = len(str(abs(sample))) if sample else 1
                    sig = f"int~1e{digits - 1}"
                    # The bucket alone could not separate the key
                    # spaces that share 15 digits (millis x 100 packs,
                    # microsecond epochs / 10, wide id ranges), so the
                    # range rides too: min..max over the set, a
                    # bounded best-effort pass (a set mutated by
                    # another thread mid-pass raises and the range is
                    # simply omitted). Range endpoints of an internal
                    # key space only -- timestamps and ids, never
                    # payload data.
                    lo = hi = sample
                    complete = True
                    try:
                        for value in obj:
                            if value < lo:
                                lo = value
                            elif value > hi:
                                hi = value
                    except Exception:  # noqa: BLE001 - best-effort
                        complete = False
                    if complete:
                        sig += f"[{lo}..{hi}]"
                else:
                    sig = type(sample).__name__
                label = f"{label} elem:{sig}"
        try:
            out.append((label, size, len(obj)))
        except Exception:  # noqa: BLE001 - a hostile len() must not break this
            out.append((label, size, -1))
    return out


class MemoryReceipt:
    def __init__(self) -> None:
        self._last_counts: Counter | None = None
        self._last_sizes: Counter | None = None
        self._last_rss: int | None = None
        self._holders_at = -HOLDERS_EVERY_S
        self._stored_at = -STORED_EVERY_S
        # Belt and braces for entry points other than main.py: cap the
        # allocator arenas here too (idempotent; see limit_allocator_arenas).
        self._arenas_capped = limit_allocator_arenas()

    @staticmethod
    def _census() -> tuple[Counter, Counter]:
        """Object counts AND payload bytes per type, in one GC pass.

        Counts alone missed the 2026-11-27 step: the +95 MB interval's
        count leaders were ~880 small tick objects, while the retained
        bytes sat in payloads (a few huge buffers count once each).
        sys.getsizeof reports a container's slots and an array's data
        buffer, so summing it per type makes payload growth through
        GC-tracked carriers visible in the same pass. Atomic payloads
        (bytes/str/floats) are not GC-tracked and native buffers owned
        by C extensions (e.g. DuckDB) are not Python objects at all --
        both stay invisible here, which is itself the discriminator if
        a step shows in neither counts nor bytes.
        """
        counts: Counter = Counter()
        sizes: Counter = Counter()
        for index, obj in enumerate(gc.get_objects()):
            if index and index % 8192 == 0:
                # GIL relief on a cadence, same reason as _deep_size:
                # this pass walks every live object in a worker
                # thread. Counts and sizes are unaffected.
                time.sleep(0)
            name = type(obj).__name__
            counts[name] += 1
            try:
                sizes[name] += sys.getsizeof(obj)
            except (TypeError, OverflowError):
                pass
        return counts, sizes

    def sample(self) -> str:
        """One receipt; returns the logged line (for tests)."""
        memory = host_memory.snapshot()
        rss = memory.rss_bytes or 0
        counts, sizes = self._census()
        trimmed = _malloc_trim()
        after = host_memory.snapshot().rss_bytes or rss if trimmed else rss
        rss = after
        grew: int | None = None
        top = ""
        top_bytes = ""
        if self._last_counts is not None and self._last_rss is not None:
            grew = (rss - self._last_rss) // MIB
            delta = counts.copy()
            delta.subtract(self._last_counts)
            top = ", ".join(f"{name}+{n}" for name, n in delta.most_common(TOP) if n > 0)
            if self._last_sizes is not None:
                byte_delta = sizes.copy()
                byte_delta.subtract(self._last_sizes)
                # Only payload-scale moves (>= 1 MB) are signal; the
                # census's own bookkeeping objects churn below that.
                top_bytes = ", ".join(
                    f"{name}{n / MIB:+.1f}" for name, n in byte_delta.most_common(TOP)
                    if n >= MIB)
        self._last_counts, self._last_sizes, self._last_rss = counts, sizes, rss
        # Name what holds it. Above the high-RSS line, at most every 2 hours
        # (a few seconds of CPU, in this worker thread) -- and on any
        # receipt that itself sees a real step, at most every 30 minutes,
        # so a fast climb is attributed on the receipt that saw it instead
        # of two hours later or never. The walk runs BEFORE the receipt
        # line is logged so its results can be stored alongside it: the
        # problem log stores only the first 180 chars of a record
        # (error_log.MAX_TEXT), and the per-rank holder lines log at INFO
        # below pressure, so neither the old line order (growth fields
        # last, always truncated away) nor the separate lines ever
        # reached durable storage -- every stored receipt from the
        # 2026-11-26 RAM kill onward ends mid-word at "top_gr". The
        # holders themselves are emitted as their own line below (see
        # there for why they no longer ride inside the receipt line).
        import time as _time
        now = _time.monotonic()
        high = after // MIB >= HOLDERS_ABOVE_MB
        due = now - self._holders_at >= HOLDERS_EVERY_S
        stepped = (grew is not None and grew >= GREW_MB
                   and now - self._holders_at >= HOLDERS_GROWTH_EVERY_S)
        holders: list[tuple[str, int]] = []
        if (high and due) or stepped:
            self._holders_at = now
            holders, partial = memory_holders(top=6)
            if partial:
                _LOG.warning(
                    "RivaL memory holders partial: node budget exhausted; "
                    "holders may be missing and sizes are lower bounds")
        # Growth attribution FIRST, host detail LAST: the stored copy of
        # this line is truncated at 180 chars, so the fields that name
        # the growth must live inside that budget and the detail (already
        # carried by the pressure warnings) is what gets cut.
        line = f"rss_mb={rss // MIB} after_trim_mb={after // MIB}"
        if grew is not None:
            line += f" grew_mb={grew} top_growth=[{top or 'none'}]"
        line += (f" objects={sum(counts.values())}"
                 f" arenas={'capped' if self._arenas_capped else 'native'}"
                 f" {memory.detail}")
        # Stored = logged at WARNING, the only level RecentProblems
        # captures into rival_problem_log. A real step stores at once;
        # otherwise the first sample at/after the hourly boundary
        # stores, so the stored stream holds ~1 receipt/hour even when
        # every step is sub-threshold. The bytes and holders lines
        # below follow this same stored level, as they followed the
        # step level before.
        big_step = grew is not None and grew >= GREW_MB
        stored = big_step or (grew is not None
                              and now - self._stored_at >= STORED_EVERY_S)
        if stored:
            self._stored_at = now
            _LOG.warning("RivaL memory receipt %s", line)
        else:
            _LOG.info("RivaL memory receipt %s", line)
        if top_bytes:
            # The byte census rides on its OWN stored line, not inside
            # the receipt line: the problem log keeps only WARNING+ and
            # truncates text at 180 chars, and the receipt's top_growth
            # segment eats that whole budget -- in every stored receipt
            # since the census deployed (2026-11-27) the text ends inside
            # top_growth, so top_bytes never once reached durable
            # storage and the step hunt stayed blind exactly on the
            # receipts that saw steps (+131/+163 MB on 2026-11-28).
            # Same remedy as the holders line below. It logs at warning
            # whenever the receipt itself did (a real growth step), so
            # step attribution always lands in the problem log.
            if stored:
                _LOG.warning("RivaL memory bytes %s", top_bytes)
            else:
                _LOG.info("RivaL memory bytes %s", top_bytes)
        if holders:
            # The holders list rides on its OWN stored line, not inside
            # the receipt line: the first attributable receipt (2026-11-26
            # 19:53Z) proved the receipt's own top_growth segment eats the
            # whole 180-char storage budget and the holders segment fell
            # off the end -- stored text ended at "hold". A dedicated
            # template keeps the top holders queryable on their own; it
            # logs at warning whenever the receipt itself did (a real
            # growth step) or under pressure, so growth episodes always
            # leave the attribution in durable storage.
            combined = ", ".join(f"{name}={size // MIB}MB"
                                 for name, size in holders[:4])
            if stored or getattr(memory, "pressure", False):
                _LOG.warning("RivaL memory holders %s", combined)
            else:
                _LOG.info("RivaL memory holders %s", combined)
            # One line per rank, as before: routine attribution is
            # information, not a problem -- at warning level every 2-hour
            # sample landed on the status card as six red lines while
            # memory was a third of the limit. Only when memory is
            # actually tight are the holders a warning.
            level = logging.WARNING if getattr(memory, "pressure", False) else logging.INFO
            for rank, (name, size) in enumerate(holders, start=1):
                _LOG.log(level, f"RivaL memory holder #{rank}: %s=%dMB", name, size // MIB)
        if stored:
            # Entry counts ride on their OWN stored line, for the same
            # 180-char reason as the bytes and holders lines above.
            # Computed only on stored receipts: the stored cadence
            # (hourly, and at once on a real step) is exactly the
            # cadence at which an entry delta names a growing owner.
            containers = container_census()
            if containers:
                combined = ", ".join(
                    f"{name}={n}" for name, n in containers[:CONTAINER_LOG_TOP])
                _LOG.warning("RivaL memory containers %s", combined)
            # The largest set objects ride on their OWN stored line,
            # for the same 180-char reason: the byte census's repeated
            # "set+64/+128 MB" step classifications (2026-12-16/17)
            # named a type, never an owner, and neither the holders
            # walk nor the container census can see a set held in a
            # frame local or nested in another container.
            big_sets = largest_sets()
            if big_sets:
                combined = ", ".join(
                    f"{label}={size // MIB}MB/{n}" for label, size, n in big_sets)
                _LOG.warning("RivaL memory largest_sets %s", combined)
                # One line per rank, as with the holders above: the
                # combined line truncates at 180 chars in the problem
                # log, and through 2026-12-17 that cut every rank
                # after the first -- a second giant set (the byte
                # census's "set+128" steps imply one) never reached
                # durable storage at all.
                # The rank is baked into the format string itself
                # (v9): as a %-argument it left every rank on ONE
                # rollup template, so the problem log kept a single
                # text per hour for all ranks and merged their counts
                # (Workstream B, section 4). The holders loop above
                # already formats its rank in; this line now matches.
                for rank, (label, size, n) in enumerate(big_sets, start=1):
                    _LOG.warning(
                        f"RivaL memory largest_sets #{rank}: %s=%dMB/%d",
                        label, size // MIB, n)
        return line


def census_snapshot() -> tuple[int, Counter, Counter]:
    """One (rss_bytes, counts, sizes) census snapshot for before/after pairs.

    The same GC pass MemoryReceipt.sample() uses, exposed so a periodic
    job can bracket its own run with a pair and have the delta attributed
    to it (memory step attribution plan, 2026-11-27). Read-only: it
    counts live objects, it changes nothing.
    """
    counts, sizes = MemoryReceipt._census()
    rss = getattr(host_memory.snapshot(), "rss_bytes", None) or 0
    return rss, counts, sizes


def census_start():
    """Fail-safe before snapshot for job wraps: None when unavailable.

    The wraps are additive logging only, so a census failure must never
    break the job it brackets -- callers pass the result to
    log_job_census(), which treats None as "no bracket".
    """
    try:
        return census_snapshot()
    except Exception:  # noqa: BLE001 - instrumentation must not break jobs
        _LOG.warning("RivaL memory census snapshot unavailable", exc_info=True)
        return None


def census_delta(before, after) -> dict:
    """Delta between two census_snapshot() results, without logging.

    Returns rss_delta_mb (signed whole MB) plus the receipt's own
    top-growth formats: count deltas for the TOP types, and byte deltas
    restricted to payload-scale moves (>= 1 MB), matching sample().
    """
    rss_before, counts_before, sizes_before = before
    rss_after, counts_after, sizes_after = after
    count_delta = counts_after.copy()
    count_delta.subtract(counts_before)
    top_counts = ", ".join(
        f"{name}+{n}" for name, n in count_delta.most_common(TOP) if n > 0)
    byte_delta = sizes_after.copy()
    byte_delta.subtract(sizes_before)
    top_bytes = ", ".join(
        f"{name}{n / MIB:+.1f}" for name, n in byte_delta.most_common(TOP)
        if n >= MIB)
    return {
        "rss_delta_mb": (rss_after - rss_before) // MIB,
        "top_counts": top_counts,
        "top_bytes": top_bytes,
    }


def log_job_census(job: str, before, store=None) -> str:
    """Take the after snapshot for ``job`` and log its census delta line.

    One INFO line per run: ``memory census job=<name> rss_delta_mb=<n>
    top_counts=<...> top_bytes=<...>``. Additive logging only -- the
    caller passes the before snapshot from census_start() and its
    control flow is unchanged; a missing or unreadable bracket logs
    nothing and returns "". Returns the logged line (for tests).

    When ``store`` is given, the same reading is also persisted to
    rival_memory_census_runs (see memory_census_log), best-effort: the
    stdout line alone left the 2026-11-28 -> 2026-11-30 classification
    window unrecoverable, because Discloud retains seconds of it and
    restarts erase the rest. A persistence failure logs a warning and
    the line is still emitted and returned, exactly as before.

    Before the after snapshot, the job's freed memory is released to
    the OS (release_job_memory): the 2026-12-01 census verdict named
    this bracket's jobs on steps that were freed-but-held transients,
    so the stored after RSS is the post-release reading and the
    release itself gets its own INFO line (``memory release job=...``)
    alongside the census line, whose format is unchanged.
    """
    if before is None:
        return ""
    try:
        pre_release = getattr(host_memory.snapshot(), "rss_bytes", None) or 0
        collected, trimmed = release_job_memory()
        after = census_snapshot()
        recorded_at = datetime.now(UTC)
        delta = census_delta(before, after)
    except Exception:  # noqa: BLE001 - instrumentation must not break jobs
        _LOG.warning("RivaL memory census for job=%s unavailable", job,
                     exc_info=True)
        return ""
    _LOG.info(
        "RivaL memory release job=%s released_mb=%d collected=%d trimmed=%s",
        job, (pre_release - after[0]) // MIB, collected, trimmed)
    line = (f"memory census job={job} rss_delta_mb={delta['rss_delta_mb']}"
            f" top_counts=[{delta['top_counts'] or 'none'}]"
            f" top_bytes=[{delta['top_bytes'] or 'none'}]")
    _LOG.info("RivaL %s", line)
    if store is not None:
        _persist_job_census(store, job, before, after, delta, recorded_at)
    return line


def _persist_job_census(store, job, before, after, delta, recorded_at) -> None:
    """Best-effort durable copy of one job census reading.

    Swallows every failure into a warning: the census is additive
    instrumentation and must never break the job it brackets.
    """
    try:
        MemoryCensusLog(store).record_run(
            job=job, recorded_at=recorded_at,
            rss_before_mb=before[0] // MIB, rss_after_mb=after[0] // MIB,
            rss_delta_mb=delta["rss_delta_mb"],
            top_counts=delta["top_counts"], top_bytes=delta["top_bytes"])
    except Exception:  # noqa: BLE001 - instrumentation must not break jobs
        _LOG.warning("RivaL memory census persist for job=%s failed", job,
                     exc_info=True)
