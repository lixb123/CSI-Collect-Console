"""Gain controls attached to the existing collector without changing its .ui."""
import json
import re
from pathlib import Path
from PyQt5.QtWidgets import (QWidget, QTabWidget, QFormLayout, QLineEdit, QSpinBox,
    QDoubleSpinBox, QPushButton, QLabel, QCheckBox)
from ui_i18n import LocalizedMessageBox as QMessageBox, LocalizedFileDialog as QFileDialog


class GainPanel(QWidget):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner; self.active = False; self.status = {}; self.received = 0
        layout = QFormLayout(self)
        self.agc = QSpinBox(); self.agc.setRange(0, 255)
        self.fft = QSpinBox(); self.fft.setRange(-128, 127)
        self.states = QLineEdit(''); self.states.setPlaceholderText('例如 30:8,31:8；先查自然基线再填写')
        self.rounds = QSpinBox(); self.rounds.setRange(1, 100); self.rounds.setValue(3)
        self.seed = QSpinBox(); self.seed.setRange(0, 2000000000); self.seed.setValue(20261026)
        self.settle = QDoubleSpinBox(); self.settle.setRange(0, 120); self.settle.setValue(3)
        self.duration = QSpinBox(); self.duration.setRange(1, 3600); self.duration.setValue(10)
        self.confirm = QCheckBox('环境无人走动；设备/天线/发射功率/信道/带宽/包型/间隔固定')
        self.label = QLabel('尚未读取硬件状态。增益码不是 dB；手动强制增益 60 秒后自动恢复。')
        self.label.setWordWrap(True)
        for name, widget in [('基准/手动 AGC 码', self.agc), ('基准/手动 FFT 码', self.fft),
            ('测试状态 AGC:FFT', self.states), ('轮次', self.rounds), ('随机种子', self.seed),
            ('稳定等待(s)', self.settle), ('每段采集(s)', self.duration), ('静态确认', self.confirm)]:
            layout.addRow(name, widget)
        for label, callback in [('读取增益状态', lambda: self.command('gain status')),
            ('手动设置增益', self.force), ('恢复自动增益', self.auto),
            ('开始随机增益计划', self.start), ('停止并恢复自动', self.stop),
            ('同包隐藏条目评估', self.evaluate)]:
            button = QPushButton(label); button.clicked.connect(callback); layout.addRow(button)
        layout.addRow(self.label)
        self.apply_language()

    def apply_language(self):
        tr = self.owner.tr_text
        layout = self.layout()
        for widget, zh, en in [
            (self.agc, '基准/手动 AGC 码', 'Baseline/manual AGC code'),
            (self.fft, '基准/手动 FFT 码', 'Baseline/manual FFT code'),
            (self.states, '测试状态 AGC:FFT', 'Test states AGC:FFT'),
            (self.rounds, '轮次', 'Rounds'), (self.seed, '随机种子', 'Random seed'),
            (self.settle, '稳定等待（秒）', 'Settling time (s)'),
            (self.duration, '每段采集（秒）', 'Capture per segment (s)'),
            (self.confirm, '静态确认', 'Static setup')]:
            layout.labelForField(widget).setText(tr(zh, en))
        self.states.setPlaceholderText(tr('例如 30:-8,31:-8；先读取自然基线',
            'e.g. 30:-8,31:-8; read the natural baseline first'))
        self.confirm.setText(tr('无人走动；设备、天线与发射配置固定',
            'No movement; devices, antennas and TX settings remain fixed'))
        pairs = [('读取增益状态', 'Read gain status'), ('手动设置增益', 'Set manual gain'),
            ('恢复自动增益', 'Restore automatic gain'), ('开始随机增益计划', 'Start randomized gain plan'),
            ('停止并恢复自动', 'Stop and restore automatic gain'), ('同包隐藏条目评估', 'Evaluate hidden entries in each packet')]
        for button, (zh, en) in zip(self.findChildren(QPushButton), pairs):
            button.setText(tr(zh, en))
        self.render_status()

    def render_status(self):
        from ui_i18n import localize_text
        tr = self.owner.tr_text
        if not self.status:
            self.label.setText(tr('尚未读取增益状态。码值不是 dB；手动强制增益 60 秒后自动恢复。',
                'Gain status has not been read. Codes are not dB; manual gain expires after 60 s.'))
            return
        s = self.status
        mode = tr('强制', 'Forced') if s.get('forced') else tr('自动', 'Automatic')
        self.label.setText(tr(
            f"增益：{mode}；请求 AGC/FFT={s.get('requested_agc')}/{s.get('requested_fft')}；实际={s.get('actual_agc')}/{s.get('actual_fft')}；连续匹配={s.get('streak',0)}；状态年龄={s.get('age_ms')} 毫秒。",
            f"Gain: {mode}; requested AGC/FFT={s.get('requested_agc')}/{s.get('requested_fft')}; actual={s.get('actual_agc')}/{s.get('actual_fft')}; consecutive matches={s.get('streak',0)}; age={s.get('age_ms')} ms.")
            + ('\n'+localize_text(self.last_notice, self.owner.language) if getattr(self, 'last_notice', '') else ''))

    def busy(self):
        o = self.owner
        return o.plan_running or o.timer_collect_duration.isActive() or o.timer_collect_delay.isActive()

    def command(self, cmd):
        if self.busy() or not self.owner.serial_controller.is_connected():
            QMessageBox.warning(self, '增益控制', '请连接串口并先停止动作/参考采集。'); return
        self.owner.serial_queue_write.put(cmd)

    def force(self):
        if self.active:
            return
        self.command(f'gain force {self.agc.value()} {self.fft.value()}')

    def auto(self):
        if self.active:
            self.stop()
        else:
            self.command('gain auto')

    def start(self):
        if self.busy() or self.active:
            return
        try:
            if not re.fullmatch(r'\s*\d+\s*:\s*-?\d+\s*(?:,\s*\d+\s*:\s*-?\d+\s*)*', self.states.text()):
                raise ValueError(self.owner.tr_text('测试状态格式应为 AGC:FFT，多组用英文逗号分隔，例如 30:-8,31:-8。',
                    'Use AGC:FFT pairs separated by commas, e.g. 30:-8,31:-8.'))
            states = [tuple(map(int, s.strip().split(':'))) for s in self.states.text().split(',')]
            from gain_experiment import gain_plan
            gain_plan((self.agc.value(), self.fft.value()), states, self.rounds.value(), self.seed.value())
            if not self.confirm.isChecked():
                raise ValueError('请确认静态环境和固定链路配置')
            if not self.owner.serial_controller.is_connected():
                raise ValueError('串口尚未连接')
            import time
            if self.status.get('protocol') != 1 or time.monotonic() - self.received > 3:
                self.command('gain status')
                raise ValueError('请先读取新版固件增益状态，再启动计划')
            config = dict(paper_id='02', paper_protocol='ucom_static_gain_v1', baseline=[self.agc.value(), self.fft.value()], states=states,
                rounds=self.rounds.value(), seed=self.seed.value(), settle_s=self.settle.value(),
                duration_s=self.duration.value(), static_confirmed=True,
                target_mac=self.owner.lineEdit_target_mac.text().strip().lower(),
                link_state=self.owner.link_state,
                session_id=(self.owner.experiment_config or {}).get('session_id', ''),
                receiver_id=self.owner.lineEdit_receiver_id.text(),
                send_mode=self.owner.comboBox_send_mode.currentText())
            if not config['target_mac']:
                raise ValueError('请填写并核验目标 MAC')
            self.active = True
            self.owner.serial_queue_write.put(dict(type='gain_start', config=config))
            self.owner.set_collect_inputs_enabled(False)
            self.owner.pushButton_plan_start.setEnabled(False)
            self.owner.pushButton_collect_start.setEnabled(False)
        except (ValueError, TypeError) as exc:
            QMessageBox.warning(self, '增益计划', str(exc))

    def stop(self):
        self.owner.serial_queue_write.put(dict(type='gain_stop'))

    def update_status(self, payload):
        import time
        data = json.loads(payload)
        if 'status' in data:
            self.status = data['status']; self.received = time.monotonic()
        was_active = self.active
        self.active = data.get('active', self.active)
        if 'error' in data:
            self.last_notice = data['error']
        elif data.get('event'):
            self.last_notice = data['event']
        self.render_status()
        if was_active and not self.active:
            self.owner.set_collect_inputs_enabled(True)
            self.owner.pushButton_plan_start.setEnabled(True)
            self.owner.pushButton_collect_start.setEnabled(True)

    def evaluate(self):
        source, _ = QFileDialog.getOpenFileName(self, '选择增益实验 csi_data.csv', '', '*.csv')
        if not source:
            return
        model, _ = QFileDialog.getOpenFileName(self, '选择冻结模型', '', '*.npz')
        if not model:
            return
        try:
            from gain_reconstruction import evaluate_run
            output = evaluate_run(Path(source), Path(model))
            QMessageBox.information(self, '同包评估完成', str(output))
        except Exception as exc:
            QMessageBox.warning(self, '评估失败', str(exc))


def install_gain_tabs(owner, plan_layout):
    tabs = QTabWidget(owner.groupBox_18)
    order = QWidget(); order.setLayout(plan_layout)
    tabs.addTab(order, 'paper04：动作顺序/时间排查')
    owner.gain_panel = GainPanel(owner)
    tabs.addTab(owner.gain_panel, 'Ucom：静态增益干预')
    owner.verticalLayout_3.insertWidget(2, tabs)
    owner.experiment_tabs = tabs
