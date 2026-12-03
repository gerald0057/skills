#!/usr/bin/env python3
"""Bounded, offline SmartRF DebugIO inference over logic-analyzer edge artifacts."""
from __future__ import annotations

import argparse
import hashlib
import heapq
import itertools
import json
import math
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
import time


ROLES = ("TXEN", "RXEN", "SYNC_WIN", "SYNC_PUL")
RECORD = struct.Struct("<QQB")
MAX_CHANNELS = 16
MAX_CANDIDATES = 512
MIN_REPEATS = 3
MATCH_RATIO = 0.8
RULESET_VERSION = "hardware-v3"
SYNC_WIDTH_SECONDS = 100e-9
SYNC_END_SECONDS = 250e-9


class AnalysisError(Exception):
    """An expected input, resource, or output failure with a machine-readable code."""

    def __init__(self, code: str, message: str, stage: str = "input") -> None:
        super().__init__(message)
        self.code, self.stage = code, stage


def require(condition: bool, message: str, code: str = "INVALID_INPUT") -> None:
    if not condition:
        raise AnalysisError(code, message)


def integer(value: object, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= (1 << 63) - 1


def invalid_constant(value: str) -> None:
    raise AnalysisError("INVALID_INPUT", f"Non-finite JSON number: {value}")


def regular_size(path: Path) -> int:
    """Reject pipes/devices before opening an input; return its declared byte size."""
    info = path.stat()
    require(stat.S_ISREG(info.st_mode), f"Not a regular file: {path}")
    return info.st_size


def read_json(path: Path, limit: int) -> dict:
    require(regular_size(path) <= limit, f"JSON exceeds {limit} bytes: {path}", "INPUT_LIMIT")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    require(len(raw) <= limit, "JSON grew beyond its read limit", "INPUT_LIMIT")
    value = json.loads(raw, parse_constant=invalid_constant)
    require(isinstance(value, dict), "Expected a JSON object")
    return value


class Budget:
    """Wall-clock and temporary-storage limits, checked during every streaming pass."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.deadline = time.monotonic() + args.max_seconds
        self.temp_bytes = 0

    def check(self) -> None:
        if time.monotonic() >= self.deadline:
            raise AnalysisError("TIME_LIMIT", "Analysis deadline exceeded; select a smaller window", "analysis")

    def reserve_record(self) -> None:
        self.check()
        self.temp_bytes += RECORD.size
        if self.temp_bytes > self.args.max_temp_bytes:
            raise AnalysisError("TEMP_LIMIT", "Interval spool exceeds temporary-storage budget", "analysis")


class Stats:
    """Exact count/extrema and online population mean/variance, without retaining values."""

    def __init__(self) -> None:
        self.count = 0
        self.minimum = self.maximum = None
        self.mean = self.m2 = 0.0

    def add(self, value: int) -> None:
        self.count += 1
        self.minimum = value if self.minimum is None else min(self.minimum, value)
        self.maximum = value if self.maximum is None else max(self.maximum, value)
        delta = value - self.mean
        self.mean += delta / self.count
        self.m2 += delta * (value - self.mean)

    def result(self, rate: float) -> dict:
        values = {"min": self.minimum, "max": self.maximum,
                  "mean": self.mean if self.count else None,
                  "stddev": math.sqrt(max(0, self.m2 / self.count)) if self.count else None}
        result = {"count": self.count}
        for name, value in values.items():
            result[f"{name}_samples"] = value
            result[f"{name}_seconds"] = None if value is None else value / rate
        return result


class Channel:
    """One channel's fixed-size disk intervals and constant-memory validated facts."""

    def __init__(self, measurement: dict, folder: Path, start: int, end: int, budget: Budget) -> None:
        self.id = measurement["physical_id"]
        self.measurement = measurement
        self.path = folder / f"{self.id}.intervals"
        self.start, self.end, self.budget = start, end, budget
        self.level = measurement["initial_level"]
        self.segment_start = start
        self.start_observed = False
        self.last = None
        self.rising = self.falling = self.boundary = self.high_samples = 0
        self.width = Stats()
        self.period = Stats()
        self.last_rise = None

    def close_high(self, stream, end: int, end_observed: bool) -> None:
        width = end - self.segment_start
        if not self.level or width == 0:
            return
        self.budget.reserve_record()
        flags = int(self.start_observed) | (int(end_observed) << 1)
        stream.write(RECORD.pack(self.segment_start, end, flags))
        self.high_samples += width
        if flags == 3:
            self.width.add(width)
        else:
            self.boundary += 1

    def consume(self, stream, event: dict) -> None:
        sample, level = event.get("sample"), event.get("new_level")
        require(integer(sample) and self.start <= sample < self.end, "Edge is outside its sample window")
        require(type(level) is int and level in (0, 1), "Edge level must be 0 or 1")
        require(event.get("edge") == ("rising" if level else "falling"), "Edge name disagrees with level")
        require(self.last is None or sample > self.last, "Edges must be strictly ordered within each channel")
        forced_boundary = self.last is None and sample == self.start
        require(level != self.level or forced_boundary, "Repeated edge level")
        self.close_high(stream, sample, True)
        self.segment_start, self.start_observed = sample, True
        self.level, self.last = level, sample
        if level:
            self.rising += 1
            if self.last_rise is not None:
                self.period.add(sample - self.last_rise)
            self.last_rise = sample
        else:
            self.falling += 1

    def finish(self, stream) -> None:
        self.close_high(stream, self.end, False)
        item = self.measurement
        require(item["final_level"] == self.level, f"Final level mismatch on channel {self.id}")
        expected = item["edges"]
        for key, actual in (("total", self.rising + self.falling), ("rising", self.rising), ("falling", self.falling)):
            require(type(expected.get(key)) is int and expected[key] == actual, f"Edge count mismatch on channel {self.id}")
        levels = item.get("levels", {})
        require(levels.get("high_samples") == self.high_samples and
                levels.get("low_samples") == self.end - self.start - self.high_samples,
                f"Level duration mismatch on channel {self.id}")

    def intervals(self, complete: bool = True):
        """Yield ordered (start, end, observed-boundary flags); memory is O(1)."""
        with self.path.open("rb") as stream:
            while raw := stream.read(RECORD.size):
                self.budget.check()
                interval = RECORD.unpack(raw)
                if not complete or interval[2] == 3:
                    yield interval

    def facts(self, rate: float) -> dict:
        return {"channel": self.id, "name": self.measurement.get("name", str(self.id)),
                "initial_level": self.measurement["initial_level"], "final_level": self.level,
                "edges": self.rising + self.falling, "complete_high_intervals": self.width.count,
                "boundary_high_intervals": self.boundary,
                "high_ratio": self.high_samples / (self.end - self.start),
                "high_width": self.width.result(rate), "rising_period": self.period.result(rate)}


def load_artifacts(args: argparse.Namespace, folder: Path, budget: Budget):
    """Validate the manifest and every edge before returning disk-backed channels."""
    manifest_path = Path(args.waveform_result).resolve()
    manifest = read_json(manifest_path, min(args.max_input_bytes, 8 << 20))
    require(type(manifest.get("schema_version")) is int and manifest["schema_version"] == 1 and
            manifest.get("status") == "success", "Unsupported or unsuccessful waveform result")
    source, request = manifest.get("source", {}), manifest.get("request", {})
    rate = source.get("samplerate_hz")
    require(type(rate) in (int, float) and math.isfinite(rate) and rate > 0, "Invalid sample rate")
    sample_count = source.get("sample_count")
    require(integer(sample_count, 1), "Invalid source sample count")
    window = request.get("window", {})
    start, end = window.get("start_sample"), window.get("end_sample")
    require(integer(start) and integer(end, 1) and start < end <= sample_count, "Invalid analysis window")
    measurements = manifest.get("measurements")
    require(isinstance(measurements, list) and 1 <= len(measurements) <= MAX_CHANNELS, "Expected 1–16 channel measurements")
    channels = {}
    for item in measurements:
        require(isinstance(item, dict), "Invalid channel measurement")
        channel = item.get("physical_id")
        require(integer(channel) and channel not in channels, "Invalid or duplicate channel ID")
        require(item.get("window") == window, "Channel window does not match request window")
        for field in ("initial_level", "final_level"):
            require(type(item.get(field)) is int and item[field] in (0, 1), f"Invalid {field}")
        require(isinstance(item.get("edges"), dict), "Missing edge counts")
        channels[channel] = Channel(item, folder, start, end, budget)
    detail = manifest.get("event_detail")
    require(isinstance(detail, dict), "Complete event_detail is required; edge examples are insufficient")
    require(isinstance(detail.get("file"), str) and detail["file"], "Missing event file")
    require(integer(detail.get("count")) and integer(detail.get("bytes")), "Invalid event count or byte count")
    digest = detail.get("sha256")
    require(isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest), "Invalid SHA-256")
    event_path = Path(detail["file"])
    if not event_path.is_absolute():
        event_path = manifest_path.parent / event_path
    event_size = regular_size(event_path)
    require(event_size == detail["bytes"], "Event file byte count mismatch")
    require(event_size + regular_size(manifest_path) <= args.max_input_bytes, "Input byte budget exceeded", "INPUT_LIMIT")
    require(detail["count"] <= args.max_events, "Event count budget exceeded", "EVENT_LIMIT")
    streams = {key: channel.path.open("wb") for key, channel in channels.items()}
    count = byte_count = 0
    sha = hashlib.sha256()
    try:
        with event_path.open("rb") as source_file:
            while raw := source_file.readline(65537):
                budget.check()
                require(len(raw) <= 65536, "Event line exceeds 64 KiB", "INPUT_LIMIT")
                byte_count += len(raw)
                require(byte_count <= event_size, "Event file grew while reading", "INPUT_LIMIT")
                count += 1
                require(count <= args.max_events, "Event count budget exceeded", "EVENT_LIMIT")
                sha.update(raw)
                event = json.loads(raw, parse_constant=invalid_constant)
                require(isinstance(event, dict) and integer(event.get("channel")) and event["channel"] in channels, "Unknown event channel")
                channels[event["channel"]].consume(streams[event["channel"]], event)
        require(count == detail["count"] and byte_count == detail["bytes"] and sha.hexdigest() == digest,
                "Event count, length or SHA-256 mismatch", "INTEGRITY_ERROR")
        for channel in channels.values():
            channel.finish(streams[channel.id])
    finally:
        for stream in streams.values():
            stream.close()
    return manifest_path, manifest, channels, rate, start, end, count


