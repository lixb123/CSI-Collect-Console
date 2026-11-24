"""Presentation-only sizing and compact research controls.

Reuse all live widgets and signal connections; editable values are never rebuilt.
"""
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (QWidget, QLabel, QPushButton, QLineEdit, QSpinBox,
    QDoubleSpinBox, QComboBox, QHBoxLayout, QGridLayout, QFormLayout, QSizePolicy)


def clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        if item.layout():
            clear_layout(item.layout())


def row(*widgets, stretch=False):
    host = QWidget()
    layout = QHBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    for widget in widgets:
        layout.addWidget(widget)
    if stretch:
        layout.addStretch(1)
    return host


def fit_button(button):
    button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
    button.setMinimumWidth(0)
    button.setMaximumWidth(16777215)
    button.setFixedWidth(max(62, button.fontMetrics().horizontalAdvance(button.text()) + 32))


def tab_style(tabs, primary=False):
    name = tabs.objectName()
    padding = '9px 22px' if primary else '8px 14px'
    font = QFont('Microsoft YaHei', 11 if primary else 10)
    font.setBold(True)
    tabs.tabBar().setFont(font)
    tabs.setStyleSheet(f"""
        QTabWidget#{name}::pane {{ border: 2px solid #8197ad; background: #f7f9fc; }}
        QTabWidget#{name} > QTabBar::tab {{
            border: 2px solid #9aaabd; border-radius: 5px;
            background: #e8edf3; color: #26384b;
            padding: {padding}; margin: 0 5px 4px 0;
        }}
        QTabWidget#{name} > QTabBar::tab:selected {{
            background: #dcecff; color: #123e68; border: 2px solid #2468a4;
        }}
        QTabWidget#{name} > QTabBar::tab:hover {{ background: #edf5ff; }}
        QTabWidget#{name} > QTabBar::tab:disabled {{ color: #7e8791; background: #eceff2; }}
    """)
    tabs.tabBar().setExpanding(False)
    tabs.tabBar().setElideMode(Qt.ElideNone)
    # Reserve a predictable width for every label so English titles do not get
    # clipped by the scroll arrows at ordinary laptop widths.
    if primary:
        for index in range(tabs.count()):
            tabs.tabBar().setTabButton(index, tabs.tabBar().LeftSide, None)
        tabs.tabBar().setStyleSheet('QTabBar::tab { min-width: 95px; }')
    else:
        tabs.tabBar().setStyleSheet('QTabBar::tab { min-width: 210px; }')


