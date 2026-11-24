"""Research navigation composed from the original receiver widgets."""
from __future__ import annotations

import csv
import json
import random
from datetime import datetime
from pathlib import Path

from PyQt5.QtCore import QUrl, Qt
from PyQt5.QtGui import QDesktopServices, QFont
from PyQt5.QtWidgets import (QApplication, QWidget, QTabWidget, QVBoxLayout,
    QGridLayout, QFormLayout, QGroupBox, QScrollArea, QLabel, QHBoxLayout,
    QPushButton, QSpinBox, QSizePolicy)

EXPERIMENTS = (
    ('01', '跨条件跌倒识别', 'Fall recognition across conditions', 'fall_reliability_v1'),
    ('02', '静态增益干预', 'Static gain intervention', 'ucom_static_gain_v1'),
    ('03', '发包间隔与能耗', 'Packet interval and energy', 'ota_espnow_v1'),
    ('04', '动作顺序与时间排查', 'Action order and time audit', 'order_shortcut_pilot_v1'),
)


def scroll_page(widget: QWidget) -> QScrollArea:
    page = QScrollArea()
    page.setWidgetResizable(True)
    page.setFrameShape(QScrollArea.NoFrame)
    page.setWidget(widget)
    return page


def arrange_main_pages(owner) -> None:
    root = owner.centralwidget.layout()
    root.setContentsMargins(12, 8, 12, 10)
    root.setSpacing(8)
    owner.groupBox_16.setParent(owner.centralwidget)
    owner.groupBox_16.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
    root.insertWidget(1, owner.groupBox_16, 0)
    # Connection widgets keep their signal connections and serial owner.
    owner.groupBox_16.layout().setContentsMargins(8, 6, 8, 6)
    owner.groupBox_16.layout().setSpacing(3)
    owner.groupBox_11.layout().setSpacing(4)
    owner.horizontalLayout_serial.setSpacing(5)
    owner.main_tabs = QTabWidget(owner.centralwidget)
    owner.main_tabs.setObjectName('main_research_tabs')
    owner.main_tabs.setDocumentMode(True)
    owner.groupBox_raw_data.setParent(owner.main_tabs)
    owner.groupBox_radar_model.setParent(owner.main_tabs)
    owner.collection_scroll = scroll_page(owner.groupBox_18)
    owner.main_tabs.addTab(owner.groupBox_raw_data, '')
    owner.main_tabs.addTab(owner.groupBox_radar_model, '')
    owner.main_tabs.addTab(owner.collection_scroll, '')
    root.removeWidget(owner.splitter_display)
    owner.splitter_display.hide()
    root.addWidget(owner.main_tabs, 1)
    root.setStretch(0, 0)
    root.setStretch(1, 0)
    root.setStretch(2, 1)
    # Replaced by always-available pages, rather than hidden panels.
    for widget in (owner.label_2, owner.checkBox_raw_data, owner.checkBox_radar_model):
        widget.hide()
    for pane in (owner.groupBox_raw_data, owner.groupBox_radar_model, owner.groupBox_18,
                 owner.layoutWidget1, owner.groupBox_19):
        pane.setMinimumWidth(0)
        pane.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    owner.splitter_raw_data.setSizes([330, 180])
    owner.splitter_3.setSizes([650, 550, 0])
    # Avoid the designer's 14pt headings inflating all navigation pages.
    owner.groupBox_raw_data.setFont(QFont('Microsoft YaHei', 10))
    owner.groupBox_radar_model.setFont(QFont('Microsoft YaHei', 10))
    owner.main_tabs.currentChanged.connect(lambda _: update_view_timers(owner))
    # The designer assigns 14 pt to many individual widgets. Normalize those
    # explicit fonts too, so the shared header does not hide all experiment tabs.
    for widget in owner.findChildren(QWidget):
        font = widget.font()
        font.setFamily('Microsoft YaHei')
        font.setPointSize(9)
        widget.setFont(font)
    owner.main_tabs.setFont(QFont('Microsoft YaHei', 10))
    owner.setMinimumSize(1000, 720)


def update_view_timers(owner) -> None:
    if not hasattr(owner, 'timer_curve_radar'):
        return
    radar_visible = owner.main_tabs.currentIndex() == 1
    for timer in (owner.timer_curve_radar, owner.timer_status_record):
        timer.start() if radar_visible else timer.stop()