def load_mapping(path: str | None, channels: dict[int, Channel]) -> list[dict]:
    if path is None:
        return []
    value = read_json(Path(path), 65536)
    devices = value.get("devices")
    require(isinstance(devices, list) and 1 <= len(devices) <= 2, "Mapping requires 1–2 devices")
    names, used = set(), set()
    for device in devices:
        require(isinstance(device, dict), "Invalid mapped device")
        name, signals = device.get("id"), device.get("signals")
        require(isinstance(name, str) and 0 < len(name) <= 64 and name not in names, "Invalid or duplicate device id")
        names.add(name)
        require(isinstance(signals, dict) and set(signals) <= set(ROLES), "Unknown signal role in mapping")
        for channel in signals.values():
            require(channel is None or (integer(channel) and channel in channels and channel not in used), "Mapped channels must exist and cannot be reused")
            if channel is not None:
                used.add(channel)
    return devices


class Relations:
    """Cache bounded relation counts; never retain individual intervals in memory."""

    def __init__(self, channels: dict[int, Channel], rate: float) -> None:
        self.channels, self.cache, self.triple_cache = channels, {}, {}
        self.pulse_width_limit = max(2, math.ceil(rate * SYNC_WIDTH_SECONDS))
        self.sync_end_tolerance = max(1, math.ceil(rate * SYNC_END_SECONDS))

    def pair(self, outer: int, inner: int) -> dict:
        key = outer, inner
        if key in self.cache:
            return self.cache[key]
        left, right = self.channels[outer], self.channels[inner]
        stream = iter(left.intervals())
        current = next(stream, None)
        contained = proper = ending = overlap = rises_inside = 0
        preparation = Stats()
        for pulse in right.intervals():
            while current is not None and current[1] < pulse[0]:
                current = next(stream, None)
            if current is not None:
                if current[0] <= pulse[0] and pulse[1] <= current[1]:
                    contained += 1
                    proper += current[0] < pulse[0]
                    if current[0] < pulse[0]:
                        preparation.add(pulse[0] - current[0])
                rises_inside += current[0] <= pulse[0] < current[1]
                if current[0] <= pulse[0] <= current[1] and current[1] - pulse[0] <= self.sync_end_tolerance:
                    ending += 1
        # Independent merge covers even one long interval overlapping many short ones.
        # Truncated highs still prove simultaneous activity. Only duration and
        # nesting statistics exclude intervals with unobserved boundaries.
        a, b = iter(left.intervals(False)), iter(right.intervals(False))
        x, y = next(a, None), next(b, None)
        while x is not None and y is not None:
            overlap += max(0, min(x[1], y[1]) - max(x[0], y[0]))
            if x[1] <= y[1]:
                x = next(a, None)
            else:
                y = next(b, None)
        spread = preparation.maximum - preparation.minimum if preparation.count else None
        result = {"contained": contained, "proper": proper, "end_coupled": ending, "overlap_samples": overlap,
                  "rises_inside": rises_inside, "preparation_spread_samples": spread,
                  "preparation_mean_samples": preparation.mean if preparation.count else None,
                  "stable_preparation": preparation.count >= 2 and spread <= 2}
        self.cache[key] = result
        return result

    def sync_cycles(self, rx: int, win: int, pul: int) -> int:
        """Count distinct complete RX cycles with one contained window and one marker.

        The marker must be complete and rise near window closure. Multiple
        windows/markers in a receiver are ambiguous, not repeated support.
        """
        key = rx, win, pul
        if key not in self.triple_cache:
            windows, markers = Cursor(self.channels[win]), Cursor(self.channels[pul])
            count = 0
            for left, right, _ in self.channels[rx].intervals():
                window, pulse, ambiguous = rx_context(left, right, windows, markers)
                if (not ambiguous and window and pulse and window[0] > left and pulse[2] == 3 and
                        0 <= window[1] - pulse[0] <= self.sync_end_tolerance):
                    count += 1
            self.triple_cache[key] = count
        return self.triple_cache[key]

    def handoffs(self, tx: int, rx: int) -> int:
        """Count TX intervals near a preceding/following RX, beyond non-overlap alone."""
        left, right = self.channels[tx], self.channels[rx]
        distance = max(left.width.mean, right.width.mean)
        stream = iter(right.intervals())
        previous, current = None, next(stream, None)
        count = 0
        for pulse in left.intervals():
            while current is not None and current[1] <= pulse[0]:
                previous, current = current, next(stream, None)
            before = previous is not None and 0 <= pulse[0] - previous[1] <= distance
            after = current is not None and 0 <= current[0] - pulse[1] <= distance
            count += before or after
        return count


