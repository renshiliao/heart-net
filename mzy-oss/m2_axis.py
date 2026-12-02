#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 XinWang Contributors, Apache License, Version 2.0
"""
M2 记忆时间轴·轴壳（代谢律）—— 包住 M1 时钟内核。

- 代谢律（全挂心跳）：沉淀（临时件→卡件/归档降重）、遗忘（垃圾清掉、判据留痕）、归档（完事事件入档案库）。
- 活物律：活跃区（在办事件+常取卡）保持精瘦——事件涌入会变大，代谢后又缩小，像活物。
- 双版本闸：对外=纯管道零留痕直过；内部=全沉淀（本文件=内部版主体）。
- 铁令：时间轴读写只走本程序接口；轴文件带校验（HMAC 摘要），外部直改会被检测出来。
"""
import hashlib
import hmac
import json
import os
import tempfile
import threading
from datetime import datetime

from m1_clock import ClockKernel, WakeEvent, parse_stamp

# 对外铁令：对外管道一律不得调用本模块任何写接口（写接口集中在 InternalAxis）。
# 本文件只实现内部版；对外纯管道在 external_pipe.py，物理分文件、不许串。


def _digest(payload: str, key: bytes) -> str:
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


# ---- 信任根：HMAC 密钥只走部署方注入（环境变量），不落仓、无默认 ----
HMAC_KEY_ENV = "XW_AXIS_HMAC_KEY"
HMAC_KEY_PREV_ENV = "XW_AXIS_HMAC_KEY_PREVIOUS"  # 轮换：旧钥逗号分隔列此，旧世代封条留验（吊销=移出）
EXAMPLE_KEY = b"CHANGE-ME-example-key"  # 占位形，命中即拒（不作信任根）
MIN_KEY_LEN = 16  # 密钥强度下限（生命周期五环·生成环）
TRANSACTION_NAME = "axis-transaction.json"


def _resolve_key(key) -> bytes:
    """密钥解析（fail loudly）：显式传入 > 环境变量注入；空键/占位示例键/弱键一律拒收。"""
    if key is None:
        key = os.environ.get(HMAC_KEY_ENV)
    if key is None:
        raise RuntimeError(
            f"HMAC 密钥缺失：请经环境变量 {HMAC_KEY_ENV} 注入部署密钥"
            "（密钥不落仓、不写死代码；缺密钥不建仓）")
    if isinstance(key, str):
        key = key.encode("utf-8")
    if not key or key == EXAMPLE_KEY:
        raise RuntimeError(
            "HMAC 密钥为空键或占位示例键，拒收——请注入真实部署密钥（占位键不作信任根）")
    if len(key) < MIN_KEY_LEN:
        raise RuntimeError(
            f"HMAC 密钥强度不足（<{MIN_KEY_LEN} 字节），拒收——生成环：用足够熵的随机密钥"
            "（如 `python3 -c \"import secrets;print(secrets.token_hex(32))\"`）")
    return key


def _previous_keys() -> list:
    """轮换环：已退役旧钥（逗号分隔），只用于旧世代封条留验；吊销=从环境变量移除。"""
    raw = os.environ.get(HMAC_KEY_PREV_ENV, "")
    out = []
    for part in raw.split(","):
        part = part.strip()
        if part:
            out.append(part.encode("utf-8"))
    return out


def _key_id(key: bytes) -> str:
    """钥标识（世代号）：密钥的单向短指纹，可公开——用它认「哪把钥封的」，不可反推密钥。"""
    return hmac.new(key, b"key-id", hashlib.sha256).hexdigest()[:8]


class IntegrityError(RuntimeError):
    """读取到的快照与完整性封条不匹配。"""


def _sealed_files(data_dir: str):
    """封条覆盖面的唯一遍历源（封条与快照共用，覆盖面扩展只改这一处）：
    (heads, entries)——heads=[(事件账/代谢账名, 字节)]；
    entries=[(active|archive 全层递归相对路径, 字节或 None（目录形）)]。"""
    heads = []
    for name in ("events.jsonl", "metabolism.jsonl"):
        path = os.path.join(data_dir, name)
        if os.path.exists(path):
            with open(path, "rb") as handle:
                heads.append((name, handle.read()))
    entries = []
    for root in ("active", "archive"):
        for dirpath, dirnames, filenames in os.walk(os.path.join(data_dir, root)):
            dirnames.sort()
            for dn in dirnames:
                p = os.path.join(dirpath, dn)
                entries.append((os.path.relpath(p, data_dir).replace(os.sep, "/") + "/", None))
            for fn in sorted(filenames):
                p = os.path.join(dirpath, fn)
                with open(p, "rb") as handle:
                    entries.append((os.path.relpath(p, data_dir).replace(os.sep, "/"), handle.read()))
    return heads, entries