def install_experiment_tabs(owner, plan_layout) -> None:
    from gain_gui import GainPanel
    owner.experiment_tabs = QTabWidget(owner.groupBox_18)
    owner.experiment_tabs.setObjectName('experiment_tabs')
    owner.paper01_page = QWidget()
    owner.paper01_layout = QVBoxLayout(owner.paper01_page)
    owner.paper01_note = QLabel()
    owner.paper01_note.setWordWrap(True)
    owner.paper01_layout.addWidget(owner.paper01_note)
    owner.gain_panel = GainPanel(owner)
    owner.ota_panel = OtaPlanPanel(owner)
    owner.paper04_page = QWidget()
    order_layout = QVBoxLayout(owner.paper04_page)
    owner.paper04_note = QLabel()
    owner.paper04_note.setWordWrap(True)
    order_layout.addWidget(owner.paper04_note)
    order_layout.addLayout(plan_layout)
    owner.manual_controls_host = QWidget()
    owner.manual_controls_layout = QVBoxLayout(owner.manual_controls_host)
    owner.paper01_layout.addWidget(owner.manual_controls_host)
    owner.paper01_layout.addStretch()
    for page in (owner.paper01_page, owner.gain_panel, owner.ota_panel, owner.paper04_page):
        owner.experiment_tabs.addTab(scroll_page(page), '')
    owner.verticalLayout_3.addWidget(owner.experiment_tabs)
    owner.experiment_tabs.currentChanged.connect(lambda _: select_experiment(owner))


def arrange_collection(owner) -> None:
    """Shared identity/reference controls sit above the experiment tabs."""
    root = owner.verticalLayout_3
    # Move single-trial action/timing controls to paper01. References are shared.
    root.removeItem(owner.collection_controls_layout)
    owner.manual_controls_layout.addLayout(owner.collection_controls_layout)
    owner.reference_controls = QGroupBox()
    reference = QGridLayout(owner.reference_controls)
    reference.addWidget(owner.pushButton_empty_room, 0, 0)
    reference.addWidget(owner.pushButton_static_baseline, 0, 1)
    reference.addWidget(owner.label_baseline_status, 1, 0, 1, 2)
    reference.addWidget(owner.label_empty_room_status, 2, 0, 1, 2)
    root.removeWidget(owner.label_baseline_status)
    root.removeWidget(owner.label_empty_room_status)
    # Repack the common controls in a compact, predictable order.
    owner.common_capture_group = QGroupBox()
    common = QVBoxLayout(owner.common_capture_group)
    common.setContentsMargins(10, 10, 10, 10)
    for layout in (owner.experiment_controls_layout, owner.collection_metadata_layout,
                   owner.horizontalLayout_tx_rx_distance, owner.horizontalLayout_physics_csi):
        root.removeItem(layout)
        common.addLayout(layout)
    common.addWidget(owner.reference_controls)
    root.removeWidget(owner.experiment_tabs)
    # Shared settings are fully laid out, not trapped in a second scroll area.
    owner.common_capture_scroll = owner.common_capture_group
    owner.common_capture_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
    owner.common_capture_toggle = QPushButton()
    owner.common_capture_toggle.setCheckable(True)
    owner.common_capture_toggle.setChecked(True)
    owner.common_capture_toggle.toggled.connect(owner.common_capture_scroll.setVisible)
    owner.common_capture_toggle.toggled.connect(lambda _: translate_common_toggle(owner))
    root.addWidget(owner.common_capture_toggle, 0, Qt.AlignLeft)
    root.addWidget(owner.common_capture_scroll)
    root.addWidget(owner.experiment_tabs, 1)
    owner.stop_capture_button = QPushButton()
    owner.stop_capture_button.clicked.connect(lambda: stop_capture(owner))
    root.addWidget(owner.stop_capture_button, 0, Qt.AlignLeft)
    owner.collection_scroll.setMinimumWidth(0)
    owner.groupBox_18.setMinimumHeight(0)
    select_experiment(owner)


def stop_capture(owner) -> None:
    if owner.gain_panel.active:
        owner.gain_panel.stop()
    elif (owner.plan_running or owner.timer_collect_delay.isActive()
          or owner.timer_collect_duration.isActive()
          or owner.pushButton_collect_start.text() in {'停止', 'Stop'}):
        owner.finish_collection(send_stop=True)


def translate_common_toggle(owner) -> None:
    opened = owner.common_capture_toggle.isChecked()
    owner.common_capture_toggle.setText(owner.tr_text(
        '收起公共采集配置' if opened else '展开公共采集配置',
        'Collapse common capture settings' if opened else 'Expand common capture settings'))


