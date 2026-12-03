from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WAVEFORM_SCRIPT = ROOT / "skills/logic-analyzer/scripts/waveform_tool.py"
DEBUGIO_SCRIPT = ROOT / "skills/smartrf-debugio/scripts/debugio_tool.py"
sys.path.insert(0, str(WAVEFORM_SCRIPT.parent))

from waveform_core.measurements import ChannelMeasurement


def repeated(interval: tuple[int, int], count: int = 3) -> list[tuple[int, int]]:
    return [(interval[0] + 500 * i, interval[1] + 500 * i) for i in range(count)]


def single_device() -> dict[int, list[tuple[int, int]]]:
    return {
        0: repeated((100, 180)),
        1: repeated((300, 480)),
        2: repeated((320, 361)),
        3: repeated((360, 361)),
    }


def two_devices() -> dict[int, list[tuple[int, int]]]:
    return {
        0: repeated((100, 180)), 1: repeated((240, 340)),
        2: repeated((245, 261)), 3: repeated((260, 261)),
        4: repeated((250, 330)), 5: repeated((90, 190)),
        6: repeated((95, 111)), 7: repeated((110, 111)),
    }


def device_mapping(**signals) -> dict:
    return {"devices": [{"id": "A", "signals": signals}]}


def lifecycle_intervals() -> dict[int, list[tuple[int, int]]]:
    intervals = {1: [], 2: [], 3: []}
    for index in range(12):
        begin = 100 + 500 * index
        synced = index in (3, 4, 5, 9, 10, 11)
        intervals[1].append((begin, begin + 200))
        intervals[2].append((begin + 20, begin + 60 if synced else begin + 200))
        if synced:
            intervals[3].append((begin + 59, begin + 60))
    return intervals


def write_fixture(
    directory: Path,
    intervals: dict[int, list[tuple[int, int]]],
    *,
    order: str = "channel",
    start: int = 0,
    end: int = 1600,
    stem: str = "waveform",
    rate: int = 25_000_000,
) -> tuple[Path, dict, list[dict]]:
    """Build the real logic-analyzer result contract from explicit sample intervals."""
    events: list[dict] = []
    measurements = []
    for channel, ranges in sorted(intervals.items()):
        initial = int(any(left <= start < right for left, right in ranges))
        transitions = sorted(
            (sample, level)
            for left, right in ranges
            for sample, level in ((left, 1), (right, 0))
            if start <= sample < end
        )
        measurement = ChannelMeasurement(channel, f"D{channel}", rate, start, end, initial, 4, events.append)
        measurement.consume(transitions)
        measurements.append(measurement.result())
    if order == "time":
        events.sort(key=lambda event: (event["sample"], event["channel"]))
    event_path = directory / f"{stem}.jsonl"
    payload = {
        "schema_version": 1,
        "status": "success",
        "source": {
            "path": str(directory / "capture.dsl"),
            "format": "dsview-dsl",
            "samplerate_hz": rate,
            "sample_count": end,
            "channels": [{"physical_id": channel, "name": f"D{channel}"} for channel in sorted(intervals)],
        },
        "validation": {"local_preflight": "success", "gx_inspect": {"status": "success"}, "gx_validate": {"status": "success"}},
        "request": {"channels": "all", "window": {"start_sample": start, "end_sample": end}, "events_output": str(event_path)},
        "measurements": measurements,
        "warnings": [],
    }
    manifest = directory / f"{stem}.json"
    save_events(manifest, payload, events)
    return manifest, payload, events