def _payload_hash_of(heads, entries) -> str:
    """与 AxisStore._payload_hash 逐字节同构（在内存字节上算，供快照验封）。"""
    h = hashlib.sha256()
    for name, data in heads:
        h.update(name.encode("utf-8") + b"\0")
        h.update(data)
        h.update(b"\0")
    for rel, data in sorted(entries):
        h.update(rel.encode("utf-8") + b"\0")
        if data is not None:
            h.update(data)
        h.update(b"\0")
    return h.hexdigest()


class AxisSnapshot:
    """已验封的只读快照（HN3 TOCTOU 修）：一次读入并对读入字节验封，
    导出只消费快照内字节，不再回盘解析。封条形/轮换留验与 verify_seal 同制。"""

    def __init__(self, heads, entries):
        self.heads = heads
        self.entries = entries

    @classmethod
    def capture(cls, data_dir, key=None):
        key = _resolve_key(key)
        heads, entries = _sealed_files(data_dir)
        digest_path = os.path.join(data_dir, "digest.hmac")
        if not os.path.exists(digest_path):
            raise IntegrityError("快照验封失败：缺完整性封条")
        with open(digest_path, encoding="utf-8") as handle:
            saved = handle.read().strip()
        if not saved or ":" not in saved:
            raise IntegrityError("快照验封失败：封条为空或旧形（无钥标识）——须持钥重封升级")
        kid, _, digest = saved.partition(":")
        payload = _payload_hash_of(heads, entries)
        for k in [key] + _previous_keys():
            if hmac.compare_digest(kid, _key_id(k)) and hmac.compare_digest(digest, _digest(payload, k)):
                return cls(heads, entries)
        raise IntegrityError("快照验封失败：读取字节与完整性封条不匹配")

    @property
    def files(self) -> dict:
        """兼容口：拼回 {相对路径: 字节}（目录形不计）。"""
        out = dict(self.heads)
        for rel, data in self.entries:
            if data is not None:
                out[rel] = data
        return out