def select_experiment(owner) -> None:
    if not hasattr(owner, 'manual_controls_host'):
        return
    page = owner.experiment_tabs.currentIndex()
    previous = getattr(owner, 'active_paper_id', EXPERIMENTS[page][0])
    busy = (getattr(owner, 'plan_running', False) or owner.gain_panel.active
            or (hasattr(owner, 'timer_collect_duration') and owner.timer_collect_duration.isActive())
            or (hasattr(owner, 'timer_collect_delay') and owner.timer_collect_delay.isActive()))
    if busy and EXPERIMENTS[page][0] != previous:
        owner.experiment_tabs.blockSignals(True)
        owner.experiment_tabs.setCurrentIndex(next(i for i, row in enumerate(EXPERIMENTS) if row[0] == previous))
        owner.experiment_tabs.blockSignals(False)
        return
    owner.active_paper_id = EXPERIMENTS[page][0]
    owner.active_paper_protocol = EXPERIMENTS[page][3]
    if getattr(owner, 'experiment_config', None) is not None:
        owner.experiment_config['paper_id'] = owner.active_paper_id
        owner.experiment_config['paper_protocol'] = owner.active_paper_protocol
    if page == 0:
        owner.paper01_layout.insertWidget(1, owner.manual_controls_host)
    elif page == 2:
        owner.ota_panel.layout().addWidget(owner.manual_controls_host)
    owner.manual_controls_host.setVisible(page in (0, 2))