def save_events(manifest: Path, payload: dict, events: list[dict]) -> None:
    data = "".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events).encode()
    event_path = Path(payload["request"]["events_output"])
    event_path.write_bytes(data)
    payload["event_detail"] = {
        "file": str(event_path), "count": len(events), "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    manifest.write_text(json.dumps(payload), encoding="utf-8")


class DebugioTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def invoke(self, manifest: Path, *, mapping: dict | None = None, extra: tuple[str, ...] = (), output: str = "debugio.json") -> tuple[subprocess.CompletedProcess, Path]:
        target = self.directory / output
        command = [sys.executable, str(DEBUGIO_SCRIPT), "analyze", "--waveform-result", str(manifest), "--output", str(target)]
        if mapping is not None:
            mapping_path = self.directory / "mapping.json"
            mapping_path.write_text(json.dumps(mapping), encoding="utf-8")
            command.extend(["--mapping", str(mapping_path)])
        command.extend(extra)
        return subprocess.run(command, capture_output=True, text=True, timeout=20), target

    def success(self, manifest: Path, **kwargs) -> dict:
        result, target = self.invoke(manifest, **kwargs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "success")
        self.assertTrue(target.is_file())
        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "success")
        self.assertTrue(payload["coverage"]["complete"])
        return payload

    def failure(self, manifest: Path, **kwargs) -> dict:
        result, target = self.invoke(manifest, **kwargs)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(target.exists())
        self.assertTrue(result.stdout, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "error")
        self.assertTrue(payload["error"]["code"])
        self.assertNotIn("Traceback", result.stderr)
        return payload

    def test_infers_single_device_signal_roles(self) -> None:
        manifest, _, _ = write_fixture(self.directory, single_device())
        result = self.success(manifest)
        self.assertEqual(len(result["devices"]), 1)
        signals = result["devices"][0]["signals"]
        self.assertEqual({role: item["channel"] for role, item in signals.items()}, {"TXEN": 0, "RXEN": 1, "SYNC_WIN": 2, "SYNC_PUL": 3})
        self.assertEqual(result["devices"][0]["transactions"]["counts"]["sync_observed"], 3)
        self.assertEqual(result["coverage"]["events"], 24)
        self.assertEqual(result["coverage"]["start_sample"], 0)
        self.assertEqual(result["coverage"]["end_sample"], 1600)

    def test_success_never_confirms_interpretation_or_hardware_timing(self) -> None:
        cases = (
            (single_device(), None),
            (single_device(), device_mapping(TXEN=0, RXEN=1, SYNC_WIN=2, SYNC_PUL=3)),
            ({0: repeated((100, 180)), 1: repeated((300, 480))}, None),
            ({0: [], 1: []}, None),
        )
        for index, (intervals, mapping) in enumerate(cases):
            with self.subTest(case=index):
                manifest, _, _ = write_fixture(self.directory, intervals, stem=f"confirmation-{index}")
                process, target = self.invoke(manifest, mapping=mapping, output=f"confirmation-result-{index}.json")
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                for result in (json.loads(process.stdout), json.loads(target.read_text())):
                    self.assertEqual(result.get("interpretation_status"), "pending_user_confirmation")
                    self.assertEqual(result.get("hardware_timing_validation"), "not_performed")

    def test_reviewed_real_roles_without_mapping_or_channel_name_hints(self) -> None:
        """Catch narrow-pulse misses, split devices, false TXs and single-cycle rejection."""
        def check_roles(result, expected, case_number, restore_id):
            actual = {tuple(sorted((role, restore_id(signal["channel"])) for role, signal in device["signals"].items()
                                   if signal["channel"] is not None)) for device in result["devices"]}
            if case_number in (9, 14):
                # These clips need configuration or external evidence to resolve RX/TX symmetry.
                # Matching preparation delays across devices are not that evidence.
                candidates = [{tuple(sorted((role, restore_id(channel)) for role, channel in device["signals"].items()
                                            if channel is not None)) for device in candidate["devices"]}
                              for candidate in result["candidates"]]
                self.assertIn(expected, candidates)
                self.assertGreater(len(candidates), 1)
                self.assertTrue(any(signal["status"] == "ambiguous" for device in result["devices"]
                                    for signal in device["signals"].values()))
                self.assertTrue(all(any(set(group) <= set(truth) for truth in expected) for group in actual))
            else:
                self.assertEqual(actual, expected)

        cases = json.loads((Path(__file__).with_name("debugio_review_cases.json")).read_text())["cases"]
        for case in cases:
            with self.subTest(case=case["case"]):
                intervals = {}
                for channel in case["channels"]:
                    ranges = []
                    begin = case["start"] - 1 if channel["initial_level"] else None
                    for sample, level in channel["transitions"]:
                        if level:
                            begin = sample
                        elif begin is not None:
                            ranges.append((begin, sample))
                            begin = None
                    if begin is not None:
                        ranges.append((begin, case["end"] + 1))
                    intervals[channel["id"]] = ranges
                manifest, _, _ = write_fixture(self.directory, intervals, start=case["start"], end=case["end"],
                                                rate=case["rate"], stem=f"review-{case['case']}")
                result = self.success(manifest, output=f"review-result-{case['case']}.json")
                if not case["observable"]:
                    self.assertEqual(result["devices"], [])
                    continue
                if case["case"] in (18, 19):
                    for device in result["devices"]:
                        self.assertEqual(device["evidence"]["support"], "single_cycle")
                        self.assertTrue(any("single_cycle" in warning for warning in device["warnings"]))
                expected = {tuple(sorted((role, int(ch)) for ch, (role, group) in case["human_roles"].items() if group == name))
                            for name in {label[1] for label in case["human_roles"].values()}}
                check_roles(result, expected, case["case"], lambda channel: channel)
                # The same measured edges must work with arbitrary physical IDs.
                renumber = {channel: 15 - channel for channel in intervals}
                manifest, _, _ = write_fixture(self.directory, {renumber[ch]: ranges for ch, ranges in intervals.items()},
                                                start=case["start"], end=case["end"], rate=case["rate"],
                                                stem=f"review-renumbered-{case['case']}")
                result = self.success(manifest, output=f"renumbered-result-{case['case']}.json")
                check_roles(result, expected, case["case"], lambda channel: 15 - channel)

    def test_sync_marker_width_and_window_end_delay_scale_with_sample_rate(self) -> None:
        for rate in (25_000_000, 50_000_000, 100_000_000):
            scale = rate // 25_000_000
            intervals = {0: repeated((100, 180)), 1: repeated((300, 480)),
                         2: repeated((320, 366)), 3: repeated((360, 362))}
            intervals = {ch: [(left * scale, right * scale) for left, right in ranges]
                         for ch, ranges in intervals.items()}
            with self.subTest(rate=rate):
                manifest, _, _ = write_fixture(self.directory, intervals, rate=rate, end=1600 * scale, stem=f"rate-{rate}")
                result = self.success(manifest, output=f"rate-result-{rate}.json")
                signals = result["devices"][0]["signals"]
                self.assertEqual({role: signal["channel"] for role, signal in signals.items()},
                                 {"TXEN": 0, "RXEN": 1, "SYNC_WIN": 2, "SYNC_PUL": 3})

    def test_long_pulse_at_window_end_does_not_become_sync_marker(self) -> None:
        intervals = single_device()
        intervals[3] = repeated((350, 361))
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest)
        for device in result["devices"]:
            self.assertIsNone(device["signals"]["SYNC_PUL"]["channel"])

    def test_single_nested_pair_without_marker_does_not_establish_roles(self) -> None:
        manifest, _, _ = write_fixture(self.directory, {1: [(300, 480)], 2: [(320, 361)]})
        self.assertEqual(self.success(manifest)["devices"], [])

    def test_varying_receive_preparation_is_not_rejected(self) -> None:
        intervals = single_device()
        intervals[2] = [(320 + 504 * i, 361 + 500 * i) for i in range(3)]
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest)
        self.assertEqual(len(result["devices"]), 1)
        self.assertFalse(result["devices"][0]["evidence"]["stable_preparation"])
        self.assertEqual(result["devices"][0]["signals"]["RXEN"]["channel"], 1)

    def test_devices_with_different_preparation_delays_remain_supported(self) -> None:
        intervals = two_devices()
        intervals[6] = repeated((99, 111))
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest)
        actual = {tuple(device["signals"][role]["channel"] for role in ("TXEN", "RXEN", "SYNC_WIN", "SYNC_PUL"))
                  for device in result["devices"]}
        self.assertEqual(actual, {(0, 1, 2, 3), (4, 5, 6, 7)})

    def test_peer_tx_and_rx_nesting_with_equal_support_remains_ambiguous(self) -> None:
        intervals = two_devices()
        intervals[6] = repeated((101, 111))
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest)
        candidates = [{tuple(device["signals"][role] for role in ("TXEN", "RXEN", "SYNC_WIN", "SYNC_PUL"))
                       for device in candidate["devices"]} for candidate in result["candidates"]]
        self.assertIn({(0, 1, 2, 3), (4, 5, 6, 7)}, candidates)
        self.assertIn({(4, 0, 6, 7), (5, 1, 2, 3)}, candidates)
        for device in result["devices"]:
            self.assertIsNone(device["signals"]["TXEN"]["channel"])
            self.assertEqual(device["signals"]["TXEN"]["status"], "ambiguous")

    def test_matching_peer_rampup_does_not_resolve_competing_receivers(self) -> None:
        """A false receiver with a matching delay must not outrank an equally supported pair."""
        intervals = two_devices()
        intervals[6] = repeated((105, 111))
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest)
        candidates = [{tuple(device["signals"][role] for role in ("TXEN", "RXEN", "SYNC_WIN", "SYNC_PUL"))
                       for device in candidate["devices"]} for candidate in result["candidates"]]
        self.assertIn({(0, 1, 2, 3), (4, 5, 6, 7)}, candidates)
        self.assertIn({(4, 0, 6, 7), (5, 1, 2, 3)}, candidates)
        for device in result["devices"]:
            self.assertIsNone(device["signals"]["TXEN"]["channel"])
            self.assertEqual(device["signals"]["TXEN"]["status"], "ambiguous")

    def test_duplicate_marker_channels_remain_ambiguous(self) -> None:
        intervals = single_device()
        intervals[8] = intervals[3]
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest)
        marker = result["devices"][0]["signals"]["SYNC_PUL"]
        self.assertIsNone(marker["channel"])
        self.assertEqual(marker["status"], "ambiguous")
        self.assertEqual(marker["candidates"], [3, 8])

    def test_markers_in_one_window_do_not_prove_repeated_receive_triples(self) -> None:
        intervals = {1: [(300, 480), (800, 980)], 2: [(320, 361), (820, 861)],
                     3: [(355, 356), (360, 361)]}
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest)
        for candidate in result["candidates"]:
            for device in candidate["devices"]:
                self.assertNotEqual(tuple(device["signals"][role] for role in ("RXEN", "SYNC_WIN", "SYNC_PUL")),
                                    (1, 2, 3))

    def test_marker_in_window_outside_rx_does_not_establish_a_triple(self) -> None:
        intervals = {1: repeated((100, 300), 5), 2: repeated((120, 160), 4) + [(2450, 2490)],
                     3: [(2489, 2490)]}
        manifest, _, _ = write_fixture(self.directory, intervals, end=2600)
        result = self.success(manifest)
        for device in result["devices"]:
            self.assertIsNone(device["signals"]["SYNC_PUL"]["channel"])

    def test_sync_coverage_counts_distinct_unambiguous_receive_cycles(self) -> None:
        intervals = {1: repeated((300, 480), 10), 2: repeated((320, 361), 10),
                     3: [(355, 356)] + repeated((360, 361), 10)}
        manifest, _, _ = write_fixture(self.directory, intervals, end=5100)
        result = self.success(manifest)
        device = next(device for device in result["devices"] if device["signals"]["SYNC_PUL"]["channel"] == 3)
        self.assertEqual(device["evidence"].get("complete_sync_cycles"), 9)
        self.assertAlmostEqual(device["evidence"]["window_sync_ratio"], 0.9)
        self.assertAlmostEqual(device["evidence"]["marker_ratio"], 9 / 11)
        self.assertEqual(device["transactions"]["counts"]["ambiguous_rx"], 1)
        self.assertEqual(device["transactions"]["counts"]["sync_observed"], 9)

    def test_corrupt_hash_fails_without_publishing_result(self) -> None:
        manifest, payload, _ = write_fixture(self.directory, single_device())
        payload["event_detail"]["sha256"] = "0" * 64
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        self.failure(manifest)

    def test_existing_output_is_preserved(self) -> None:
        manifest, _, _ = write_fixture(self.directory, single_device())
        output = self.directory / "debugio.json"
        output.write_text("existing user result", encoding="utf-8")
        result, _ = self.invoke(manifest)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(output.read_text(encoding="utf-8"), "existing user result")
        self.assertTrue(result.stdout, result.stderr)
        self.assertEqual(json.loads(result.stdout)["error"]["code"], "OUTPUT_EXISTS")

    def test_device_groups_survive_channel_renumbering(self) -> None:
        permutations = [dict(zip(range(8), range(8))), {0: 7, 1: 1, 2: 6, 3: 4, 4: 0, 5: 5, 6: 2, 7: 3}]
        for index, renumber in enumerate(permutations):
            with self.subTest(renumber=renumber):
                inputs = {renumber[channel]: ranges for channel, ranges in two_devices().items()}
                manifest, _, _ = write_fixture(self.directory, inputs, stem=f"dual-{index}")
                result = self.success(manifest, output=f"dual-result-{index}.json")
                roles = ("TXEN", "RXEN", "SYNC_WIN", "SYNC_PUL")
                actual = {tuple(device["signals"][role]["channel"] for role in roles) for device in result["devices"]}
                self.assertEqual(actual, {tuple(renumber[channel] for channel in range(4)), tuple(renumber[channel] for channel in range(4, 8))})
                for device in result["devices"]:
                    self.assertEqual(device["transactions"]["counts"]["tx"], 3)
                    self.assertEqual(device["transactions"]["counts"]["rx"], 3)
                    self.assertEqual(device["transactions"]["counts"]["sync_observed"], 3)

    def test_channel_wise_and_interleaved_events_have_same_analysis(self) -> None:
        first, _, _ = write_fixture(self.directory, two_devices(), order="channel", stem="channel")
        second, _, _ = write_fixture(self.directory, two_devices(), order="time", stem="time")
        channel_result = self.success(first, output="channel-result.json")
        time_result = self.success(second, output="time-result.json")
        self.assertEqual(channel_result["devices"], time_result["devices"])
        self.assertEqual(channel_result["candidates"], time_result["candidates"])

    def test_same_sample_window_fall_does_not_lose_sync_pulse(self) -> None:
        intervals = single_device()
        intervals[2] = repeated((320, 360))
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest, mapping=device_mapping(TXEN=0, RXEN=1, SYNC_WIN=2, SYNC_PUL=3))
        counts = result["devices"][0]["transactions"]["counts"]
        self.assertEqual(counts["sync_observed"], 3)
        self.assertEqual(counts["no_sync_observed"], 0)

    def test_unrelated_toggles_are_not_assigned_to_device(self) -> None:
        intervals = single_device()
        intervals[8] = [(10, 150), (165, 390), (405, 700), (710, 880), (910, 1130), (1160, 1480), (1490, 1530)]
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest)
        self.assertEqual(len(result["devices"]), 1)
        self.assertEqual({role: signal["channel"] for role, signal in result["devices"][0]["signals"].items()}, {"TXEN": 0, "RXEN": 1, "SYNC_WIN": 2, "SYNC_PUL": 3})

    def test_explicitly_uncaptured_pulse_is_not_reported_as_timeout(self) -> None:
        intervals = single_device()
        del intervals[3]
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest, mapping=device_mapping(TXEN=0, RXEN=1, SYNC_WIN=2, SYNC_PUL=None))
        device = result["devices"][0]
        self.assertEqual(device["signals"]["SYNC_PUL"]["status"], "not_captured")
        self.assertEqual(device["transactions"]["counts"]["sync_observed"], 0)
        self.assertEqual(device["transactions"]["counts"]["timeout_candidate"], 0)

    def test_partial_mapping_retains_known_role_and_infers_sync_group(self) -> None:
        manifest, _, _ = write_fixture(self.directory, single_device())
        result = self.success(manifest, mapping=device_mapping(RXEN=1))
        device = result["devices"][0]
        self.assertEqual(device["signals"]["RXEN"]["channel"], 1)
        self.assertEqual(device["signals"]["RXEN"]["status"], "confirmed")
        self.assertEqual(device["signals"]["SYNC_WIN"]["channel"], 2)
        self.assertEqual(device["signals"]["SYNC_PUL"]["channel"], 3)

    def test_partial_mapping_with_missing_pulse_still_identifies_window(self) -> None:
        intervals = single_device()
        del intervals[3]
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest, mapping=device_mapping(RXEN=1))
        signals = result["devices"][0]["signals"]
        self.assertEqual(signals["RXEN"]["channel"], 1)
        self.assertEqual(signals["SYNC_WIN"]["channel"], 2)
        self.assertIsNone(signals["SYNC_PUL"]["channel"])
        self.assertEqual(signals["SYNC_PUL"]["status"], "not_observed")

    def test_all_low_does_not_invent_device_or_missing_signals(self) -> None:
        manifest, _, _ = write_fixture(self.directory, {0: [], 1: [], 2: [], 3: []})
        result = self.success(manifest)
        self.assertEqual(result["devices"], [])
        self.assertEqual(len(result["channels"]), 4)

    def test_known_static_signal_is_inactive_not_uncaptured(self) -> None:
        manifest, _, _ = write_fixture(self.directory, {0: []})
        result = self.success(manifest, mapping=device_mapping(TXEN=0))
        signal = result["devices"][0]["signals"]["TXEN"]
        self.assertEqual(signal["channel"], 0)
        self.assertEqual(signal["status"], "inactive")

    def test_symmetric_tx_rx_is_left_ambiguous(self) -> None:
        manifest, _, _ = write_fixture(self.directory, {0: repeated((100, 180)), 1: repeated((300, 380))})
        result = self.success(manifest)
        self.assertTrue(result["candidates"])
        for device in result["devices"]:
            for role in ("TXEN", "RXEN"):
                self.assertIn(device["signals"][role]["status"], ("ambiguous", "not_observed"))

    def test_truncated_intervals_are_counted_as_boundaries(self) -> None:
        manifest, _, _ = write_fixture(self.directory, {0: [(10, 100), (200, 300), (400, 550)]}, start=50, end=500)
        result = self.success(manifest, mapping=device_mapping(TXEN=0))
        counts = result["devices"][0]["transactions"]["counts"]
        self.assertEqual(counts["boundary"], 2)
        self.assertEqual(counts["tx"], 1)

    def test_rising_edge_at_window_start_is_a_complete_tx(self) -> None:
        for initial_level in (0, 1):
            with self.subTest(initial_level=initial_level):
                manifest, payload, _ = write_fixture(self.directory, {0: [(100, 180)]}, start=100, end=300, stem=f"boundary-{initial_level}")
                payload["measurements"][0]["initial_level"] = initial_level
                manifest.write_text(json.dumps(payload), encoding="utf-8")
                result = self.success(manifest, mapping=device_mapping(TXEN=0), output=f"boundary-result-{initial_level}.json")
                counts = result["devices"][0]["transactions"]["counts"]
                self.assertEqual(counts["tx"], 1)
                self.assertEqual(counts["boundary"], 0)

    def test_static_high_is_boundary_not_complete_tx(self) -> None:
        manifest, _, _ = write_fixture(self.directory, {0: [(-1, 2000)]})
        result = self.success(manifest, mapping=device_mapping(TXEN=0))
        counts = result["devices"][0]["transactions"]["counts"]
        self.assertEqual(counts["tx"], 0)
        self.assertEqual(counts["boundary"], 1)
        self.assertEqual(result["channels"][0]["high_ratio"], 1)

    def test_identical_rx_and_window_are_not_assigned_distinct_roles(self) -> None:
        intervals = single_device()
        intervals[2] = list(intervals[1])
        intervals[3] = repeated((479, 480))
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest)
        for device in result["devices"]:
            pair = {device["signals"][role]["channel"] for role in ("RXEN", "SYNC_WIN")}
            self.assertNotEqual(pair, {1, 2})

    def test_conflicting_explicit_tx_rx_mapping_reports_warning(self) -> None:
        manifest, _, _ = write_fixture(self.directory, {0: repeated((100, 250)), 1: repeated((200, 350))})
        result = self.success(manifest, mapping=device_mapping(TXEN=0, RXEN=1))
        device = result["devices"][0]
        self.assertEqual(device["signals"]["TXEN"]["channel"], 0)
        self.assertEqual(device["signals"]["RXEN"]["channel"], 1)
        self.assertTrue(device["warnings"])

    def test_boundary_overlap_blocks_inferred_same_device_transmitter(self) -> None:
        intervals = {
            0: [(-10, 400)] + [(600 + 500 * i, 680 + 500 * i) for i in range(4)],
            1: repeated((300, 480), 5), 2: repeated((320, 361), 5),
            3: repeated((360, 361), 5),
        }
        manifest, _, _ = write_fixture(self.directory, intervals, end=2600)
        result = self.success(manifest)
        receiver = next(device for device in result["devices"] if device["signals"]["RXEN"]["channel"] == 1)
        self.assertIsNone(receiver["signals"]["TXEN"]["channel"])
        self.assertIn(0, result["unassigned_channels"])

    def test_fixed_tx_selects_nonoverlapping_receive_group(self) -> None:
        intervals = two_devices()
        del intervals[4]
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest, mapping=device_mapping(TXEN=0))
        mapped = next(device for device in result["devices"] if device["id"] == "A")
        self.assertEqual({role: signal["channel"] for role, signal in mapped["signals"].items()}, {"TXEN": 0, "RXEN": 1, "SYNC_WIN": 2, "SYNC_PUL": 3})

    def test_static_known_device_does_not_make_other_group_falsely_certain(self) -> None:
        intervals = two_devices()
        del intervals[4]
        intervals[0] = []
        manifest, _, _ = write_fixture(self.directory, intervals)
        mapping = {"devices": [{"id": "KnownA", "signals": {"TXEN": 0}}]}
        result = self.success(manifest, mapping=mapping)
        self.assertEqual(len(result["devices"]), 2)
        for device in result["devices"]:
            self.assertEqual(device["signals"]["RXEN"]["status"], "ambiguous")
            self.assertIsNone(device["signals"]["RXEN"]["channel"])
            if device["id"] != "KnownA":
                self.assertNotIn(0, device["signals"]["TXEN"]["candidates"])

    def test_missing_window_does_not_relabel_one_sample_pulse_as_window(self) -> None:
        intervals = single_device()
        del intervals[2]
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest)
        self.assertTrue(any(device["signals"]["RXEN"]["channel"] == 1 for device in result["devices"]))
        for device in result["devices"]:
            for role in ("SYNC_WIN", "SYNC_PUL"):
                signal = device["signals"][role]
                self.assertFalse(signal["channel"] == 3 and signal["status"] == "inferred")

    def test_confirmed_pulse_without_window_keeps_window_unobserved(self) -> None:
        intervals = single_device()
        del intervals[2]
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest, mapping=device_mapping(RXEN=1, SYNC_PUL=3))
        signals = result["devices"][0]["signals"]
        self.assertEqual(signals["RXEN"]["channel"], 1)
        self.assertEqual(signals["SYNC_PUL"]["channel"], 3)
        self.assertEqual(signals["SYNC_PUL"]["status"], "confirmed")
        self.assertIsNone(signals["SYNC_WIN"]["channel"])
        self.assertEqual(signals["SYNC_WIN"]["status"], "not_observed")

    def test_mapped_sync_signals_outside_rx_report_conflict(self) -> None:
        intervals = {
            1: [(100, 200), (500, 600), (900, 1000)],
            2: [(300, 350), (700, 750), (1100, 1150)],
            3: [(340, 341), (740, 741), (1140, 1141)],
        }
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest, mapping=device_mapping(TXEN=None, RXEN=1, SYNC_WIN=2, SYNC_PUL=3))
        device = result["devices"][0]
        self.assertTrue(device["warnings"])
        self.assertTrue(device["evidence"]["conflicts"])
        self.assertEqual(device["transactions"]["counts"]["sync_observed"], 0)

    def test_multiple_windows_in_one_rx_are_ambiguous(self) -> None:
        intervals = {1: repeated((100, 300)), 2: [], 3: repeated((159, 160))}
        for offset in (0, 500, 1000):
            intervals[2].extend(((120 + offset, 160 + offset), (180 + offset, 220 + offset)))
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest, mapping=device_mapping(TXEN=None, RXEN=1, SYNC_WIN=2, SYNC_PUL=3))
        counts = result["devices"][0]["transactions"]["counts"]
        self.assertEqual(counts["ambiguous_rx"], 3)
        self.assertEqual(counts["sync_observed"], 0)

    def test_multiple_pulses_in_one_window_are_ambiguous(self) -> None:
        intervals = {1: repeated((100, 300)), 2: repeated((120, 220)), 3: []}
        for offset in (0, 500, 1000):
            intervals[3].extend(((160 + offset, 161 + offset), (219 + offset, 220 + offset)))
        manifest, _, _ = write_fixture(self.directory, intervals)
        result = self.success(manifest, mapping=device_mapping(TXEN=None, RXEN=1, SYNC_WIN=2, SYNC_PUL=3))
        counts = result["devices"][0]["transactions"]["counts"]
        self.assertEqual(counts["ambiguous_rx"], 3)
        self.assertEqual(counts["sync_observed"], 0)

    def test_complete_transaction_metrics_use_sample_indices(self) -> None:
        manifest, _, _ = write_fixture(self.directory, single_device())
        result = self.success(manifest, mapping=device_mapping(TXEN=0, RXEN=1, SYNC_WIN=2, SYNC_PUL=3))
        metrics = result["devices"][0]["transactions"]["metrics"]
        for metric, samples in (("tx_width", 80), ("rx_width", 180), ("rx_to_sync", 60), ("sync_window_width", 41), ("sync_to_window_end", 1), ("post_window_rx", 119)):
            with self.subTest(metric=metric):
                self.assertEqual(metrics[metric]["count"], 3)
                self.assertEqual(metrics[metric]["min_samples"], samples)
                self.assertEqual(metrics[metric]["max_samples"], samples)
                self.assertEqual(metrics[metric]["mean_samples"], samples)
                self.assertEqual(metrics[metric]["stddev_samples"], 0)
                self.assertAlmostEqual(metrics[metric]["mean_seconds"], samples / 25_000_000)

    def test_repeated_sync_and_timeout_patterns_produce_candidate_lifecycle(self) -> None:
        manifest, _, _ = write_fixture(self.directory, lifecycle_intervals(), end=6200)
        result = self.success(manifest, mapping=device_mapping(TXEN=None, RXEN=1, SYNC_WIN=2, SYNC_PUL=3))
        device = result["devices"][0]
        counts = device["transactions"]["counts"]
        self.assertEqual(counts["rx"], 12)
        self.assertEqual(counts["sync_observed"], 6)
        self.assertEqual(counts["timeout_candidate"], 6)
        states = [phase["state"] for phase in device["phases"]]
        expected = ("establishing_candidate", "connection_established_candidate", "disconnected_candidate", "reconnected_candidate")
        positions = [states.index(state) for state in expected]
        self.assertEqual(positions, sorted(positions))
        for phase in device["phases"]:
            self.assertGreaterEqual(phase["start_sample"], 0)
            self.assertLessEqual(phase["end_sample"], 6200)
            self.assertLessEqual(phase["start_sample"], phase["end_sample"])
            self.assertTrue(phase["evidence"])

    def test_mixed_sync_and_timeout_still_identifies_pulse_automatically(self) -> None:
        manifest, _, _ = write_fixture(self.directory, lifecycle_intervals(), end=6200)
        result = self.success(manifest)
        self.assertEqual(len(result["devices"]), 1)
        device = result["devices"][0]
        self.assertEqual(device["signals"]["SYNC_PUL"]["channel"], 3)
        self.assertEqual(device["transactions"]["counts"]["sync_observed"], 6)
        self.assertEqual(device["transactions"]["counts"]["timeout_candidate"], 6)
        states = [phase["state"] for phase in device["phases"]]
        self.assertIn("connection_established_candidate", states)
        self.assertIn("disconnected_candidate", states)
        self.assertIn("reconnected_candidate", states)

    def test_peer_sync_matches_unique_transmitter_with_sample_latency(self) -> None:
        manifest, _, _ = write_fixture(self.directory, two_devices())
        result = self.success(manifest)
        self.assertEqual(len(result["peer_links"]), 2)
        for link in result["peer_links"]:
            self.assertNotEqual(link["tx_device"], link["rx_device"])
            self.assertEqual(link["matches"], 3)
            self.assertEqual(link["ambiguous_matches"], 0)
            metrics = link["metrics"]["peer_tx_to_sync"]
            self.assertEqual(metrics["count"], 3)
            self.assertEqual(metrics["mean_samples"], 10)
            self.assertEqual(metrics["min_samples"], 10)
            self.assertEqual(metrics["max_samples"], 10)

    def test_upstream_boundary_warning_remains_available(self) -> None:
        manifest, payload, _ = write_fixture(self.directory, single_device())
        warning = "Upstream sample count is rounded; this end boundary is approximate."
        payload["warnings"].append(warning)
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        result = self.success(manifest)
        self.assertTrue(warning in json.dumps(result), "Upstream boundary warning was dropped")

    def test_silence_after_regular_exchange_is_not_claimed_as_disconnect(self) -> None:
        manifest, _, _ = write_fixture(self.directory, single_device(), end=10_000)
        result = self.success(manifest, mapping=device_mapping(TXEN=0, RXEN=1, SYNC_WIN=2, SYNC_PUL=3))
        states = [phase["state"] for phase in result["devices"][0]["phases"]]
        self.assertNotIn("disconnected_candidate", states)
        self.assertNotIn("reconnected_candidate", states)
        self.assertIn("observed_inactivity", states)

    def test_event_count_mismatch_is_rejected(self) -> None:
        manifest, payload, _ = write_fixture(self.directory, single_device())
        payload["event_detail"]["count"] += 1
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        self.failure(manifest)

    def test_summary_without_complete_event_file_is_rejected(self) -> None:
        manifest, payload, _ = write_fixture(self.directory, single_device())
        del payload["event_detail"]
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        self.failure(manifest)

    def test_unknown_result_version_is_rejected(self) -> None:
        manifest, payload, _ = write_fixture(self.directory, single_device())
        payload["schema_version"] = 999
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        self.failure(manifest)

    def test_boolean_result_version_is_not_integer_version_one(self) -> None:
        manifest, payload, _ = write_fixture(self.directory, single_device())
        payload["schema_version"] = True
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        self.failure(manifest)

    def test_malformed_json_fails_without_traceback(self) -> None:
        manifest, _, _ = write_fixture(self.directory, single_device())
        manifest.write_text('{"schema_version":', encoding="utf-8")
        self.failure(manifest)

    def test_nonfinite_samplerate_is_rejected(self) -> None:
        manifest, payload, _ = write_fixture(self.directory, single_device())
        payload["source"]["samplerate_hz"] = float("nan")
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        self.failure(manifest)

    def test_nonfinite_event_number_is_rejected(self) -> None:
        manifest, payload, events = write_fixture(self.directory, single_device())
        events[0]["time_seconds"] = float("nan")
        save_events(manifest, payload, events)
        self.failure(manifest)

    def test_missing_event_level_is_rejected(self) -> None:
        manifest, payload, events = write_fixture(self.directory, single_device())
        del events[0]["new_level"]
        save_events(manifest, payload, events)
        self.failure(manifest)

    def test_fifo_event_source_is_rejected_without_opening(self) -> None:
        manifest, payload, _ = write_fixture(self.directory, single_device())
        fifo = self.directory / "events.fifo"
        os.mkfifo(fifo)
        payload["event_detail"]["file"] = str(fifo)
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        self.failure(manifest)

    def test_overlong_event_line_is_rejected(self) -> None:
        manifest, payload, events = write_fixture(self.directory, single_device())
        events[0]["padding"] = "x" * 65536
        save_events(manifest, payload, events)
        self.failure(manifest)

    def test_rx_only_mapping_does_not_invent_sync_or_timeout(self) -> None:
        manifest, _, _ = write_fixture(self.directory, {1: repeated((300, 480))})
        result = self.success(manifest, mapping=device_mapping(RXEN=1))
        counts = result["devices"][0]["transactions"]["counts"]
        self.assertEqual(counts["rx"], 3)
        self.assertEqual(counts["sync_observed"], 0)
        self.assertEqual(counts["timeout_candidate"], 0)

    def test_edge_name_disagreeing_with_level_is_rejected(self) -> None:
        manifest, payload, events = write_fixture(self.directory, single_device())
        events[0]["edge"] = "falling"
        save_events(manifest, payload, events)
        self.failure(manifest)

    def test_repeated_level_is_rejected_even_with_valid_digest(self) -> None:
        manifest, payload, events = write_fixture(self.directory, single_device())
        events[1]["new_level"] = 1
        events[1]["edge"] = "rising"
        save_events(manifest, payload, events)
        self.failure(manifest)

    def test_nonmonotonic_channel_is_rejected_even_with_valid_digest(self) -> None:
        manifest, payload, events = write_fixture(self.directory, single_device())
        events[0], events[1] = events[1], events[0]
        save_events(manifest, payload, events)
        self.failure(manifest)

    def test_event_outside_declared_window_is_rejected(self) -> None:
        manifest, payload, events = write_fixture(self.directory, single_device())
        events[-1]["sample"] = 1600
        events[-1]["time_seconds"] = 1600 / 25_000_000
        save_events(manifest, payload, events)
        self.failure(manifest)

    def test_measurement_final_level_mismatch_is_rejected(self) -> None:
        manifest, payload, _ = write_fixture(self.directory, single_device())
        payload["measurements"][0]["final_level"] = 1
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        self.failure(manifest)

    def test_one_channel_cannot_belong_to_multiple_roles(self) -> None:
        manifest, _, _ = write_fixture(self.directory, single_device())
        self.failure(manifest, mapping=device_mapping(TXEN=0, RXEN=0))

    def test_resource_limits_stop_without_partial_output(self) -> None:
        manifest, _, _ = write_fixture(self.directory, single_device())
        for option, value in (("--max-events", "1"), ("--max-input-bytes", "1"), ("--max-temp-bytes", "1"), ("--max-result-bytes", "1")):
            with self.subTest(option=option):
                self.failure(manifest, extra=(option, value))
                self.assertEqual(list(self.directory.glob("*.part")), [])

    def test_elapsed_budget_stops_without_result(self) -> None:
        manifest, _, _ = write_fixture(self.directory, single_device())
        result = self.failure(manifest, extra=("--max-seconds", "0.000000001"))
        self.assertEqual(result["error"]["code"], "TIME_LIMIT")

    def test_bounded_examples_keep_complete_transaction_counts(self) -> None:
        manifest, _, _ = write_fixture(self.directory, single_device())
        result = self.success(manifest, extra=("--examples", "2"))
        transactions = result["devices"][0]["transactions"]
        self.assertEqual(len(transactions["examples"]), 2)
        self.assertTrue(transactions["examples_truncated"])
        self.assertEqual(transactions["counts"]["tx"], 3)
        self.assertEqual(transactions["counts"]["rx"], 3)

    def test_csv_export_and_channelwise_manifest_agree(self) -> None:
        manifest, _, events = write_fixture(self.directory, single_device())
        csv_path = self.directory / "capture.csv"
        levels = [0] * 4
        lines = ["; Sample rate: 25 MHz", "; Sample count: 1600", "Time(s), D0, D1, D2, D3", "0,0,0,0,0"]
        by_sample: dict[int, list[dict]] = {}
        for event in events:
            by_sample.setdefault(event["sample"], []).append(event)
        for sample, sample_events in sorted(by_sample.items()):
            for event in sample_events:
                levels[event["channel"]] = event["new_level"]
            lines.append(",".join([f"{sample / 25_000_000:.8f}", *map(str, levels)]))
        csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        csv_manifest = self.directory / "csv-result.json"
        converted = subprocess.run([
            sys.executable, str(WAVEFORM_SCRIPT), "analyze", str(csv_path),
            "--output", str(csv_manifest), "--events-output", str(self.directory / "csv-events.jsonl"),
        ], capture_output=True, text=True, timeout=20)
        self.assertEqual(converted.returncode, 0, converted.stdout + converted.stderr)
        expected = self.success(manifest, output="direct-result.json")
        actual = self.success(csv_manifest, output="csv-debugio-result.json")
        self.assertEqual(actual["devices"], expected["devices"])


if __name__ == "__main__":
    unittest.main()