def receive_cores(channels: dict[int, Channel], relations: Relations) -> list[dict]:
    """Use repeated nesting or a complete single-cycle triple; never boundary-only highs."""
    active = [key for key in sorted(channels) if channels[key].width.count >= 1]
    cores = []
    for rx, win in itertools.permutations(active, 2):
        r, w = channels[rx], channels[win]
        evidence = relations.pair(rx, win)
        ratio = evidence["proper"] / max(r.width.count, w.width.count)
        if ratio < MATCH_RATIO or r.width.mean <= w.width.mean:
            continue
        repeated = min(r.width.count, w.width.count) >= 2
        core = {"signals": dict(zip(ROLES, (None, rx, win, None))),
                "score": 4 + 2 * ratio + 2 * evidence["stable_preparation"],
                "evidence": {"nested_windows": evidence["proper"], "nesting_ratio": ratio,
                             "preparation_spread_samples": evidence["preparation_spread_samples"],
                             "preparation_mean_samples": evidence["preparation_mean_samples"],
                             "stable_preparation": evidence["stable_preparation"]}}
        if repeated:
            cores.append(core)
        if repeated and w.width.mean <= max(2, r.width.mean / 8):
            # A narrow nested signal alone can be a search window OR a marker.
            # Keep both explanations until independent evidence resolves them.
            cores.append({"signals": dict(zip(ROLES, (None, rx, None, win))), "score": core["score"],
                          "evidence": {"nested_markers": evidence["proper"], "nesting_ratio": ratio,
                                       "shape_ambiguity": "narrow_window_or_sync_marker"}})
        for pul in active:
            if (pul in (rx, win) or channels[pul].width.maximum > relations.pulse_width_limit or
                    channels[pul].width.mean > max(2, w.width.mean / 4)):
                continue
            marker = relations.pair(win, pul)
            # Search/timeout windows legitimately have no marker. Validate observed
            # markers against distinct, coherent RX/window/marker cycles.
            if marker["end_coupled"] / channels[pul].width.count < MATCH_RATIO:
                continue
            cycles = relations.sync_cycles(rx, win, pul)
            ratio = cycles / channels[pul].width.count
            if ratio >= MATCH_RATIO:
                cores.append({"signals": {**core["signals"], "SYNC_PUL": pul},
                              "score": core["score"] + 4 * ratio,
                              "evidence": {**core["evidence"], "end_coupled_markers": marker["end_coupled"], "marker_ratio": ratio,
                                           "complete_sync_cycles": cycles, "window_sync_ratio": cycles / w.width.count,
                                           "support": "repeated" if cycles >= 2 else "single_cycle"}})
        if len(cores) > MAX_CANDIDATES:
            raise AnalysisError("CANDIDATE_LIMIT", "Too many receive candidates; supply a mapping or a smaller channel set", "inference")
    return cores