class OtaPlanPanel(QWidget):
    """Generate the verified 3x2 pilot schedule without opening a TX port."""
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        layout = QVBoxLayout(self)
        self.note = QLabel(); self.note.setWordWrap(True); layout.addWidget(self.note)
        form = QFormLayout()
        self.seed = QSpinBox(); self.seed.setRange(0, 2_000_000_000); self.seed.setValue(20261021)
        self.repeats = QSpinBox(); self.repeats.setRange(1, 100); self.repeats.setValue(3)
        self.duration = QSpinBox(); self.duration.setRange(1, 3600); self.duration.setValue(120)
        self.warmup = QSpinBox(); self.warmup.setRange(0, 600); self.warmup.setValue(10)
        self.form_labels = [QLabel() for _ in range(4)]
        for label, widget in zip(self.form_labels, (self.seed, self.repeats, self.warmup, self.duration)):
            form.addRow(label, widget)
        layout.addLayout(form)
        self.generate_button = QPushButton(); self.generate_button.clicked.connect(self.generate)
        self.open_button = QPushButton(); self.open_button.clicked.connect(self.open_tools)
        layout.addWidget(self.generate_button); layout.addWidget(self.open_button)
        self.summary = QLabel(); self.summary.setWordWrap(True); layout.addWidget(self.summary)
        self.last_output = None

    def generate(self) -> None:
        from ui_i18n import LocalizedMessageBox as Message
        o = self.owner
        prefix = o.lineEdit_session_id.text().strip()
        if not prefix or len(prefix) > 27 or not prefix[0].isalnum() or not all(c.isascii() and (c.isalnum() or c in '-_') for c in prefix):
            Message.warning(o, o.tr_text('会话编号缺失', 'Session ID required'), o.tr_text(
                '请填写最多 27 位的会话编号，以英文字母或数字开头，仅用英文字母、数字、短横线或下划线。',
                'Enter a session ID of at most 27 ASCII characters, starting with a letter or digit, using letters, digits, hyphens or underscores.'))
            return
        target = Path(o.data_root) / 'plans' / ('paper03_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
        try:
            target.mkdir(parents=True, exist_ok=False)
            rng = random.Random(self.seed.value()); rows = []
            for repeat in range(1, self.repeats.value()+1):
                order = [(i, p) for i in (10, 50, 100) for p in (64, 128)]
                rng.shuffle(order)
                for interval, payload in order:
                    block = len(rows)+1; session = f'{prefix}B{block:03d}'
                    rows.append(dict(block=block, repeat=repeat, session_id=session,
                        interval_ms=interval, payload_length=payload,
                        warmup_s=self.warmup.value(), recording_s=self.duration.value(),
                        tx_stop='research_tx --stop',
                        tx_configure=f'research_tx --interval_ms {interval} --payload_length {payload} --experiment_id {session} --reset_counters',
                        tx_start='research_tx --start', tx_status='research_tx --status',
                        power_file='', protocol_id='ota_espnow_v1', seed=self.seed.value()))
            with (target/'schedule.csv').open('w', newline='', encoding='utf-8-sig') as fd:
                writer = csv.DictWriter(fd, fieldnames=list(rows[0])); writer.writeheader(); writer.writerows(rows)
            (target/'plan.json').write_text(json.dumps(rows, indent=2), encoding='utf-8')
            self.last_output = target; self.block_count = len(rows)
            self.apply_language()
            Message.information(o, o.tr_text('计划已保存', 'Plan saved'), str(target))
        except OSError as exc:
            Message.warning(o, o.tr_text('计划保存失败', 'Could not save plan'), str(exc))

    def open_tools(self) -> None:
        from ui_i18n import LocalizedFileDialog
        folder = LocalizedFileDialog.getExistingDirectory(
            self.owner, self.owner.tr_text('选择独立发射端与功率采集工具目录',
                                         'Select transmitter and power-capture tools folder'))
        if folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def apply_language(self) -> None:
        tr = self.owner.tr_text
        self.note.setText(tr(
            'ESP-NOW：10/50/100 毫秒发包间隔 × 64/128 字节负载，逐轮随机排列。计划只生成发射端命令，不会发送到接收板。外部电流记录与每段会话分别对应；Router Ping 不能替代负载控制实验。',
            'ESP-NOW: 10/50/100 ms intervals × 64/128-byte payloads, randomized within each round. This page generates TX commands; it does not send them to the receiver. Attach an external current trace to each session. Router Ping cannot replace the payload experiment.'))
        for label, zh, en in zip(self.form_labels,
                ['随机种子', '轮次', '稳定等待（秒）', '每段记录（秒）'],
                ['Random seed', 'Rounds', 'Warm-up (s)', 'Recording per block (s)']):
            label.setText(tr(zh, en))
        self.generate_button.setText(tr('生成随机发包与能耗记录计划', 'Generate packet and energy schedule'))
        self.open_button.setText(tr('打开独立发射端与功率采集工具', 'Open transmitter and power-capture tools'))
        self.summary.setText(tr(f'已生成 {getattr(self, "block_count", 0)} 段；目录：{self.last_output}',
            f'{getattr(self, "block_count", 0)} blocks saved to: {self.last_output}') if self.last_output else tr(
            '先填写公共会话编号，再生成每段独立编号的计划。', 'Enter the common session ID, then generate a plan with a unique ID per block.'))


def install_localization(owner) -> None:
    from ui_i18n import LocalizationFilter
    owner.localization_filter = LocalizationFilter(owner)
    QApplication.instance().installEventFilter(owner.localization_filter)


def translate_ui(owner) -> None:
    from ui_i18n import localize_existing_widgets
    tr = owner.tr_text
    for i, zh, en in [(0, '原始数据', 'Raw data'), (1, '雷达', 'Radar'), (2, '采集', 'Collection')]:
        owner.main_tabs.setTabText(i, tr(zh, en))
    for i, (number, zh, en, _) in enumerate(EXPERIMENTS):
        owner.experiment_tabs.setTabText(i, number+'-'+tr(zh, en))
    translate_common_toggle(owner)
    owner.stop_capture_button.setText(tr('停止当前采集 / 增益计划', 'Stop current capture / gain plan'))
    owner.common_capture_group.setTitle(tr('公共采集配置', 'Common capture settings'))
    owner.reference_controls.setTitle(tr('会话参考与链路检查', 'Session references and link checks'))
    owner.groupBox_raw_data.setTitle(tr('原始数据与接收日志', 'Raw data and receiver log'))
    owner.groupBox_serial.setTitle(tr('串口连接', 'Serial connection'))
    owner.groupBox_subcarrier.setTitle(tr('子载波幅度', 'Subcarrier magnitude'))
    owner.checkBox_wave_filtering.setText(tr('波形滤波', 'Waveform filtering'))
    owner.comboBox_language.setItemText(0, tr('中文', 'Chinese'))
    owner.comboBox_language.setItemText(1, tr('英文', 'English'))
    owner.paper01_note.setText(tr(
        '跨人员、房间和日期的动作记录：每个真实会话使用独立编号；保存原始复数 CSI 和参考段。选择动作、等待、时长和次数后开始采集。',
        'Record actions across participants, rooms and dates with a unique ID per actual session. Preserve complex CSI and reference segments. Select the action, delay, duration and repeats before capture.'))
    owner.paper04_note.setText(tr(
        '静止、坐下、站起三类：比较 A 类别分块、B 约束随机、C 共同随机测试。保持自动增益，逐段等待保存确认。',
        'Three actions: static, sit down and stand up. Compare A blocked, B constrained random and C common random test. Keep automatic gain and wait for each segment to be saved.'))
    for i, zh, en in [(0,'A：按类别分块','A: blocked by action'),
                       (1,'B：约束随机','B: constrained random'),
                       (2,'C：共同测试随机','C: common random test')]:
        owner.comboBox_plan_condition.setItemText(i, tr(zh, en))
    owner.gain_panel.apply_language()
    owner.ota_panel.apply_language()
    owner.update_capture_plan_text()
    owner.timeEdit_collect_delay.setSuffix(tr(' 秒', ' s'))
    owner.spinBox_collect_duration.setSuffix(tr(' 秒', ' s'))
    owner.doubleSpinBox_tx_rx_distance.setSuffix(tr(' 米', ' m'))
    owner.label_tx_rx_distance.setText(tr('收发距离', 'Tx–Rx distance'))
    owner.pushButton_use_current_mac.setMaximumWidth(180)
    owner.groupBox_18.setTitle('')
    localize_existing_widgets(owner)
    from research_ui_density import refine_layout
    refine_layout(owner)