def repack_common(o):
    common = o.common_capture_group.layout()
    clear_layout(common)
    controls = o.experiment_controls_layout
    # Reuse the original grid objects where existing code/tests hold references.
    clear_layout(controls)
    controls.setColumnStretch(1, 0)
    controls.setColumnStretch(2, 0)
    controls.addWidget(row(o.pushButton_new_experiment, o.pushButton_load_experiment,
                           o.pushButton_save_experiment), 0, 0)
    controls.addWidget(o.label_data_root, 0, 1)
    controls.addWidget(o.lineEdit_data_root, 0, 2)
    controls.addWidget(o.pushButton_choose_data_root, 0, 3)
    controls.setColumnStretch(2, 1)
    common.addLayout(controls)
    meta = o.collection_metadata_layout
    clear_layout(meta)
    for c in range(3):
        meta.setColumnStretch(c, 1)
    fields = [
        (o.label_session_id, o.lineEdit_session_id),
        (o.label_participant_id, o.lineEdit_participant_id),
        (o.label_room_id, o.lineEdit_room_id),
        (o.label_receiver_id, o.lineEdit_receiver_id),
        (o.label_router_id, o.lineEdit_router_id),
        (o.label_sender_id, o.lineEdit_sender_id),
    ]
    for i, (label, editor) in enumerate(fields):
        meta.addWidget(row(label, editor, stretch=True), i//3, i%3)
    meta.addWidget(row(o.label_target_mac, o.lineEdit_target_mac,
                       o.pushButton_use_current_mac, stretch=True), 2, 0)
    meta.addWidget(row(o.label_tx_rx_distance, o.doubleSpinBox_tx_rx_distance,
                       stretch=True), 2, 1)
    meta.addWidget(row(o.label_complex_csi, o.checkBox_complex_csi,
                       stretch=True), 2, 2)
    common.addLayout(meta)
    reference = o.reference_controls.layout()
    clear_layout(reference)
    reference.addWidget(o.pushButton_empty_room, 0, 0, Qt.AlignLeft)
    reference.addWidget(o.pushButton_static_baseline, 0, 1, Qt.AlignLeft)
    reference.addWidget(o.label_empty_room_status, 1, 0)
    reference.addWidget(o.label_baseline_status, 1, 1)
    for label in (o.label_baseline_status, o.label_empty_room_status):
        label.setMinimumWidth(0)
        label.setWordWrap(True)
    reference.setColumnStretch(0, 1)
    reference.setColumnStretch(1, 1)
    common.addWidget(o.reference_controls)
    common.setContentsMargins(8, 10, 8, 6)
    common.setSpacing(6)
    o.label_session_controls.hide()


def repack_plan(o):
    grid = o.capture_plan_layout
    labels = [grid.itemAtPosition(r,c).widget() for r,c in [(1,0),(1,2),(2,0),(2,2),(5,0)]]
    clear_layout(grid)
    for c in range(8):
        grid.setColumnStretch(c, 0)
    grid.addWidget(row(o.label_capture_plan, o.comboBox_plan_condition,
                       labels[4], o.spinBox_plan_seed, stretch=True), 0, 0, 1, 4)
    for c, (label, editor) in enumerate(zip(labels[:4], [o.spinBox_plan_groups,
            o.spinBox_plan_repeats, o.spinBox_plan_duration, o.spinBox_plan_rest])):
        grid.addWidget(row(label, editor, stretch=True), 1, c)
    grid.addWidget(row(o.pushButton_plan_generate, o.pushButton_plan_start,
                       stretch=True), 2, 0, 1, 4)
    grid.addWidget(o.label_plan_summary, 3, 0, 1, 4)
    grid.setRowStretch(4, 1)


def repack_header(o):
    grid = o.horizontalLayout_13
    clear_layout(grid)
    grid.addWidget(row(o.label_wifi_network, o.comboBox_wifi_network,
                       o.pushButton_wifi_scan, o.label_wifi_status,
                       o.label_delay_2, o.lineEdit_router_ssid,
                       o.label_duration_2, o.lineEdit_router_password, stretch=True), 0, 0)
    grid.addWidget(row(o.label_send_mode, o.comboBox_send_mode,
                       o.checkBox_router_auto_connect, o.checkBox_remember_password,
                       o.pushButton_router_connect, stretch=True), 1, 0)
    for c in range(4):
        grid.setColumnStretch(c, 0)
    grid.setSpacing(4)
    grid.setContentsMargins(4, 3, 4, 3)
    custom = o.horizontalLayout_4
    for c in range(4):
        custom.setStretch(c, 0)
    custom.addStretch(1)
    device = o.groupBox_16.layout()
    device.removeWidget(o.groupBox_serial)
    device.removeItem(custom)
    device.removeWidget(o.groupBox_11)
    custom_host = QWidget()
    custom_host.setLayout(custom)
    top = QHBoxLayout()
    top.setSpacing(18)
    top.addWidget(o.groupBox_serial)
    top.addWidget(custom_host, 1)
    device.addLayout(top)
    device.addWidget(o.groupBox_11)



def refine_layout(o):
    tr = o.tr_text
    if not getattr(o, '_compact_layout_ready', False):
        repack_common(o)
        repack_plan(o)
        repack_header(o)
        o._compact_layout_ready = True
    tab_style(o.main_tabs, True)
    for index, en in enumerate(('01-Fall recognition', '02-Static gain intervention',
                                 '03-Packet interval & energy', '04-Action order & time audit')):
        if o.language == 'en':
            o.experiment_tabs.setTabText(index, en)
    tab_style(o.experiment_tabs)
    for i, group in enumerate((o.groupBox_16, o.common_capture_group, o.reference_controls)):
        if not group.objectName():
            group.setObjectName(f'compact_section_{i}')
        selector = 'QGroupBox#' + group.objectName()
        group.setStyleSheet(selector + ' { border: 2px solid #92a4b7; border-radius: 5px; '
                            'margin-top: 9px; padding-top: 3px; } ' + selector + '::title '
                            '{ subcontrol-origin: margin; left: 10px; '
                            'padding: 0 5px; font-weight: 600; color: #213e5b; }')
    # Internal IDs stay in tooltips; short visible labels free room for the values.
    for label, zh, en in [
        (o.label_participant_id,'人员','Participant'), (o.label_room_id,'地点','Location'),
        (o.label_receiver_id,'接收设备','Receiver'), (o.label_router_id,'路由器','Router'),
        (o.label_sender_id,'发送端','Sender'), (o.label_session_id,'会话编号','Session ID'),
        (o.label_target_mac,'目标 MAC','Target MAC'), (o.label_data_root,'输出目录','Output folder')]:
        label.setText(tr(zh,en))
    for widget, example in [(o.lineEdit_participant_id,'P001'), (o.lineEdit_room_id,'R01 / LAB-A'),
            (o.lineEdit_receiver_id,'ESP32-RX-01'), (o.lineEdit_router_id,'AP-01'),
            (o.lineEdit_sender_id,'ESP32-TX-01')]:
        widget.setPlaceholderText(example)
    for widget, color in [(o.lineEdit_participant_id,'#eaf3ff'),
            (o.lineEdit_room_id,'#eef9ed'), (o.lineEdit_receiver_id,'#fff6e5')]:
        widget.setStyleSheet(f'QLineEdit {{ background-color: {color}; border: 1px solid #8197ad; '
                            'border-radius: 4px; padding: 2px 6px; font-weight: 600; }')
    for widget, width in [
        (o.lineEdit_participant_id,130), (o.lineEdit_room_id,150),
        (o.lineEdit_receiver_id,180), (o.lineEdit_router_id,150),
        (o.lineEdit_sender_id,190), (o.lineEdit_session_id,240),
        (o.lineEdit_target_mac,180), (o.lineEdit_router_ssid,190),
        (o.lineEdit_router_password,190), (o.lineEdit_command,220)]:
        widget.setMinimumWidth(0)
        widget.setFixedWidth(width)
    for combo, width in [(o.comboBox_serial_port,180), (o.comboBox_send_mode,190),
            (o.comboBox_wifi_network,230), (o.comboBox_command,170),
            (o.comboBox_plan_condition,260), (o.comboBox_collect_target,260)]:
        combo.setMinimumWidth(0)
        combo.setFixedWidth(width)
    for widget in o.findChildren((QSpinBox, QDoubleSpinBox)):
        widget.setFixedWidth(145 if widget.maximum() >= 1_000_000 else 100)
    for button in o.findChildren(QPushButton):
        fit_button(button)
    for label in (o.label_baseline_status, o.label_empty_room_status):
        label.setFont(QFont('Microsoft YaHei', 8))
    o.experiment_tabs.setMinimumHeight(150)
    o.experiment_tabs.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
    o.gain_panel.states.setMaximumWidth(460)
    o.gain_panel.layout().setFieldGrowthPolicy(QFormLayout.FieldsStayAtSizeHint)
    o.ota_panel.layout().setAlignment(Qt.AlignTop)
    o.stop_capture_button.setStyleSheet('QPushButton { border: 2px solid #a84040; '
        'border-radius: 4px; padding: 5px 12px; font-weight: 600; color: #8a2424; }')
    fit_button(o.stop_capture_button)