def infer(channels: dict[int, Channel], mapped: list[dict], relations: Relations) -> tuple[list[dict], list[dict]]:
    """Jointly rank non-reusing assignments; publish only invariant near-best roles."""
    cores = receive_cores(channels, relations)
    names = [item["id"] for item in mapped]
    for name in ("A", "B", "C", "D"):
        if len(names) < 2 and name not in names:
            names.append(name)
    options = []
    for index in range(2):
        fixed = mapped[index]["signals"] if index < len(mapped) else {}
        base = {"id": names[index], "signals": {role: fixed.get(role) for role in ROLES}, "score": 0.0, "evidence": {}}
        choices = [base] if index < len(mapped) else [None]
        for core in cores:
            if any(value is None and core["signals"][role] is not None for role, value in fixed.items()):
                continue
            if any(value is not None and core["signals"][role] is not None and value != core["signals"][role] for role, value in fixed.items()):
                continue
            signals = {**core["signals"], **fixed}
            ids = [value for value in signals.values() if value is not None]
            if len(ids) != len(set(ids)):
                continue
            tx, rx = signals["TXEN"], signals["RXEN"]
            if tx is not None and rx is not None and relations.pair(rx, tx)["overlap_samples"]:
                if fixed.get("TXEN") is None or fixed.get("RXEN") is None:
                    continue
            score = core["score"]
            evidence = dict(core["evidence"])
            choices.append({"id": names[index], "signals": signals, "score": score, "evidence": evidence})
        # Different cores can collapse to the same explicitly constrained assignment.
        unique = {}
        for item in choices:
            key = None if item is None else tuple(item["signals"].values())
            if key not in unique or (item and item["score"] > unique[key]["score"]):
                unique[key] = item
        options.append(sorted(unique.values(), key=lambda item: -(item["score"] if item else 0)))
    solutions = {}
    visited = 0
    best_rank = (-1, -math.inf)
    for pair in itertools.product(*options):
        next(iter(channels.values())).budget.check()
        if not mapped and pair[0] is None and pair[1] is not None:
            continue
        if not mapped and all(pair) and pair[0]["signals"]["RXEN"] >= pair[1]["signals"]["RXEN"]:
            continue
        groups = [item for item in pair if item is not None]
        anchors = sum("marker_ratio" in item["evidence"] for item in groups)
        # Complete receive triples outrank decompositions into weak nested pairs.
        # Each TX contributes at most two handoff and two peer-sync points.
        # RX rampup is device-specific; equal peer delays do not resolve roles.
        if (anchors, sum(item["score"] + 4 for item in groups)) < (best_rank[0], best_rank[1] - 0.25):
            continue
        used = [value for group in groups for value in group["signals"].values() if value is not None]
        if len(used) != len(set(used)):
            continue
        tx_choices = []
        for group in groups:
            index = names.index(group["id"])
            fixed = mapped[index]["signals"] if index < len(mapped) else {}
            choices = [(group["signals"]["TXEN"], 0, 0)]
            rx = group["signals"]["RXEN"]
            minimum = 1 if "marker_ratio" in group["evidence"] else 2
            if "TXEN" not in fixed and rx is not None and channels[rx].width.count >= minimum:
                for tx in sorted(channels):
                    channel = channels[tx]
                    if tx in used or channel.width.count < minimum or relations.pair(rx, tx)["overlap_samples"]:
                        continue
                    handoffs = relations.handoffs(tx, rx)
                    ratio = handoffs / max(channel.width.count, channels[rx].width.count)
                    if ratio >= MATCH_RATIO:
                        choices.append((tx, 2 * ratio, handoffs))
            tx_choices.append(choices)
        for assignments in itertools.product(*tx_choices):
            selected, score = [], 0.0
            for group, (tx, bonus, handoffs) in zip(groups, assignments):
                evidence = dict(group["evidence"])
                if handoffs:
                    evidence["tx_rx_handoffs"] = handoffs
                if tx is not None:
                    for peer in groups:
                        pul = peer["signals"]["SYNC_PUL"]
                        if peer is group or pul is None or not channels[pul].width.count:
                            continue
                        hits = relations.pair(tx, pul)["rises_inside"]
                        ratio = hits / channels[pul].width.count
                        evidence["peer_sync_during_tx"] = {"count": hits, "ratio": ratio, "pulse_channel": pul}
                        if ratio >= MATCH_RATIO:
                            bonus += 2 * ratio
                selected.append({"id": group["id"], "signals": {**group["signals"], "TXEN": tx}, "evidence": evidence})
                score += group["score"] + bonus
            all_ids = [value for item in selected for value in item["signals"].values() if value is not None]
            if len(all_ids) != len(set(all_ids)):
                continue
            visited += 1
            if visited > MAX_CANDIDATES:
                raise AnalysisError("CANDIDATE_LIMIT", "Too many joint assignments; supply a mapping or reduce channels", "inference")
            key = tuple((item["id"], tuple(item["signals"].values())) for item in selected)
            if key not in solutions or score > solutions[key]["score"]:
                solutions[key] = {"score": score, "receive_anchors": anchors, "devices": selected}
                best_rank = max(best_rank, (anchors, score))
    ranked = sorted(solutions.values(), key=lambda item: (-item["receive_anchors"], -item["score"], repr(item["devices"])))
    if not ranked or (not mapped and ranked[0]["score"] == 0):
        # Without a search-window anchor, two alternating channels have symmetric roles.
        alternatives = []
        for a, b in itertools.combinations(sorted(channels), 2):
            if channels[a].width.count >= 2 and channels[b].width.count >= 2 and not relations.pair(a, b)["overlap_samples"]:
                ordered = heapq.merge(interval_events(channels[a], "a"), interval_events(channels[b], "b"))
                previous, switches, total = None, 0, 0
                for _, _, flags, role in ordered:
                    if flags == 3:
                        switches += previous is not None and role != previous
                        previous, total = role, total + 1
                if switches >= 3 and switches / (total - 1) >= MATCH_RATIO:
                    for tx, rx in ((a, b), (b, a)):
                        alternatives.append({"score": None, "devices": [{"id": "A", "signals": dict(zip(ROLES, (tx, rx, None, None)))}],
                                             "reason": "alternating_activity_without_role_anchor"})
        return [], alternatives
    near = [item for item in ranked if item["receive_anchors"] == ranked[0]["receive_anchors"] and
            item["score"] >= ranked[0]["score"] - 0.25]
    result = []
    for selected in near[0]["devices"]:
        index = names.index(selected["id"])
        fixed = mapped[index]["signals"] if index < len(mapped) else {}
        device = {"id": selected["id"], "signals": {}, "evidence": selected["evidence"]}
        for role in ROLES:
            values = set()
            for solution in near:
                match = next((item for item in solution["devices"] if
                              (item["id"] == selected["id"] if mapped else
                               item["signals"]["RXEN"] == selected["signals"]["RXEN"])), None)
                values.add(match["signals"][role] if match else None)
            value = selected["signals"][role]
            if role in fixed:
                status = "not_captured" if fixed[role] is None else "confirmed"
                value = fixed[role]
            elif len(values) > 1:
                value, status = None, "ambiguous"
            else:
                status = "inferred" if value is not None else "not_observed"
            if value is not None and channels[value].rising + channels[value].falling == 0:
                status = "inactive"
            device["signals"][role] = {"channel": value, "status": status,
                                       "candidates": sorted(v for v in values if v is not None)}
        result.append(device)
    return result, near