class AxisStore:
    """
    轴数据仓（正本）。只追加不乱改：
    - events.jsonl   事件记录（只追加）
    - metabolism.jsonl  代谢留痕（沉淀/遗忘/归档逐条留判据）
    - active/        活跃区（可代谢的临时件、常取卡）
    - archive/       档案库（长存正本，不参与遗忘）
    - digest.hmac    完整性封条（外部绕程序直改/删除/新增轴文件 → 校验失败即暴露；
                     缺封条=不可信；密钥只走部署方注入，占位示例键拒收）

    事务锁只保证本进程内串行；崩溃一致性由临时件原子替换、事务意图件和启动撕裂态自报兜底。
    """

    def __init__(self, data_dir, key=None):
        # 信任根：key=None 时经环境变量 XW_AXIS_HMAC_KEY 注入；空键/占位示例键拒收
        self.data_dir = data_dir
        self.key = _resolve_key(key)
        self.active_dir = os.path.join(data_dir, "active")
        self.archive_dir = os.path.join(data_dir, "archive")
        self.events_path = os.path.join(data_dir, "events.jsonl")
        self.meta_path = os.path.join(data_dir, "metabolism.jsonl")
        self.digest_path = os.path.join(data_dir, "digest.hmac")
        self.seal_log_path = os.path.join(data_dir, "seal-log.jsonl")  # 重封见证账（只追加，不入封条）
        self.transaction_path = os.path.join(data_dir, TRANSACTION_NAME)
        os.makedirs(self.active_dir, exist_ok=True)
        os.makedirs(self.archive_dir, exist_ok=True)
        self._lock = threading.RLock()
        self._detect_torn_state()

    @staticmethod
    def _atomic_write(path, payload: bytes):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=os.path.dirname(path), prefix=f".{os.path.basename(path)}.")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    @staticmethod
    def _read_bytes(path) -> bytes:
        if not os.path.exists(path):
            return b""
        with open(path, "rb") as handle:
            return handle.read()

    def _detect_torn_state(self):
        if not os.path.exists(self.transaction_path):
            return
        try:
            with open(self.transaction_path, encoding="utf-8") as handle:
                detail = json.load(handle)
        except Exception:
            detail = {"operation": "unknown"}
        raise RuntimeError(
            "启动撕裂态自报：检测到未收尾事务"
            f"（operation={detail.get('operation', 'unknown')}），拒启动并保留现场")

    def _commit_changes(self, changes: dict, operation: str):
        """多件写入：临时件齐套→意图件→逐件原子替换→重封→收尾。"""
        with self._lock:
            self._detect_torn_state()
            staging_dir = os.path.join(self.data_dir, ".axis-txn-staging")
            os.makedirs(staging_dir, exist_ok=True)
            staged = []
            marker_written = False
            try:
                for path, payload in changes.items():
                    if payload is None:
                        continue
                    fd, tmp_path = tempfile.mkstemp(dir=staging_dir)
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(payload)
                        handle.flush()
                        os.fsync(handle.fileno())
                    staged.append((tmp_path, path))
                journal = {
                    "operation": operation,
                    "paths": sorted(os.path.relpath(path, self.data_dir).replace(os.sep, "/")
                                    for path in changes),
                }
                self._atomic_write(
                    self.transaction_path,
                    json.dumps(journal, ensure_ascii=False).encode("utf-8"))
                marker_written = True
                for tmp_path, path in staged:
                    os.replace(tmp_path, path)
                for path, payload in changes.items():
                    if payload is None and os.path.exists(path):
                        os.remove(path)
                self._reseal()
                os.remove(self.transaction_path)
                marker_written = False
            finally:
                for tmp_path, _path in staged:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                if not marker_written and os.path.exists(self.transaction_path):
                    os.remove(self.transaction_path)
                try:
                    os.rmdir(staging_dir)
                except OSError:
                    pass

    # ---- 追加写（时间戳由心跳时钟给，禁手打——接口层拒收外部时间字段） ----
    def append_event(self, record: dict):
        line = json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n"
        self._commit_changes(
            {self.events_path: self._read_bytes(self.events_path) + line},
            "append_event")

    def append_metabolism(self, record: dict):
        line = json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n"
        self._commit_changes(
            {self.meta_path: self._read_bytes(self.meta_path) + line},
            "append_metabolism")

    def commit_ingest(self, record: dict, active_name: str, active_payload: bytes):
        line = json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n"
        self._commit_changes({
            self.events_path: self._read_bytes(self.events_path) + line,
            os.path.join(self.active_dir, active_name): active_payload,
        }, "ingest")

    def active_files(self):
        return sorted(os.listdir(self.active_dir))

    def active_bytes(self):
        total = 0
        for fn in self.active_files():
            total += os.path.getsize(os.path.join(self.active_dir, fn))
        return total

    # ---- 完整性封条（只追加 + sha 链的落地手段） ----
    # 封条覆盖面＝全部轴数据对象：events.jsonl + metabolism.jsonl + active/ + archive/
    # 全层递归逐件（含 archive/events/ 二层档案）按相对路径+内容哈希入账——
    # 改内容、删件、添件、换名、挪层都会让封条失配（2026-12-02 修件三批·HN2 递归盲区修复）。
    # 不入封条：digest.hmac（封条本体）、seal-log.jsonl（重封见证账，只追加、防篡改上限见 README）。
    def _payload_hash(self) -> str:
        h = hashlib.sha256()
        for path in (self.events_path, self.meta_path):
            if os.path.exists(path):
                h.update(os.path.basename(path).encode("utf-8") + b"\0")
                with open(path, "rb") as f:
                    h.update(f.read())
                h.update(b"\0")
        entries = []
        for root in (self.active_dir, self.archive_dir):
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames.sort()
                for dn in dirnames:
                    p = os.path.join(dirpath, dn)
                    entries.append((os.path.relpath(p, self.data_dir).replace(os.sep, "/") + "/", None))
                for fn in sorted(filenames):
                    p = os.path.join(dirpath, fn)
                    entries.append((os.path.relpath(p, self.data_dir).replace(os.sep, "/"), p))
        for rel, p in sorted(entries):
            h.update(rel.encode("utf-8") + b"\0")
            if p is not None:
                with open(p, "rb") as f:
                    h.update(f.read())
            h.update(b"\0")
        return h.hexdigest()

    def _reseal(self, reason: str = "write"):
        digest = _digest(self._payload_hash(), self.key)
        with open(self.digest_path, "w", encoding="utf-8") as f:
            # 封条形：钥标识（世代号）+摘要——认得出哪把钥封的；换钥留验见 verify_seal
            f.write(_key_id(self.key) + ":" + digest)
        # 重封见证账（只追加、不入封条）：重封=持钥可改史的那一步，留痕才可追
        with open(self.seal_log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                                "op": reason, "key_id": _key_id(self.key)},
                               ensure_ascii=False) + "\n")

    def verify_seal(self) -> bool:
        # 缺封条/空封条＝不可信（fail loudly，不再放行）；旧形（无钥标识）封条＝不可信，须持钥重封升级
        if not os.path.exists(self.digest_path):
            return False
        with open(self.digest_path, encoding="utf-8") as f:
            saved = f.read().strip()
        if not saved or ":" not in saved:
            return False
        kid, _, digest = saved.partition(":")
        payload = self._payload_hash()
        # 轮换环：先现钥后旧钥（旧钥列 XW_AXIS_HMAC_KEY_PREVIOUS 留验；移出即吊销）
        for key in [self.key] + _previous_keys():
            if hmac.compare_digest(kid, _key_id(key)):
                return hmac.compare_digest(digest, _digest(payload, key))
        return False

    def snapshot(self):
        """可插拔快照口：一次读入并对读入字节验封。"""
        return AxisSnapshot.capture(self.data_dir, key=self.key)


