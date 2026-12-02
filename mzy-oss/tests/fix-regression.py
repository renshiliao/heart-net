#!/usr/bin/env python3
"""逐刺回归测试：只用标准库，所有数据都在临时目录内真跑。"""

import json
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import traceback


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def test_a1_export_uses_verified_snapshot():
    from m2_axis import AxisStore, export_events

    key = b"regression-a1-key"
    with tempfile.TemporaryDirectory() as data_dir:
        store = AxisStore(data_dir, key=key)
        store.append_event({"ts": "2026-12-03T08:00:00+0800", "content": "original"})
        if not store.verify_seal():
            raise AssertionError("setup seal must verify")

        with open(os.path.join(data_dir, "events.jsonl"), "w", encoding="utf-8") as handle:
            handle.write('{"ts":"2026-12-03T08:00:01+0800","content":"tampered"}\n')

        try:
            export_events(data_dir, n=10, key=key)
        except RuntimeError:
            return
        raise AssertionError("export accepted unsealed bytes after an earlier successful verify")


def test_a2_event_card_participates_in_archive_key():
    from m5_archive import Archive

    class FixedClock:
        def now_iso(self):
            return "2026-12-03T08:00:00+0800"

    event_body = {"content": "same body", "sha": "same"}
    with tempfile.TemporaryDirectory() as data_dir:
        archive = Archive(data_dir, FixedClock())
        first = archive.deposit(event_body, {"status": "进行中"})
        second = archive.deposit(event_body, {"status": "已完成"})
        entries = archive.all_entries()
        if first == second or len(entries) != 2:
            raise AssertionError("different event cards must remain distinct archive entries")
        cards = {json.dumps(entry["event_card"], sort_keys=True, ensure_ascii=False)
                 for _name, entry in entries}
        if len(cards) != 2:
            raise AssertionError("both event cards must remain readable after deposit")


def test_a3_ingest_transaction_and_torn_state_report():
    from m2_axis import AxisStore, InternalAxis

    class FixedClock:
        def now(self):
            import datetime
            return datetime.datetime(2026, 12, 3, 8, 0, 0)

        def now_iso(self):
            return "2026-12-03T08:00:00+0800"

    key = b"regression-a3-key"
    with tempfile.TemporaryDirectory() as root:
        data_dir = os.path.join(root, "axis")
        os.makedirs(data_dir)
        store = AxisStore(data_dir, key=key)
        original_reseal = AxisStore._reseal

        def forced_crash(_self):
            raise OSError("forced crash before seal")

        AxisStore._reseal = forced_crash
        try:
            InternalAxis(data_dir, FixedClock(), key=key).ingest("crash sample")
        except OSError:
            pass
        finally:
            AxisStore._reseal = original_reseal

        transaction_path = os.path.join(data_dir, "axis-transaction.json")
        if not os.path.exists(transaction_path):
            raise AssertionError("failed multi-file ingest must leave a torn-state marker")

        try:
            AxisStore(data_dir, key=key)
        except RuntimeError as exc:
            if "撕裂" not in str(exc):
                raise AssertionError("startup must self-report the torn state explicitly")
        else:
            raise AssertionError("startup silently accepted a torn transaction")


def test_a4_install_manifest_and_postinstall_check():
    with tempfile.TemporaryDirectory() as root:
        target = os.path.join(root, "installed")
        result = subprocess.run(
            ["/bin/sh", os.path.join(ROOT, "install.sh"), target],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if result.returncode != 0:
            raise AssertionError(f"clean install failed: {result.stderr}")
        required = [
            "NOTICE",
            "insurance/usage_meter.sh",
            "insurance/README.md",
        ]
        missing = [name for name in required
                   if not os.path.exists(os.path.join(target, name))]
        if missing:
            raise AssertionError(f"installed package is missing required files: {missing}")


def test_b1_event_log_returns_extension_fields():
    spec = importlib.util.spec_from_file_location(
        "demo_run_regression", os.path.join(ROOT, "demo", "run.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class FakeAxis:
        def ingest(self, content, source, status):
            return {
                "ts": "2026-12-03T08:00:00+0800",
                "source": source,
                "status": status,
                "content": content,
                "sha": "abc123abc123",
            }

    module.AXIS = FakeAxis()
    card = module.xw_event_log(
        "body", source="demo", status="已完成",
        event_id="evt-1", tags=["alpha", "beta"],
        content_sha256="full-content-digest", note={"kept": True})
    expected = {
        "event_id": "evt-1",
        "tags": ["alpha", "beta"],
        "content_sha256": "full-content-digest",
        "note": {"kept": True},
    }
    for name, value in expected.items():
        if card.get(name) != value:
            raise AssertionError(f"extension field {name} was not returned faithfully")

    rejected = module.xw_event_log(
        "body", source="demo", status="已完成",
        metadata={"occurred_at": "2026-12-03T08:00:00+0800"})
    if rejected.get("error") != "time_field_rejected":
        raise AssertionError("caller time alias must be explicitly rejected")


def test_b2_missing_flock_fails_loud_without_writing():
    with tempfile.TemporaryDirectory() as root:
        bin_dir = os.path.join(root, "bin")
        os.makedirs(bin_dir)
        for command in ("dirname", "mkdir", "date", "grep"):
            source = shutil.which(command)
            if not source:
                raise AssertionError(f"test setup cannot find {command}")
            os.symlink(source, os.path.join(bin_dir, command))
        usage_data = os.path.join(root, "usage.jsonl")
        env = os.environ.copy()
        env["PATH"] = bin_dir
        env["USAGE_DATA"] = usage_data
        result = subprocess.run(
            ["/bin/bash", os.path.join(ROOT, "insurance", "usage_meter.sh"),
             "log", "--in", "1", "--out", "2", "--tool", "chat"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if result.returncode != 3:
            raise AssertionError("missing flock must fail loudly with exit 3")
        if "缺 flock" not in result.stderr:
            raise AssertionError("missing flock error must name the missing dependency")
        if os.path.exists(usage_data):
            raise AssertionError("missing flock must not write an unlocked usage row")


def _run_selected():
    selectors = [item.lower() for item in sys.argv[1:]]
    tests = [(name, obj) for name, obj in sorted(globals().items())
             if name.startswith("test_") and callable(obj)
             and (not selectors or any(item in name.lower() for item in selectors))]
    failures = 0
    for name, test in tests:
        print(f"RUN {name}")
        try:
            test()
        except Exception:
            failures += 1
            print(f"FAIL {name}")
            traceback.print_exc()
        else:
            print(f"PASS {name}")
    print(f"RESULT {'FAIL' if failures else 'PASS'} tests={len(tests)} failures={failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_run_selected())