class Cursor:
    """Monotonic interval lookup, inclusive at the outer end for sync rising edges."""

    def __init__(self, channel: Channel | None) -> None:
        self.stream = iter(channel.intervals(False)) if channel else iter(())
        self.current = next(self.stream, None)

    def within(self, start: int, end: int):
        while self.current is not None and self.current[0] < start:
            self.current = next(self.stream, None)
        if self.current is not None and self.current[0] <= end:
            return self.current
        return None

    def take(self, start: int, end: int, rising_only: bool = False):
        """Consume starts inside an RX window, returning the first and exact count."""
        self.within(start, end)
        first, count = None, 0
        while self.current is not None and self.current[0] <= end:
            if not rising_only or self.current[2] & 1:
                if first is None:
                    first = self.current
                count += 1
            self.current = next(self.stream, None)
        return first, count


def rx_context(left: int, right: int, windows: Cursor, markers: Cursor):
    """Return a unique RX context; competing windows/markers remain ambiguous."""
    window, window_count = windows.take(left, right)
    pulse, pulse_count = markers.take(left, right, rising_only=True)
    valid_window = window is not None and window[2] == 3 and window[1] <= right
    ambiguous = window_count > 1 or pulse_count > 1 or (window_count > 0 and not valid_window)
    if valid_window and pulse and not window[0] <= pulse[0] <= window[1]:
        ambiguous = True
    return window if valid_window else None, pulse, ambiguous