class InternalAxis:
    """
    内部版轴壳（全沉淀）：
    ingest() 事件入轴 → 活跃区暂存 → 心跳驱动代谢三律：
      沉淀（active 临时件提炼归卡/归档降重）
      遗忘（垃圾判据命中即清，留痕可查，不盲删）
      归档（完事事件移入 archive，长存不删）
    """

    # 遗忘判据（可查、留痕）：命中任一条即判垃圾
    FORGET_RULES = {
        "noise_words": ["废话", "噪音", "过期", "test", "测试垃圾"],
        "ttl_seconds": 60 * 60,  # 临时件超 1 小时未沉淀即视过期噪音
    }

    def __init__(self, data_dir, clock: ClockKernel, key=None):
        self.store = AxisStore(data_dir, key=key)
        self.clock = clock
        self._events_open = 0  # 在办事件计数（活物律「会变大」的源）

    # ---------- 入轴 ----------
    def ingest(self, content: str, source: str = "internal", status: str = "进行中"):
        """事件入轴：事件账与活跃件临时件齐套后原子替换，再统一封条。"""
        ts = self.clock.now_iso()
        ev = {"ts": ts, "source": source, "status": status,
              "content": content, "sha": hashlib.sha256(content.encode()).hexdigest()[:12]}
        active_name = f"tmp-{self.clock.now().strftime('%Y%m%d%H%M%S%f')}.json"
        active_payload = json.dumps(ev, ensure_ascii=False).encode("utf-8")
        self.store.commit_ingest(ev, active_name, active_payload)
        if status != "已完成":
            self._events_open += 1
        return ev

    def finish_event(self, content_sha: str):
        """事毕：标记完事，等心跳归档。"""
        self.store.append_metabolism(
            {"ts": self.clock.now_iso(), "op": "finish", "sha": content_sha})
        self._events_open = max(0, self._events_open - 1)

    # ---------- 心跳驱动的代谢三律 ----------
    def heartbeat_metabolism(self, ev: WakeEvent):
        """心跳到点：沉淀 + 遗忘 + 归档。返回本次代谢摘要。"""
        summary = {"ts": ev.fired_at, "job": ev.job,
                   "sedimented": [], "forgotten": [], "archived": []}
        changes = {}

        for fn in self.store.active_files():
            path = os.path.join(self.store.active_dir, fn)
            try:
                with open(path, encoding="utf-8") as f:
                    rec = json.load(f)
            except Exception:
                rec = {"content": "", "ts": None}

            # 遗忘判据：垃圾话/过期噪音 —— 命中即清，判据留痕
            content = rec.get("content", "")
            age_ok = self._age_seconds(rec) > self.FORGET_RULES["ttl_seconds"]
            is_noise = any(w in content for w in self.FORGET_RULES["noise_words"])
            if is_noise or age_ok:
                changes[path] = None
                summary["forgotten"].append(
                    {"file": fn, "reason": "垃圾话命中" if is_noise else "超期噪音",
                     "content_sha": rec.get("sha"), "age": self._age_seconds(rec)})
                continue

            # 沉淀判据：有实质内容即提炼归卡（归档区卡件），活跃区腾空
            if content.strip():
                card = os.path.join(self.store.archive_dir,
                                    f"card-{rec.get('sha', 'x')}.json")
                card_record = {"sedimented_from": fn, "content": content,
                               "ts": rec.get("ts"),
                               "sedimented_at": ev.fired_at}
                changes[card] = json.dumps(
                    card_record, ensure_ascii=False).encode("utf-8")
                changes[path] = None
                summary["sedimented"].append({"file": fn, "card": os.path.basename(card)})

        # 归档：完事事件走 metabolism 账移入档案库（长存，不参与遗忘）
        metabolism = {
            "ts": ev.fired_at, "op": "metabolism", **{k: summary[k] for k in
             ("sedimented", "forgotten")}}
        line = json.dumps(metabolism, ensure_ascii=False).encode("utf-8") + b"\n"
        changes[self.store.meta_path] = (
            self.store._read_bytes(self.store.meta_path) + line)
        self.store._commit_changes(changes, "metabolism")
        summary["active_bytes_after"] = self.store.active_bytes()
        summary["active_files_after"] = len(self.store.active_files())
        return summary

    @staticmethod
    def _age_seconds(rec):
        try:
            t0 = parse_stamp(rec["ts"])  # 对表格式/旧 ISO 都认（含星期几的新口径）
            return (datetime.now(t0.tzinfo) - t0).total_seconds()
        except Exception:
            return 0

    # ---------- 守护 ----------
    def verify_integrity(self):
        return self.store.verify_seal()


