"""Static gain intervention; independent files, no activity labels or cross-time truth."""
from __future__ import annotations
import csv
import json
import random
import time
from datetime import datetime
from pathlib import Path


def gain_plan(baseline: tuple[int, int], states: list[tuple[int, int]], rounds: int, seed: int) -> list[dict]:
    if not 1 <= rounds <= 100 or not states:
        raise ValueError('需要 1–100 轮和至少一个测试状态')
    for a, f in [baseline, *states]:
        if not 0 <= a <= 255 or not -128 <= f <= 127 or (a, f) == (0, 0):
            raise ValueError('增益码范围 AGC 0–255 / FFT -128–127；0,0 仅用于恢复自动，码值不是 dB')
    rng = random.Random(seed)
    plan = []
    for block in range(1, rounds + 1):
        order = list(states); rng.shuffle(order)
        for pair in order:
            for role, state in [('baseline_pre', baseline), ('test', pair), ('baseline_post', baseline)]:
                plan.append(dict(block=block, role=role, agc=state[0], fft=state[1]))
    return plan


def verified(status: dict, desired: tuple[int, int], epoch_after: int = -1) -> bool:
    return (status.get('protocol') == 1 and status.get('epoch', -1) > epoch_after
            and status.get('forced') is True and status.get('api_result') == 0
            and status.get('driver_status') == 2
            and (status.get('requested_agc'), status.get('requested_fft')) == desired
            and (status.get('actual_agc'), status.get('actual_fft')) == desired
            and status.get('streak', 0) >= 10 and 0 <= status.get('age_ms', -1) <= 1500)


def automatic_gain_ready(status: dict, report_age_s: float) -> bool:
    return (status.get('protocol') == 1 and 0 <= report_age_s <= 3
            and status.get('forced') is False and status.get('api_result') == 0
            and status.get('driver_status') != 2 and status.get('samples', 0) >= 10
            and 0 <= status.get('age_ms', -1) <= 1500)


class GainRecorder:
    def __init__(self, send, notify):
        self.send, self.notify = send, notify
        self.active = False
        self.status = {}
        self.fd = None
        self.events = None

    def start(self, root: Path, config: dict) -> None:
        if self.active:
            raise ValueError('增益实验已在运行')
        self.plan = gain_plan(tuple(config['baseline']), [tuple(s) for s in config['states']],
                              int(config['rounds']), int(config['seed']))
        self.settle = float(config['settle_s']); self.duration = float(config['duration_s'])
        if not 0 <= self.settle <= 120 or not 1 <= self.duration <= 3600:
            raise ValueError('稳定等待 0–120 秒；采集 1–3600 秒')
        if not config.get('static_confirmed') or not config.get('target_mac'):
            raise ValueError('必须确认固定链路及填写目标 MAC')
        self.target_mac = str(config['target_mac']).lower()
        if self.status.get('protocol') != 1 or time.monotonic() - getattr(self, 'status_received', 0) > 3:
            raise ValueError('请先读取新版固件增益状态，确认支持协议后启动')
        self.root = Path(root) / 'ucom_gain' / datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        self.root.mkdir(parents=True)
        (self.root / 'plan.json').write_text(json.dumps(dict(protocol_id='ucom_static_gain_v1',
            config=config, plan=self.plan, note='Codes are not dB; no cross-time ground truth.'), indent=2), encoding='utf-8')
        self.fd = (self.root / 'raw_serial.jsonl').open('w', encoding='utf-8')
        self.events = (self.root / 'events.jsonl').open('w', encoding='utf-8')
        self.csi_fd = (self.root / 'csi_data.csv').open('w', newline='', encoding='utf-8')
        self.csi_writer = None
        self.active = True; self.index = -1; self.last_poll = 0; self.last_keepalive = time.monotonic()
        self.send('radar --collect_tagets unknown --collect_number 0')
        self.send('radar --physics_mode')
        self.send('radar --csi_output_type LLTF --csi_output_format base64')
        self.advance()

    def event(self, kind: str, **values) -> None:
        row = dict(event=kind, time_ns=time.time_ns(), monotonic_ns=time.monotonic_ns(),
                   segment=self.index, **values)
        self.events.write(json.dumps(row) + '\n'); self.events.flush()
        self.notify(dict(active=self.active, output=str(self.root), **row))

    def advance(self) -> None:
        self.index += 1
        if self.index >= len(self.plan):
            self.stop('complete'); return
        self.item = self.plan[self.index]; self.phase = 'verifying'
        self.epoch_before = self.status.get('epoch', -1)
        self.deadline = time.monotonic() + 15
        self.state_verified = False
        self.event('segment_start', state=self.item)
        self.send(f"gain force {self.item['agc']} {self.item['fft']}")

    def ingest(self, line: str) -> None:
        if 'GAIN_STATUS,' in line:
            try:
                self.status = json.loads(line.split('GAIN_STATUS,', 1)[1])
                self.status_received = time.monotonic()
                self.notify(dict(active=self.active, status=self.status))
            except (ValueError, TypeError):
                pass
        if not self.active:
            return
        self.fd.write(json.dumps(dict(host_time_ns=time.time_ns(), segment=self.index,
            phase=self.phase, state_verified=self.state_verified, line=line)) + '\n')
        if 'CSI_DATA,' in line:
            self.fd.flush()

    def packet(self, row: dict) -> None:
        """Called after normal decoder validation; retain all states/transition packets."""
        if not self.active:
            return
        extra = dict(host_time_ns=time.time_ns(), segment=self.index, phase=self.phase,
            requested_agc=self.item['agc'], requested_fft=self.item['fft'], role=self.item['role'],
            block=self.item['block'], state_verified=self.state_verified,
            target_match=str(row.get('mac', '')).lower() == self.target_mac)
        record = dict(row, **extra)
        if self.csi_writer is None:
            self.csi_writer = csv.DictWriter(self.csi_fd, fieldnames=list(record))
            self.csi_writer.writeheader()
        self.csi_writer.writerow(record); self.csi_fd.flush()

    def tick(self) -> None:
        if not self.active:
            if time.monotonic() - getattr(self, 'last_idle_poll', 0) >= 1:
                self.send('gain status'); self.last_idle_poll = time.monotonic()
            return
        now = time.monotonic()
        if now - self.last_poll >= .5:
            self.send('gain status'); self.last_poll = now
        if now - self.last_keepalive >= 10:
            self.send('gain keepalive'); self.last_keepalive = now
        good = verified(self.status, (self.item['agc'], self.item['fft']), self.epoch_before)
        good = good and now - getattr(self, 'status_received', 0) <= 2
        if self.phase == 'verifying':
            if good:
                self.phase = 'settling'; self.deadline = now + self.settle
                self.event('state_verified', status=self.status)
            elif now >= self.deadline:
                self.event('state_failed', status=self.status)
                self.advance()
        elif self.phase in ('settling', 'capture'):
            if not good:
                self.state_verified = False
                self.event('state_lost', status=self.status); self.advance()
            elif now >= self.deadline:
                if self.phase == 'settling':
                    self.phase = 'capture'; self.state_verified = True
                    self.deadline = now + self.duration; self.event('capture_start')
                else:
                    self.event('capture_end'); self.advance()

    def stop(self, reason: str = 'operator_stop') -> None:
        if self.active:
            self.active = False
            self.event('run_end', reason=reason)
            self.fd.close(); self.events.close(); self.csi_fd.close()
        self.send('gain auto')
        self.send('gain status')