def group_conflicts(signals: dict[str, Channel | None], examples: int) -> dict:
    """Retain observed half-duplex/containment contradictions, including boundaries."""
    conflicts = {}
    tx, rx, win, pul = (signals[role] for role in ROLES)
    if tx and rx:
        a, b = iter(tx.intervals(False)), iter(rx.intervals(False))
        x, y = next(a, None), next(b, None)
        item = {"count": 0, "samples": 0, "examples": []}
        while x is not None and y is not None:
            left, right = max(x[0], y[0]), min(x[1], y[1])
            if left < right:
                item["count"] += 1
                item["samples"] += right - left
                if len(item["examples"]) < examples:
                    item["examples"].append({"start_sample": left, "end_sample": right})
            if x[1] <= y[1]:
                x = next(a, None)
            else:
                y = next(b, None)
        if item["count"]:
            conflicts["tx_rx_overlap"] = item
    for name, outer, inner, rising_only in (("windows_outside_rx", rx, win, False),
                                            ("markers_outside_rx", rx, pul, True),
                                            ("markers_outside_window", win, pul, True)):
        if outer is None or inner is None:
            continue
        stream = iter(outer.intervals(False))
        current = next(stream, None)
        item = {"count": 0, "examples": []}
        for left, right, flags in inner.intervals(False):
            if rising_only and not flags & 1:
                continue
            while current is not None and current[1] < left:
                current = next(stream, None)
            contained = current and current[0] <= left and (left if rising_only else right) <= current[1]
            if not contained:
                item["count"] += 1
                if len(item["examples"]) < examples:
                    item["examples"].append({"start_sample": left, "end_sample": right})
        if item["count"]:
            conflicts[name] = item
    return conflicts


def analyze_device(device: dict, channels: dict[int, Channel], rate: float, start: int, end: int, examples: int, budget: Budget) -> None:
    """Measure observed intervals and conservative GPIO lifecycle candidates."""
    signals = {role: channels.get(item["channel"]) for role, item in device["signals"].items()}
    counts = dict.fromkeys(("tx", "rx", "sync_observed", "no_sync_observed", "timeout_candidate", "ambiguous_rx", "boundary"), 0)
    metrics = {key: Stats() for key in ("tx_width", "rx_width", "rx_to_window", "window_to_sync", "rx_to_sync", "sync_to_rx_end",
                                      "sync_window_width", "sync_to_window_end", "post_window_rx", "rx_to_next_tx", "tx_to_next_rx")}
    conflicts = group_conflicts(signals, examples)
    device["evidence"]["conflicts"] = conflicts
    records, phases = [], []
    warnings = [f"{name}: {item['count']} observed contradictions; mapping was not changed" for name, item in conflicts.items()]
    if device["evidence"].get("support") == "single_cycle":
        warnings.append("single_cycle: role candidates rely on one complete cycle; repetition has not been verified")
    win, marker = Cursor(signals["SYNC_WIN"]), Cursor(signals["SYNC_PUL"])
    streams = []
    for role in ("TXEN", "RXEN"):
        if signals[role]:
            streams.append(interval_events(signals[role], role))
    run_sync = run_timeout = 0
    connected = disconnected = had_search = False
    last_end, previous = start, None
    def phase(state: str, at: int, evidence: dict) -> None:
        if phases and phases[-1]["state"] == state:
            return
        if phases:
            phases[-1]["end_sample"] = at
        phases.append({"state": state, "start_sample": at, "end_sample": end, "evidence": evidence})
        require(len(phases) * 256 <= budget.args.max_result_bytes, "Phase list exceeds result budget", "RESULT_LIMIT")
    phase("observing", start, {"meaning": "GPIO observations, not protocol state"})
    for left, right, flags, role in heapq.merge(*streams):
        budget.check()
        last_end = max(last_end, right)
        record = {"kind": "tx" if role == "TXEN" else "rx", "start_sample": left, "end_sample": right,
                  "duration_samples": right - left, "complete": flags == 3}
        if flags != 3:
            counts["boundary"] += 1
            record["classification"] = "boundary"
        else:
            counts[record["kind"]] += 1
            metrics[f"{record['kind']}_width"].add(right - left)
            if previous and previous[2] != role and left >= previous[1]:
                metrics["rx_to_next_tx" if role == "TXEN" else "tx_to_next_rx"].add(left - previous[1])
            previous = (left, right, role)
            if role == "RXEN":
                window, pulse, ambiguous = rx_context(left, right, win, marker)
                if window and not ambiguous:
                    metrics["rx_to_window"].add(window[0] - left)
                    metrics["sync_window_width"].add(window[1] - window[0])
                    metrics["post_window_rx"].add(right - window[1])
                    record["window_start_sample"], record["window_end_sample"] = window[:2]
                if ambiguous:
                    counts["ambiguous_rx"] += 1
                    record["classification"] = "ambiguous_rx"
                    run_sync = run_timeout = 0
                elif pulse:
                    counts["sync_observed"] += 1
                    metrics["rx_to_sync"].add(pulse[0] - left)
                    metrics["sync_to_rx_end"].add(right - pulse[0])
                    if window:
                        metrics["window_to_sync"].add(pulse[0] - window[0])
                        metrics["sync_to_window_end"].add(window[1] - pulse[0])
                    record.update(classification="sync_observed", sync_sample=pulse[0])
                    run_sync, run_timeout = run_sync + 1, 0
                    if run_sync == MIN_REPEATS:
                        state = "reconnected_candidate" if disconnected else "connection_established_candidate" if had_search and not connected else "exchanging"
                        phase(state, right, {"consecutive_sync_rx": run_sync, "protocol_state_unverified": True})
                        connected, disconnected = True, False
                else:
                    run_sync = 0
                    record["classification"] = "sync_unknown" if signals["SYNC_PUL"] is None else "no_sync_observed"
                    if signals["SYNC_PUL"] is not None:
                        counts["no_sync_observed"] += 1
                    timeout = signals["SYNC_PUL"] is not None and window is not None and right - window[1] <= 1
                    run_timeout = run_timeout + 1 if timeout else 0
                    if timeout:
                        counts["timeout_candidate"] += 1
                        record["classification"] = "timeout_candidate"
                    if run_timeout == MIN_REPEATS:
                        phase("disconnected_candidate" if connected else "establishing_candidate", right,
                              {"consecutive_timeout_candidates": run_timeout, "protocol_state_unverified": True})
                        disconnected = connected
                        had_search = True
        if len(records) < examples:
            records.append(record)
    if last_end < end:
        phase("observed_inactivity", last_end, {"meaning": "No further observed TX/RX activity; not proof of disconnection"})
    if counts["ambiguous_rx"]:
        warnings.append(f"ambiguous_rx: {counts['ambiguous_rx']} RX intervals have non-unique or inconsistent window/marker associations")
    device["transactions"] = {"count": counts["tx"] + counts["rx"] + counts["boundary"], "counts": counts,
                              "examples": records, "examples_truncated": sum(counts[key] for key in ("tx", "rx", "boundary")) > len(records),
                              "metrics": {name: stats.result(rate) for name, stats in metrics.items()}}
    device["phases"], device["warnings"] = phases, warnings