# ---------- 查询/导出入口（只读；新会话开机自读走这里，不许绕程序直改轴文件） ----------
def export_events(data_dir, n=10, key=None):
    """只读导出同一已验封快照内最新 n 条，返回 (总条数, 记录列表)。"""
    snapshot = AxisSnapshot.capture(data_dir, key=key)
    recs = []
    for line in snapshot.files.get("events.jsonl", b"").decode("utf-8").splitlines():
        line = line.strip()
        if line:
            recs.append(json.loads(line))
    return len(recs), recs[-n:]


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="m2_axis.py", description="记忆时间轴·只读查询/导出/封条")
    ap.add_argument("cmd", choices=["export", "verify", "reseal"],
                    help="export=导出最新事件（只读）；verify=完整性封条校验（只读）；"
                         "reseal=持钥重封（恢复环：封条失效后的唯一出路，留痕见证账）")
    ap.add_argument("--n", type=int, default=10, help="export 时输出最新 N 条（默认 10）")
    ap.add_argument("--data", required=True,
                    help="轴数据目录（必填，无默认值）")
    args = ap.parse_args()
    if args.cmd == "export":
        total, latest = export_events(args.data, args.n)
        print(f"# 轴账 {args.data}/events.jsonl 共 {total} 条，最新 {len(latest)} 条如下（只读导出）")
        for r in latest:
            print(json.dumps(r, ensure_ascii=False))
    elif args.cmd == "verify":
        k = ClockKernel(args.data)
        a = InternalAxis(args.data, k)
        ok = a.verify_integrity()
        print(f"完整性封条校验: {'通过' if ok else '失败（轴文件可能被绕程序直改）'}")
        raise SystemExit(0 if ok else 1)
    else:  # reseal：持钥重封（会改封条＝可改史的那一步，见证账留痕；先 verify 报告旧态）
        k = ClockKernel(args.data)
        a = InternalAxis(args.data, k)
        before = a.verify_integrity()
        a.store._reseal(reason="cli-reseal")
        print(f"重封完成：旧封条校验={'通过' if before else '失败/旧形'} → 新封条校验={a.verify_integrity()}"
              f"（钥标识 { _key_id(a.store.key) }，已记入 seal-log.jsonl）")