def interval_events(channel: Channel, role: str):
    for left, right, flags in channel.intervals(False):
        yield left, right, flags, role


def peer_links(devices: list[dict], channels: dict[int, Channel], rate: float, examples: int) -> list[dict]:
    """Associate sync observations with unique peer TX intervals, not packet identities."""
    links = []
    for receiver in devices:
        rx = channels.get(receiver["signals"]["RXEN"]["channel"])
        pul = channels.get(receiver["signals"]["SYNC_PUL"]["channel"])
        if rx is None or pul is None:
            continue
        win = channels.get(receiver["signals"]["SYNC_WIN"]["channel"])
        peers = [device for device in devices if device is not receiver]
        accumulators = {}
        cursors = {}
        for peer in peers:
            tx = channels.get(peer["signals"]["TXEN"]["channel"])
            if tx is None:
                continue
            cursors[peer["id"]] = Cursor(tx)
            accumulators[peer["id"]] = {"tx_device": peer["id"], "rx_device": receiver["id"],
                                         "matches": 0, "ambiguous_matches": 0, "unmatched_sync": 0,
                                         "examples": [], "classification": "timing_candidate", "stats": Stats()}
        windows, pulses = Cursor(win), Cursor(pul)
        for left, right, _ in rx.intervals():
            _, pulse, ambiguous = rx_context(left, right, windows, pulses)
            if ambiguous:
                for result in accumulators.values():
                    result["ambiguous_matches"] += 1
                continue
            if pulse is None:
                continue
            matches = []
            for peer_id, cursor in cursors.items():
                while cursor.current is not None and cursor.current[1] <= pulse[0]:
                    cursor.current = next(cursor.stream, None)
                interval = cursor.current
                if interval and interval[2] == 3 and interval[0] <= pulse[0] < interval[1]:
                    matches.append((peer_id, interval[0]))
            for peer_id, result in accumulators.items():
                matching = next((item for item in matches if item[0] == peer_id), None)
                if matching is None:
                    result["unmatched_sync"] += 1
                elif len(matches) > 1:
                    result["ambiguous_matches"] += 1
                else:
                    result["matches"] += 1
                    result["stats"].add(pulse[0] - matching[1])
                    if len(result["examples"]) < examples:
                        result["examples"].append({"tx_start_sample": matching[1], "rx_start_sample": left, "sync_sample": pulse[0]})
        for result in accumulators.values():
            result["metrics"] = {"peer_tx_to_sync": result.pop("stats").result(rate)}
            result["examples_truncated"] = result["matches"] > len(result["examples"])
            links.append(result)
    return links


def publish(path: Path, payload: dict, budget: Budget) -> None:
    """Atomically create a complete JSON result, never overwriting an existing target."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".debugio-", suffix=".part", delete=False) as stream:
            temporary = Path(stream.name)
            size = 0
            for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).iterencode(payload):
                budget.check()
                size += len(chunk.encode("utf-8"))
                if size > budget.args.max_result_bytes:
                    raise AnalysisError("RESULT_LIMIT", "Result exceeds output budget; reduce window or examples", "output")
                stream.write(chunk)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError as error:
            raise AnalysisError("OUTPUT_EXISTS", f"Output already exists: {path}", "output") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise AnalysisError("ARGUMENT_ERROR", message, "arguments")


def main(argv: list[str] | None = None) -> int:
    """Run one offline analysis; stdout is one compact JSON success/error object."""
    try:
        parser = Parser(description=__doc__)
        commands = parser.add_subparsers(dest="command", required=True)
        analyze = commands.add_parser("analyze")
        analyze.add_argument("--waveform-result", required=True)
        analyze.add_argument("--output", required=True)
        analyze.add_argument("--mapping")
        for name, default, kind in (("max-seconds", 120, float), ("max-events", 10_000_000, int),
                                    ("max-input-bytes", 1 << 30, int), ("max-temp-bytes", 256 << 20, int),
                                    ("max-result-bytes", 8 << 20, int), ("examples", 20, int)):
            analyze.add_argument(f"--{name}", type=kind, default=default)
        args = parser.parse_args(argv)
        for key, value in vars(args).items():
            if key.startswith("max_") or key == "examples":
                require(math.isfinite(value) and value > 0, f"{key} must be positive and finite", "ARGUMENT_ERROR")
        require(args.examples <= 1000, "examples must not exceed 1000", "ARGUMENT_ERROR")
        target = Path(args.output).absolute()
        if os.path.lexists(target):
            raise AnalysisError("OUTPUT_EXISTS", f"Output already exists: {target}", "output")
        budget = Budget(args)
        with tempfile.TemporaryDirectory(prefix="debugio-") as directory:
            manifest_path, manifest, channels, rate, start, end, count = load_artifacts(args, Path(directory), budget)
            mapped = load_mapping(args.mapping, channels)
            relations = Relations(channels, rate)
            devices, candidates = infer(channels, mapped, relations)
            for device in devices:
                analyze_device(device, channels, rate, start, end, args.examples, budget)
            used = {signal["channel"] for device in devices for signal in device["signals"].values() if signal["channel"] is not None}
            payload = {"schema_version": 1, "status": "success",
                       "interpretation_status": "pending_user_confirmation",
                       "hardware_timing_validation": "not_performed",
                       "source": {"waveform_result": str(manifest_path), "event_sha256": manifest["event_detail"]["sha256"], "samplerate_hz": rate,
                                  "waveform_source": manifest["source"], "validation": manifest.get("validation", {})},
                       "coverage": {"start_sample": start, "end_sample": end, "complete": True, "events": count},
                       "parameters": {"ruleset_version": RULESET_VERSION, "active_level": 1, "max_devices": 2,
                                      "minimum_nesting_repeats": 2, "minimum_complete_triple_repeats": 1,
                                      "match_ratio": MATCH_RATIO, "sync_end_tolerance_samples": relations.sync_end_tolerance,
                                      "sync_end_tolerance_seconds": SYNC_END_SECONDS,
                                      "sync_width_limit_samples": relations.pulse_width_limit,
                                      "sync_width_limit_seconds": SYNC_WIDTH_SECONDS,
                                      "stable_preparation_spread_samples": 2, "complete_receive_triples_first": True,
                                      "lifecycle_consecutive_rx": MIN_REPEATS, "near_best_score_delta": 0.25,
                                      "scores_are_probabilities": False},
                       "channels": [channels[key].facts(rate) for key in sorted(channels)],
                       "devices": devices, "candidates": candidates,
                       "peer_links": peer_links(devices, channels, rate, args.examples),
                       "unassigned_channels": sorted(set(channels) - used),
                       "warnings": [*manifest.get("warnings", []), "GPIO-only inference cannot establish CRC, ACK, packet identity or protocol connection state.",
                                    "not_observed does not imply physical absence; silence is not disconnection."]}
            publish(target, payload, budget)
        print(json.dumps({"schema_version": 1, "status": "success", "result_file": str(target),
                          "interpretation_status": "pending_user_confirmation",
                          "hardware_timing_validation": "not_performed",
                          "devices": len(devices), "candidates": len(candidates), "events": count}, ensure_ascii=False))
        return 0
    except AnalysisError as error:
        result = {"code": error.code, "stage": error.stage, "message": str(error)}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as error:
        result = {"code": "INVALID_INPUT" if not isinstance(error, OSError) else "IO_ERROR", "stage": "analysis", "message": str(error)[:1000]}
    except KeyboardInterrupt:
        result = {"code": "CANCELLED", "stage": "analysis", "message": "Analysis interrupted; no partial result published"}
    print(json.dumps({"schema_version": 1, "status": "error", "error": result}, ensure_ascii=False))
    return 2


if __name__ == "__main__":
    sys.exit(main())
